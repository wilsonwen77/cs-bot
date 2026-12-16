# -*- coding: utf-8 -*-
"""兩個背景迴圈有沒有被啟動、關機時有沒有被等到。

## 這一檔守的病

`sql/013` 建了七張表、`app/background_jobs.py` 與 `app/background_worker.py`
把每一個原語都寫完也都測過，但在 2026-09-07 以前 `app/main.py` 的 lifespan
沒有起任何 worker——**零件齊全、沒有引擎**。同一族的還有用量台帳的回收：
`abandon_stale()` 寫好了，日檢一直在報 stuck_pending，卻沒有人去清。

這種失敗最惡劣的地方在於它沒有症狀：

    匯入工作永遠停在「排隊中」  跟「現在沒有匯入工作」長得一模一樣
    pending 用量永遠不收斂      跟「這段時間呼叫都成功」長得一模一樣

所以第一條測的就是最笨的那件事——**lifespan 到底有沒有把它們起起來**。

## 第二件事：關機時要等它們收完

worker 被取消的當下可能正在等 embedding 服務回應，而 `process_staged_embedding`
的 `except asyncio.CancelledError` 還要把那筆用量事件標成 cancelled——那一步要用
連線池。`cancel()` 只是「請你停」，不是「你停好了」；只 cancel 不等的話，
連線池會在它寫完之前關掉，那筆事件就永遠停在 pending。

昨天這個 repo 才花一整輪修好「部署會弄丟顧客訊息」（`app/inflight.py`），
新加的迴圈要進同一個收尾順序，不然它就是下一個被硬砍的東西。

## 為什麼不比對原始碼

`assertIn("background_worker_loop", SOURCE)` 這種寫法會被註解與 docstring 騙成
永遠綠（見 tests/test_guard_quality.py 的教訓）——事實上本檔上面這段說明就含有
那個字串。所以底下跑的是**真的 lifespan**，用替身把外部相依換掉，
問的是「事件發生的先後順序」。

要驗證它有效：把 `app/main.py` 收尾的 `await asyncio.gather(*background_loops, ...)`
拿掉再跑一次，紅的必須是「背景迴圈的收尾沒有跑在連線池關閉之前」那一條。
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import background_worker, inflight, main, opening_summary  # noqa: E402
from app import http_client, journey_runner, self_learning  # noqa: E402
from app import shutdown_request  # noqa: E402
from app import taiwan_calendar, usage_ledger  # noqa: E402
from app import handoff_abandon  # noqa: E402
from app import handoff_sla, quota_reminder  # noqa: E402
from app.channels import email_channel  # noqa: E402


class FakePool:
    """只記得自己什麼時候被關掉的連線池替身。"""

    def __init__(self, events: list[str]):
        self._events = events

    async def close(self):
        self._events.append("pool_closed")


class LifespanBackgroundLoopTests(unittest.IsolatedAsyncioTestCase):
    """跑真的 `app.main.lifespan`，只把外部相依換成替身。"""

    def setUp(self):
        self.events: list[str] = []
        self.app = FastAPI()
        self.pool = FakePool(self.events)

    def _loop_double(self, name: str):
        """一個會被取消、而且**取消之後還有事要做**的背景迴圈替身。

        `await asyncio.sleep(0)` 是關鍵：它模擬「收尾還要再跑一次事件迴圈」
        （真的 worker 在這裡是 `await fail(...)` 寫台帳）。只 cancel 不等的話，
        這一步永遠排不到，於是 `{name}_cleanup` 不會出現在紀錄裡。
        """
        events = self.events

        # `app=None`：`annual_sync_loop()` 不收參數，其餘四個收 app，
        # 同一個替身要能替兩種形狀。
        async def loop(app=None, **_kwargs):
            events.append(f"{name}_started")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0)
                events.append(f"{name}_cleanup")
                raise

        return loop

    def _patches(self):
        events = self.events

        async def create_pool(*_args, **_kwargs):
            return self.pool

        async def close_client():
            events.append("http_client_closed")

        class Registry:
            def __init__(self, _pool):
                pass

            async def load(self):
                pass

            def all(self):
                return []

        class Retriever:
            def __init__(self, _pool, onnx_engine=None):
                pass

            async def build_bm25_index(self):
                pass

        return [
            mock.patch.object(main, "asyncpg", SimpleNamespace(create_pool=create_pool)),
            mock.patch.object(main, "TenantRegistry", Registry),
            mock.patch.object(main, "HybridRetriever", Retriever),
            mock.patch.object(main, "Store", lambda _pool: object()),
            mock.patch.object(main, "ChatCore", lambda _r, pool=None: object()),
            mock.patch.object(main.settings, "onnx_semantic_enabled", False),
            mock.patch.object(inflight, "report_leftovers", lambda app: []),
            mock.patch.object(shutdown_request, "discard_pending", lambda: False),
            mock.patch.object(http_client, "close_client", close_client),
            mock.patch.object(shutdown_request, "watch_loop", self._loop_double("watch")),
            mock.patch.object(taiwan_calendar, "annual_sync_loop", self._loop_double("calendar")),
            mock.patch.object(opening_summary, "opening_summary_loop", self._loop_double("opening")),
            # 智慧學習排程。**不換成替身的話這裡跑的是真的那一支**——它會去
            # 摸 app.state.pool，而這個測試的 pool 是假的，於是這一條測到的
            # 就不再是「迴圈有沒有被等到」，而是那支真迴圈今天剛好沒炸。
            mock.patch.object(self_learning, "self_learning_loop", self._loop_double("selflearn")),
            mock.patch.object(background_worker, "background_worker_loop", self._loop_double("worker")),
            mock.patch.object(usage_ledger, "reclaim_stale_loop", self._loop_double("usage")),
            # 旅程排程（2026-09-18 接上）。同智慧學習：不換替身就會跑真的那一支去摸假 pool。
            # 換成替身也還是問得到「有沒有人啟動它」——lifespan 是在這個模組屬性上取的。
            mock.patch.object(journey_runner, "journey_runner_loop", self._loop_double("journey")),
            # 轉真人放棄掃描（2026-10-01 接上）。同上：不換替身就會跑真的那一支去摸假 pool。
            mock.patch.object(handoff_abandon, "abandon_sweep_loop", self._loop_double("abandon")),
            # 工單超時提醒＋每月額度提醒（2026-10-02 接上）。同上換替身。
            mock.patch.object(handoff_sla, "sla_reminder_loop", self._loop_double("sla")),
            mock.patch.object(quota_reminder, "quota_reminder_loop", self._loop_double("quota")),
            # Email 通路輪詢（2026-10-03 接上）。同上換替身，否則跑真的那支會去連 IMAP。
            mock.patch.object(email_channel, "email_poll_loop", self._loop_double("email")),
        ]

    async def _start_and_stop(self):
        patches = self._patches()
        for patcher in patches:
            patcher.start()
        self.addCleanup(lambda: [patcher.stop() for patcher in patches])
        async with main.lifespan(self.app):
            # 讓每個背景 task 至少跑到第一行，否則「有沒有起來」問的是排程時機，
            # 不是接線本身。
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        return self.app

    async def test_lifespan_starts_the_worker_and_the_usage_reclaim_loops(self):
        """最笨也最重要的一條：這兩個迴圈到底有沒有被啟動。"""
        await self._start_and_stop()
        self.assertIn("worker_started", self.events,
                      "lifespan 沒有起背景工作 worker：匯入工作會永遠停在排隊中，"
                      "而畫面上跟『現在沒有工作』完全一樣")
        self.assertIn("usage_started", self.events,
                      "lifespan 沒有起用量台帳回收：卡住的 pending 事件不會有人清")
        # 2026-09-18 規格 v3 §四刀 2：在這一行出現以前，N3 自動化旅程是零——
        # 三條旅程都寫完了，沒有任何東西定時去呼叫它們，症狀跟「這個月沒有人符合條件」一模一樣。
        self.assertIn("journey_started", self.events,
                      "lifespan 沒有起旅程排程：符合條件的人永遠不會被排入，預演名單永遠是空的")
        # 2026-10-01：被勸轉真人後放棄的顧客，靠這支補單才看得見；沒起來就又回到「完全靜音」。
        self.assertIn("abandon_started", self.events,
                      "lifespan 沒有起轉真人放棄掃描：放棄的顧客不會被補成工單，客服永遠不知道他來過")
        # 2026-10-02：工單超時提醒＋每月額度提醒。
        self.assertIn("sla_started", self.events, "lifespan 沒有起工單超時提醒")
        self.assertIn("quota_started", self.events, "lifespan 沒有起每月額度提醒")
        # 2026-10-03：Email 通路背景輪詢（第一波全通路）。沒起來＝信箱來信永遠沒人收。
        self.assertIn("email_started", self.events, "lifespan 沒有起 Email 收信輪詢")

    async def test_background_loops_finish_their_cleanup_before_resources_close(self):
        """收尾順序：背景迴圈收完 → 才關 HTTP client 與連線池。"""
        await self._start_and_stop()
        for name in ("worker", "usage", "journey", "abandon", "sla", "quota"):
            self.assertIn(f"{name}_cleanup", self.events,
                          f"{name} 迴圈被硬砍了：cancel() 之後沒有人等它收尾，"
                          "它在 CancelledError 裡要寫的台帳永遠寫不完")
            self.assertLess(
                self.events.index(f"{name}_cleanup"), self.events.index("pool_closed"),
                f"{name} 迴圈的收尾跑在連線池關閉之後：那時候它已經沒有連線可用了。"
                f"實際順序={self.events}")
            self.assertLess(
                self.events.index(f"{name}_cleanup"), self.events.index("http_client_closed"),
                f"{name} 迴圈的收尾跑在 HTTP client 關閉之後。實際順序={self.events}")

    async def test_customer_messages_are_drained_before_background_loops_are_awaited(self):
        """顧客優先：inflight.drain 要排在等背景迴圈之前。

        顧客那一則訊息是「回過 200、不會重送」的唯一存在，背景匯入不是。
        兩者都要用連線池，先後順序決定誰有機會用完。
        """
        drained: list[str] = []
        real_drain = inflight.drain

        async def recording_drain(app, timeout=None):
            drained.append("drain")
            self.events.append("inflight_drained")
            return await real_drain(app, timeout)

        with mock.patch.object(inflight, "drain", recording_drain):
            await self._start_and_stop()
        self.assertEqual(["drain"], drained, "lifespan 沒有呼叫 inflight.drain()")
        self.assertLess(self.events.index("inflight_drained"),
                        self.events.index("worker_cleanup"),
                        f"顧客訊息沒有排在背景迴圈之前收。實際順序={self.events}")

    async def test_no_background_task_is_left_running_after_lifespan_exits(self):
        """lifespan 收完之後，七個迴圈都必須是 done——沒有人被留在外面。"""
        app = await self._start_and_stop()
        loops = getattr(app.state, "background_loops", None)
        self.assertIsNotNone(loops, "app.state.background_loops 不見了："
                                    "背景迴圈有沒有起來就變成查不到的事")
        # 這個數字是脆的，而它脆得有用：少一個就是有人沒接上，多一個就是有人多接了。
        # 不要為了「彈性」改成 >=。
        self.assertEqual(11, len(loops), f"背景迴圈數量不是 11：{loops}")
        still_running = [task for task in loops if not task.done()]
        self.assertEqual([], still_running,
                         f"lifespan 結束後還有背景 task 在跑：{still_running}")

    async def test_the_journey_task_is_named_not_found_by_position(self):
        """心跳要找「旅程那一個」task（2026-09-18）。

        background_loops 是無名串列；用位置撈的話，前面多插一個迴圈就會看錯人——
        旅程死了，畫面卻在看別人的 task（Grok 設計討論 C1）。所以 lifespan 要把它
        具名放進 app.state.journey_task，而這裡驗的是「那個名字底下真的是旅程」：
        用一個名字獨特的替身，比對 task 包著的協程是不是它。
        """
        events = self.events

        async def journey_double(app=None, **_kwargs):
            events.append("journey_started")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0)
                events.append("journey_cleanup")
                raise

        patches = self._patches() + [
            mock.patch.object(journey_runner, "journey_runner_loop", journey_double)]
        for patcher in patches:
            patcher.start()
        self.addCleanup(lambda: [patcher.stop() for patcher in reversed(patches)])
        async with main.lifespan(self.app):
            await asyncio.sleep(0)
            named = getattr(self.app.state, "journey_task", None)
            self.assertIsNotNone(named, "lifespan 沒有把旅程 task 具名放進 app.state.journey_task")
            self.assertEqual(named.get_coro().__name__, "journey_double",
                             "app.state.journey_task 底下不是旅程那一支")
            self.assertIn(named, self.app.state.background_loops,
                          "具名的 task 不在收尾清單裡：關機時不會被等到")


class HealthEndpointIsPinned(unittest.IsolatedAsyncioTestCase):
    """`/health` 的回應內容一個字都不能變（2026-09-18，旅程心跳那一刀）。

    bin/start-ut-cs-bot.ps1 的 Wait-Ready 判定「啟動成功」的條件是 HTTP 200 **而且**
    內文符合 `"status"\\s*:\\s*"ok"`。把背景迴圈的死活塞進 /health 的話，第一輪還沒跑完
    重啟就會被判失敗；每日健檢的 service_local 也會跟著變。心跳因此放在後台總覽，不放這裡。
    """

    async def test_health_body_is_exactly_status_ok(self):
        self.assertEqual(await main.health(), {"status": "ok"})


class HealthReadyTests(unittest.IsolatedAsyncioTestCase):
    """/health/ready（readiness）查 DB：連得上回 ready、連不上回 503；且不污染 liveness /health。"""

    @staticmethod
    def _req(pool):
        return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(pool=pool)))

    class _Conn:
        def __init__(self, fail=False):
            self._fail = fail

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def fetchval(self, q):
            if self._fail:
                raise RuntimeError("conn refused")
            return 1

    class _Pool:
        def __init__(self, fail=False):
            self._fail = fail

        def acquire(self):
            return HealthReadyTests._Conn(self._fail)

    async def test_ready_when_db_ok(self):
        r = await main.health_ready(self._req(self._Pool()))
        self.assertEqual(r, {"status": "ready"})

    async def test_not_ready_when_pool_missing(self):
        r = await main.health_ready(self._req(None))
        self.assertEqual(r.status_code, 503)

    async def test_not_ready_when_db_raises(self):
        r = await main.health_ready(self._req(self._Pool(fail=True)))
        self.assertEqual(r.status_code, 503)
        body = json.loads(bytes(r.body).decode())
        self.assertEqual(body["status"], "not_ready")
        self.assertIn("conn refused", body["detail"])

    async def test_liveness_health_unaffected(self):
        """⚠️ 分離的意義：readiness 查 DB，但 liveness 仍恆綠、不被 DB 牽動。"""
        self.assertEqual(await main.health(), {"status": "ok"})


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
