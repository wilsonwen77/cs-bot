# -*- coding: utf-8 -*-
"""開工摘要：跨進服務時間那一刻寄一封、每品牌每天最多一封、無單不寄。

全行為式：時間注入、假 pool、假寄信函式收集呼叫；狀態檔進 tmp_path。
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import opening_summary
from app.service_hours import TAIPEI

TENANT = SimpleNamespace(id=21, slug="uttec", name="UT 尋易", settings={})

MONDAY_0900 = datetime(2026, 9, 7, 9, 0, tzinfo=TAIPEI)


class _Pool:
    # 時間一律從 MONDAY_0900 往回算，不從 datetime.now() 算。
    #
    # 2026-09-07 01:09 這個檔紅了一次：`oldest_wait_minutes` 期望 ≥599、實際 595。
    # 原因是這個假資料用**真實時鐘**產生「最舊的那筆是什麼時候進來的」，
    # 而被測的程式是拿**固定的** MONDAY_0900 去算等待時間——兩個時間基準不同，
    # 差幾分鐘就翻臉，而且白天跑不會紅。
    #
    # 這個 repo 已經為同一件事付過一次代價（test_broadcast_sender 的不打擾時段，
    # 晚上九點準時全紅、白天全綠，而報告的人不知道自己的綠有時效）。
    # 有時間邏輯的測試就要注入固定的 now，不要讓牆上的時鐘參與判定。
    def __init__(self, open_count=2, oldest_minutes=600, recent=None):
        self.open_count = open_count
        self.oldest = (MONDAY_0900 - timedelta(minutes=oldest_minutes)
                       if open_count else None)
        self.recent = recent if recent is not None else [
            {"created_at": MONDAY_0900 - timedelta(hours=2),
             "transcript": "客戶：想了解方案\n電話：0912"},
        ]

    def acquire(self):
        outer = self

        class _Conn:
            async def fetchrow(self, sql, tid):
                return {"open_count": outer.open_count, "oldest_created_at": outer.oldest}

            async def fetch(self, sql, tid):
                return outer.recent

        class _Ctx:
            async def __aenter__(self):
                return _Conn()

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


def _app(pool=None):
    tenant = TENANT

    class _Tenants:
        def all(self):
            return [tenant]

    return SimpleNamespace(state=SimpleNamespace(pool=pool or _Pool(), tenants=_Tenants()))


class SendOnceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.calls = []

        async def fake_send(tenant, **kw):
            self.calls.append((tenant.slug, kw))
            return True

        self.patcher = patch.object(opening_summary, "notify_opening_handoff_summary",
                                    new=AsyncMock(side_effect=fake_send))
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

        # 防重狀態檔要進暫存目錄。
        #
        # 2026-09-09 發現：這個檔頭第 4 行寫著「狀態檔進 tmp_path」，但**沒有
        # 任何一行程式在做那件事**——`send_opening_summaries_once` 的 state_path
        # 預設是 None，於是落到 `app/opening_summary.py` 的 `STATE_PATH`，
        # 也就是 repo 裡真的 `data/opening_summary_state.json`。
        #
        # 症狀很特別：**它只會過一次**。第一次跑寫下「uttec:2026-09-03 已寄」，
        # 第二次起防重機制正確地不再寄，於是三條斷言變成 0 != 1。
        # 而且它會在 repo 留下一個未追蹤的檔——那個檔在這個 session 開始時
        # 就已經躺在 git status 裡了，沒有人知道它哪來的。
        #
        # 描述與行為不一致時，**信行為**：docstring 不會執行。
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state_patch = patch.object(opening_summary, "STATE_PATH",
                                   pathlib.Path(tmp.name) / "opening_summary_state.json")
        state_patch.start()
        self.addCleanup(state_patch.stop)

    async def test_sends_with_counts_and_rows(self):
        await opening_summary.send_opening_summaries_once(_app(), MONDAY_0900)
        self.assertEqual(len(self.calls), 1)
        slug, kw = self.calls[0]
        self.assertEqual(slug, "uttec")
        self.assertEqual(kw["open_count"], 2)
        self.assertGreaterEqual(kw["oldest_wait_minutes"], 599)
        self.assertEqual(len(kw["rows"]), 1)
        self.assertTrue(kw["rows"][0]["has_contact"])

    async def test_same_brand_same_day_sends_only_once(self):
        await opening_summary.send_opening_summaries_once(_app(), MONDAY_0900)
        await opening_summary.send_opening_summaries_once(_app(), MONDAY_0900)
        self.assertEqual(len(self.calls), 1, "每品牌每天最多一封")

    async def test_zero_open_tickets_sends_nothing(self):
        await opening_summary.send_opening_summaries_once(
            _app(_Pool(open_count=0, recent=[])), MONDAY_0900)
        self.assertEqual(self.calls, [], "無單不寄，零打擾")

    async def test_failed_send_does_not_burn_the_daily_slot(self):
        opening_summary.notify_opening_handoff_summary.side_effect = None
        opening_summary.notify_opening_handoff_summary.return_value = False
        await opening_summary.send_opening_summaries_once(_app(), MONDAY_0900)
        # 寄失敗不記狀態——下一個邊界（例如午休回來）還有機會補
        state = opening_summary.load_state()
        self.assertEqual(state, {}, "失敗不可占用當日名額")


class EdgeTriggerTests(unittest.IsolatedAsyncioTestCase):
    """迴圈只在「前一輪關、這一輪開」的邊界呼叫寄送。"""

    async def _run_loop_over(self, times):
        fired = []

        async def fake_once(app, now=None):
            fired.append(now)

        seq = iter(times)
        sleeps = {"n": 0}

        async def fake_sleep(_):
            sleeps["n"] += 1
            if sleeps["n"] >= len(times):
                raise asyncio.CancelledError

        class _DT:
            @staticmethod
            def now(tz=None):
                return next(seq)

        with patch.object(opening_summary, "send_opening_summaries_once",
                          new=AsyncMock(side_effect=fake_once)), \
             patch.object(opening_summary, "datetime", _DT), \
             patch.object(opening_summary.asyncio, "sleep",
                          new=AsyncMock(side_effect=fake_sleep)):
            with self.assertRaises(asyncio.CancelledError):
                await opening_summary.opening_summary_loop(_app())
        return fired

    async def test_fires_exactly_on_the_closed_to_open_edge(self):
        t = [
            datetime(2026, 9, 7, 8, 58, tzinfo=TAIPEI),  # 關
            datetime(2026, 9, 7, 8, 59, tzinfo=TAIPEI),  # 關
            datetime(2026, 9, 7, 9, 0, tzinfo=TAIPEI),   # 開 ← 邊界
            datetime(2026, 9, 7, 9, 1, tzinfo=TAIPEI),   # 開（不重觸發）
        ]
        fired = await self._run_loop_over(t)
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0].hour, 9)

    async def test_lunch_return_is_also_an_edge(self):
        t = [
            datetime(2026, 9, 7, 12, 30, tzinfo=TAIPEI),  # 午休（關）
            datetime(2026, 9, 7, 13, 0, tzinfo=TAIPEI),   # 回來（開）← 邊界
            datetime(2026, 9, 7, 13, 1, tzinfo=TAIPEI),
        ]
        fired = await self._run_loop_over(t)
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0].hour, 13)

    async def test_loop_survives_a_crashing_round(self):
        boom = AsyncMock(side_effect=[RuntimeError("db down"), None])
        t = [
            datetime(2026, 9, 7, 8, 59, tzinfo=TAIPEI),
            datetime(2026, 9, 7, 9, 0, tzinfo=TAIPEI),   # 這輪炸
            datetime(2026, 9, 7, 12, 30, tzinfo=TAIPEI),  # 關（重置邊界）
            datetime(2026, 9, 7, 13, 0, tzinfo=TAIPEI),   # 再開 → 第二次機會
        ]
        seq = iter(t)
        sleeps = {"n": 0}

        async def fake_sleep(_):
            sleeps["n"] += 1
            if sleeps["n"] >= len(t):
                raise asyncio.CancelledError

        class _DT:
            @staticmethod
            def now(tz=None):
                return next(seq)

        with patch.object(opening_summary, "send_opening_summaries_once", new=boom), \
             patch.object(opening_summary, "datetime", _DT), \
             patch.object(opening_summary.asyncio, "sleep",
                          new=AsyncMock(side_effect=fake_sleep)):
            with self.assertRaises(asyncio.CancelledError):
                await opening_summary.opening_summary_loop(_app())
        self.assertEqual(boom.await_count, 2, "炸一輪之後迴圈要活著等下個邊界")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
