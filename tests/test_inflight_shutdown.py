"""部署時進來的顧客訊息，要嘛處理完，要嘛留下看得見的紀錄。

## 這一檔守的病

webhook 收到 LINE 事件後立刻回 200，處理丟背景 task（`line_channel` 開頭第 1 點）。
回了 200 之後 LINE 就認定送達、不會重送，所以那個 task 是顧客那句話**唯一**的存在。
部署當下行程被停掉，task 沒跑完，於是：顧客永遠等不到回覆，
而對話紀錄、缺口報表、log 裡全都沒有那一則。

**這種失敗長得跟「那個時段剛好沒人來訊」一模一樣。**
兩者在資料上完全無法區分，所以它可以持續發生而沒有人發現——
以每天 3-8 則、每千次部署掉一則估算，它不會大到有人抱怨，只會一直掉。

## 為什麼是行為測試，不是比對原始碼

這個 repo 剛拆掉一批「只知道某一行怎麼拼」的假護欄（見 test_guard_quality.py）：
註解與 docstring 會把 `assertIn("await inflight.drain", SOURCE)` 這種測試
騙成永遠綠。所以底下每一條問的都是**顧客的處境**：

    那則訊息最後被處理完了嗎？
    沒處理完的話，磁碟上查得到它嗎？

沒有一條去看程式碼長什麼樣子。要驗證這一點，把 `inflight.track` 換回
`asyncio.create_task` 再跑一次——紅的必須是 `test_shutdown_finishes_...`
那一條的「處理完成數 0 != 1」，不是 import 失敗或名稱錯誤。

## 三條防線的分工

    收得完就收完   drain() 等背景 task 跑完 → 顧客照常收到回覆
    等不到要留痕   超過上限的被取消，但落在 dropped/ 並吼一行 warning
    硬砍也要留痕   Stop-Process -Force 不給任何程式碼執行機會，
                   靠「事件進來就先寫、處理完才刪」的檔案反推現場
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import inflight                                             # noqa: E402
from app.channels import line_channel                                # noqa: E402

DESTINATION = "Uffffffffffffffffffffffffffffffff"
CHANNEL_SECRET = "test-channel-secret"


def _payload(text: str = "請問這件有 M 號嗎", event_id: str = "evt-1") -> bytes:
    return json.dumps({
        "destination": DESTINATION,
        "events": [{
            "type": "message",
            "replyToken": "reply-token-1",
            "webhookEventId": event_id,
            "source": {"type": "user", "userId": "U-customer-1"},
            "message": {"type": "text", "id": "msg-1", "text": text},
        }],
    }).encode("utf-8")


def _signature(body: bytes) -> str:
    mac = hmac.new(CHANNEL_SECRET.encode("utf-8"), body, hashlib.sha256).digest()
    return base64.b64encode(mac).decode("utf-8")


def _request(body: bytes):
    """最小的假 request。刻意**不**預先準備 state.inflight——
    正式的 lifespan 會準備，但假 app 不會，而「忘了準備」的下場必須是
    照樣被追蹤，不能是靜靜地不追蹤。
    """
    tenant = SimpleNamespace(id=21, slug="uttec", name="尋易")
    tenants = SimpleNamespace(by_line_destination=lambda d: (tenant, {
        "channel_secret": CHANNEL_SECRET, "channel_token": "tok",
    }) if d == DESTINATION else None)

    async def read_body():
        return body

    return SimpleNamespace(
        body=read_body,
        app=SimpleNamespace(state=SimpleNamespace(tenants=tenants, media_tasks=set())),
    )


class _LedgerCase(unittest.IsolatedAsyncioTestCase):
    """共用：把帳本指到暫存目錄，別碰真的 data/inflight。"""

    def setUp(self):
        line_channel._seen_events.clear()
        self.addCleanup(line_channel._seen_events.clear)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ledger = Path(self._tmp.name) / "inflight"
        # 直接換掉模組變數，而不是給正式程式加一個「只有測試會呼叫」的設定函式：
        # 那種函式在 test_orphan_budget.py 眼中就是孤兒，而且它說得對。
        patcher = mock.patch.object(inflight, "_LEDGER_DIR", self.ledger)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _dropped(self) -> list[dict]:
        folder = self.ledger / "dropped"
        if not folder.is_dir():
            return []
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("*.json"))]


class ShutdownFinishesInFlightMessages(_LedgerCase):
    """第一條：收得完就收完。"""

    async def test_shutdown_finishes_message_that_arrived_during_deploy(self):
        """顧客在部署那幾秒送出的訊息，關機收尾要等它處理完。

        這是整個修復的主張。沒有追蹤的話 drain() 看不到這個 task，
        它會在行程結束時消失，`handled` 永遠是空的。
        """
        body = _payload()
        request = _request(body)
        handled: list[str] = []
        started = asyncio.Event()

        async def slow_handle(_app, event, _tenant, _token):
            started.set()
            await asyncio.sleep(0.3)          # 模擬 RAG + LLM
            handled.append(event["message"]["text"])

        with mock.patch.object(line_channel, "_handle_event", slow_handle):
            response = await line_channel.line_webhook(
                request, x_line_signature=_signature(body))
            await started.wait()

            # LINE 已經收到 200 了——從這一刻起，這則訊息不會再被送來第二次。
            self.assertEqual(response, {"ok": True})
            self.assertEqual(handled, [], "重現條件不成立：處理竟然已經做完了")

            abandoned = await inflight.drain(request.app, timeout=5)

        self.assertEqual(handled, ["請問這件有 M 號嗎"],
                         "關機時沒有等這則訊息處理完，顧客收不到回覆")
        self.assertEqual(abandoned, [], "正常收完不該有任何被放棄的紀錄")
        self.assertEqual(self._dropped(), [], "順利處理完卻留下遺失紀錄，會誤導查案的人")

    async def test_completed_message_leaves_no_marker_behind(self):
        """處理完成就要把帳本檔刪掉，否則下次啟動會把好人誤報成受害者。"""
        body = _payload()
        request = _request(body)
        done = asyncio.Event()

        async def quick_handle(_app, _event, _tenant, _token):
            done.set()

        with mock.patch.object(line_channel, "_handle_event", quick_handle):
            await line_channel.line_webhook(request, x_line_signature=_signature(body))
            await done.wait()
            await inflight.drain(request.app, timeout=5)

        leftovers = list(self.ledger.glob("*.json"))
        self.assertEqual(leftovers, [], f"處理完了卻留下帳本檔：{leftovers}")


class AbandonedMessagesLeaveATrace(_LedgerCase):
    """第二條：等不到的也要查得到。價值最高的一條——
    它讓「沒發生」跟「發生了但我們不知道」分得開。
    """

    async def test_message_too_slow_to_drain_is_recorded_not_silently_dropped(self):
        body = _payload(text="我要退貨")
        request = _request(body)
        started = asyncio.Event()

        async def stuck_handle(_app, _event, _tenant, _token):
            started.set()
            await asyncio.sleep(30)           # 這輩子都收不完

        with mock.patch.object(line_channel, "_handle_event", stuck_handle):
            await line_channel.line_webhook(request, x_line_signature=_signature(body))
            await started.wait()
            with self.assertLogs("app.inflight", level="WARNING") as captured:
                abandoned = await inflight.drain(request.app, timeout=0.2)

        self.assertEqual(len(abandoned), 1, "來不及處理的訊息沒有被回報出來")
        self.assertEqual(abandoned[0]["event_id"], "evt-1")
        self.assertEqual(abandoned[0]["tenant"], "uttec")
        self.assertEqual(abandoned[0]["user_id"], "U-customer-1")

        # log 要吼，而且吼的是固定代碼——出事的人是用 grep 找它。
        self.assertTrue(
            any(inflight.CODE_DRAIN_TIMEOUT in line for line in captured.output),
            f"沒有可搜尋的告警代碼：{captured.output}")

        # 磁碟上也要留得住，log 會輪替、會被洗掉。
        dropped = self._dropped()
        self.assertEqual(len(dropped), 1, "被放棄的訊息沒有落在 dropped/")
        self.assertEqual(dropped[0]["outcome"], "abandoned_at_shutdown")
        self.assertEqual(dropped[0]["event_id"], "evt-1")

    async def test_quiet_period_and_lost_message_look_different(self):
        """沒人來訊 vs 有人來訊但沒處理完，兩者必須留下不同的痕跡。

        這是整件事的核心：在修好之前，這兩種情況在資料上一模一樣。
        """
        idle_request = _request(_payload())
        idle_abandoned = await inflight.drain(idle_request.app, timeout=0.2)

        self.assertEqual(idle_abandoned, [], "沒人來訊卻報告有訊息遺失")
        self.assertEqual(self._dropped(), [], "沒人來訊卻留下遺失紀錄")

        body = _payload(event_id="evt-busy")
        busy_request = _request(body)
        started = asyncio.Event()

        async def stuck_handle(_app, _event, _tenant, _token):
            started.set()
            await asyncio.sleep(30)

        with mock.patch.object(line_channel, "_handle_event", stuck_handle):
            await line_channel.line_webhook(busy_request, x_line_signature=_signature(body))
            await started.wait()
            busy_abandoned = await inflight.drain(busy_request.app, timeout=0.2)

        self.assertEqual(len(busy_abandoned), 1)
        self.assertNotEqual(idle_abandoned, busy_abandoned,
                            "安靜時段與遺失訊息留下同樣的痕跡，等於沒有痕跡")


class HardKillLeavesATrace(_LedgerCase):
    """第三條：連 `Stop-Process -Force` 都要查得到。

    TerminateProcess 不給任何 Python 程式碼執行機會——那一刻連 log handler
    都不會被叫到。所以帳本是「先寫、後刪」：沒被刪掉的檔案就是沒處理完的事件。
    """

    async def test_marker_exists_while_message_is_still_being_handled(self):
        body = _payload(event_id="evt-hardkill")
        request = _request(body)
        started = asyncio.Event()

        async def stuck_handle(_app, _event, _tenant, _token):
            started.set()
            await asyncio.sleep(30)

        with mock.patch.object(line_channel, "_handle_event", stuck_handle):
            await line_channel.line_webhook(request, x_line_signature=_signature(body))
            await started.wait()

            # 這一刻等同「行程被硬砍」：磁碟上必須已經有這則訊息的存在證明。
            markers = [json.loads(p.read_text(encoding="utf-8"))
                       for p in self.ledger.glob("*.json")]
            self.assertEqual(len(markers), 1,
                             "訊息處理到一半時磁碟上沒有紀錄，硬砍後就查無此人")
            self.assertEqual(markers[0]["event_id"], "evt-hardkill")
            self.assertEqual(markers[0]["kind"], "line_text_message")

            await inflight.drain(request.app, timeout=0.2)

    def test_startup_reports_leftovers_from_a_previous_hard_kill(self):
        """下次啟動要把上一輪剩下的帳本撿起來喊出來，並歸檔留存。"""
        self.ledger.mkdir(parents=True, exist_ok=True)
        (self.ledger / "1757000000000-abcd1234.json").write_text(json.dumps({
            "id": "1757000000000-abcd1234",
            "kind": "line_text_message",
            "tenant": "uttec",
            "event_id": "evt-previous-run",
            "user_id": "U-customer-9",
            "received_at": "2026-09-06T02:00:00+00:00",
            "pid": 4242,
        }, ensure_ascii=False), encoding="utf-8")

        with self.assertLogs("app.inflight", level="WARNING") as captured:
            leftovers = inflight.report_leftovers()

        self.assertEqual(len(leftovers), 1, "上一輪遺失的訊息沒有被撿出來")
        self.assertEqual(leftovers[0]["event_id"], "evt-previous-run")
        self.assertEqual(leftovers[0]["outcome"], "lost_to_hard_kill")
        self.assertTrue(
            any(inflight.CODE_LEFTOVER in line for line in captured.output),
            f"沒有可搜尋的告警代碼：{captured.output}")

        dropped = self._dropped()
        self.assertEqual(len(dropped), 1, "撿出來卻沒有歸檔，下次就找不到了")
        self.assertEqual(list(self.ledger.glob("*.json")), [],
                         "撿過的帳本檔沒有清掉，每次啟動都會重報同一則")

    def test_clean_startup_reports_nothing(self):
        """沒有遺失時不能喊狼來了——會叫的護欄天天叫就等於沒有護欄。"""
        self.ledger.mkdir(parents=True, exist_ok=True)
        self.assertEqual(inflight.report_leftovers(), [])
        self.assertEqual(self._dropped(), [])


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
