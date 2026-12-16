"""顧客傳圖片時，圖片不會被送進聊天核心。

這份檔案原本是對 `app/channels/line_channel.py` 做字串比對：

    self.assertNotIn("core.handle(data", source)

那句話想守的是「圖片的內容不可以餵給 AI」，但它守不住，因為它比對的是
原始碼長什麼樣，不是程式做了什麼。兩個方向都會出事：

  * 有人在圖片分支上面寫一行註解解釋「這裡刻意不做 core.handle(data...)」——
    測試當場永遠紅，而程式完全正確。註解寫得越清楚越容易中。
  * 有人真的把圖片餵進去，但寫成 `await core.handle(payload["data"]...)`，
    字面對不上，測試照樣綠——這才是真正可怕的那一半。

現在改成把一則真的圖片事件送進 webhook，然後問一個只有行為答得出來的問題：
**聊天核心到底被呼叫了幾次？** 同一批裡刻意再放一則文字訊息，
證明這個量測方式抓得到呼叫——不然「0 次」也可能只是因為測試根本沒接上線。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import inspect
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".venv" / "Lib" / "site-packages"))
sys.path.insert(0, str(ROOT))

from app.channels import line_channel
from app.channels.line_channel import (
    LINE_DATA_API,
    _capture_line_image,
    _finish_media_task,
    _non_text_notice,
)
from app.tenants import Tenant

DESTINATION = "Uffffffffffffffffffffffffffffffff"
CHANNEL_SECRET = "test-channel-secret"
CHANNEL_TOKEN = "test-channel-token"


def _event(message: dict, *, event_id: str) -> dict:
    return {
        "type": "message",
        "replyToken": f"reply-{event_id}",
        "timestamp": 1735689600000,
        "webhookEventId": event_id,
        "source": {"type": "user", "userId": "U-customer-1"},
        "message": message,
    }


def _signature(body: bytes) -> str:
    mac = hmac.new(CHANNEL_SECRET.encode("utf-8"), body, hashlib.sha256).digest()
    return base64.b64encode(mac).decode("utf-8")


class _RecordingStore:
    """夠用就好的假倉庫：只記下被問到的事，不假裝自己是資料庫。

    用假倉庫而不是真 schema，是因為這條測試要問的是「聊天核心有沒有被呼叫」，
    那是 line_channel 自己的分流邏輯，跟資料怎麼存無關。真資料庫在這裡
    只會讓測試變慢、失敗訊息變遠。（要驗存取行為的測試在 db_isolated_schema.py 那條路上。）
    """

    def __init__(self):
        self.context_limits: list[int] = []
        self.messages: list[tuple[str, str]] = []

    async def get_or_create_conversation(self, _tenant_id, _channel, _user_id):
        return {"id": 1, "status": "bot", "preferred_lang": "zh-TW"}

    async def get_handoff_flow(self, _conversation_id):
        return None

    async def set_handoff_flow(self, _conversation_id, _state):
        return None

    async def refresh_conversation_memory(self, _conversation_id):
        return None

    async def get_context_history(self, _conversation_id, limit: int):
        self.context_limits.append(limit)
        return []

    async def save_message(self, _conversation_id, role, text, **_kw):
        self.messages.append((role, text))

    async def set_lang(self, _conversation_id, _lang):
        return None

    async def count_recent_low_score(self, _conversation_id, _threshold):
        return 0

    async def count_recent_casual_replies(self, _conversation_id):
        return 0


class _RecordingCore:
    """聊天核心的替身。每一次呼叫都留下完整的第一個參數，之後才問得出「它拿到了什麼」。"""

    def __init__(self):
        self.calls: list[str] = []

    async def handle(self, user_message, _tenant, **_kw):
        self.calls.append(user_message)
        return SimpleNamespace(
            text="收到您的問題了。", sources=[], handoff=False, handoff_reason=None,
            top_score=0.9, cited_chunk_ids=None, model_used="fake", latency_ms=1,
            options=None,
        )


class ImageNeverReachesTheChatCoreTests(unittest.TestCase):
    def setUp(self):
        # 去重表是模組級狀態，跨測試會互相汙染。
        line_channel._seen_events.clear()
        self.addCleanup(line_channel._seen_events.clear)

    def _post(self, events: list[dict]):
        store = _RecordingStore()
        core = _RecordingCore()
        captured_images: list[dict] = []
        tenant = Tenant(id=21, slug="uttec", name="尋易")
        tenants = SimpleNamespace(
            by_line_destination=lambda d: (tenant, {
                "channel_secret": CHANNEL_SECRET,
                "channel_token": CHANNEL_TOKEN,
            }) if d == DESTINATION else None,
        )
        media_tasks: set = set()
        app = SimpleNamespace(state=SimpleNamespace(
            tenants=tenants, store=store, core=core, media_tasks=media_tasks))
        body = json.dumps({"destination": DESTINATION, "events": events}).encode("utf-8")

        async def fake_capture(_app, event, _tenant, _token):
            captured_images.append(event)

        async def noop(*_a, **_kw):
            return None

        async def run():
            request = SimpleNamespace(
                body=lambda: asyncio.sleep(0, result=body), app=app)
            result = await line_channel.line_webhook(
                request, x_line_signature=_signature(body))
            # 事件全部丟背景任務處理，要讓它們跑完才問得出結果。
            pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            return result

        with patch.object(line_channel, "_capture_line_image", fake_capture), \
             patch.object(line_channel, "_record_member_event", noop), \
             patch.object(line_channel, "reply", noop), \
             patch.object(line_channel, "show_loading", noop), \
             patch.object(line_channel.logger, "exception") as logged:
            asyncio.run(run())

        # `_handle_event` 整段包在 `except Exception` 裡。少給假倉庫一個方法，
        # 錯誤會被吞掉，測試看起來只是「核心 0 次呼叫」——跟真的沒送圖給 AI
        # 長得一模一樣。所以這裡先確認沒有任何東西被默默吞掉。
        self.assertEqual(logged.call_args_list, [],
                         "事件處理過程中有例外被吞掉，下面的斷言都不算數")
        return store, core, captured_images, media_tasks

    def test_an_image_is_stored_in_the_background_and_never_handed_to_the_ai(self):
        image = _event({"type": "image", "id": "msg-image"}, event_id="evt-image")
        text = _event({"type": "text", "id": "msg-text", "text": "我昨天走路的時候覺得有點卡卡的"},
                      event_id="evt-text")

        _store, core, captured_images, media_tasks = self._post([image, text])

        # 先證明這個量測抓得到呼叫：同一批裡的文字訊息確實進了聊天核心。
        # 少了這一句，「圖片沒進核心」也可能只是因為測試根本沒接上線。
        self.assertEqual(core.calls, ["我昨天走路的時候覺得有點卡卡的"],
                         "文字訊息本來就該進聊天核心；沒進代表這條測試量錯了東西")
        # 圖片訊息從頭到尾沒有出現在核心收到的任何一個參數裡。
        self.assertNotIn("msg-image", "\n".join(core.calls))
        # 圖片走的是另一條路：背景保存，而且事件本人被完整交出去。
        self.assertEqual([e["message"]["id"] for e in captured_images], ["msg-image"])
        # 背景任務必須被登記，否則關機時沒有人等它，圖片會存到一半。
        self.assertEqual(len(media_tasks), 0,
                         "任務跑完後要從登記簿移除，不然這個 set 會無限長大")

    def test_the_capture_task_is_registered_while_it_runs(self):
        """任務跑完才移除，跑的當下必須在登記簿上——關機時靠它決定要等誰。"""
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_capture(_app, _event, _tenant, _token):
            started.set()
            await release.wait()

        media_tasks: set = set()
        tenant = Tenant(id=21, slug="uttec", name="尋易")
        app = SimpleNamespace(state=SimpleNamespace(media_tasks=media_tasks))
        image = _event({"type": "image", "id": "msg-image"}, event_id="evt-slow")

        async def run():
            task = asyncio.create_task(slow_capture(app, image, tenant, CHANNEL_TOKEN))
            media_tasks.add(task)
            task.add_done_callback(lambda done: _finish_media_task(app, done))
            await started.wait()
            self.assertIn(task, media_tasks, "跑到一半的圖片任務必須留在登記簿上")
            release.set()
            await task
            return task

        task = asyncio.run(run())
        self.assertNotIn(task, media_tasks, "跑完就該離開登記簿")

    def test_a_failed_capture_is_reported_instead_of_swallowed(self):
        """背景任務的例外不會自己浮出來——沒有人碰 `task.result()` 就永遠沉在水裡。

        這是 `_finish_media_task` 唯一的理由。原本這件事是用
        `assertIn("task.result()", source)` 守的，那只證明「有人打了這幾個字」，
        不證明例外真的被撈起來。現在讓一個任務真的炸掉，看 log 有沒有出現。
        """
        media_tasks: set = set()
        app = SimpleNamespace(state=SimpleNamespace(media_tasks=media_tasks))

        async def boom():
            raise RuntimeError("圖片存到一半炸了")

        async def run():
            task = asyncio.create_task(boom())
            media_tasks.add(task)
            await asyncio.gather(task, return_exceptions=True)
            return task

        with self.assertLogs(line_channel.logger, level="ERROR") as logs:
            task = asyncio.run(run())
            _finish_media_task(app, task)

        self.assertTrue(any("背景任務未預期失敗" in line for line in logs.output),
                        f"失敗的圖片任務沒有被記下來：{logs.output}")
        self.assertNotIn(task, media_tasks)


class LineMediaCaptureTests(unittest.TestCase):
    def test_image_notice_is_honest_and_traditional_chinese(self):
        text = _non_text_notice("image")
        self.assertIn("無法辨識圖片", text)
        self.assertIn("敏感個資", text)
        self.assertNotIn("识", text)

    def test_line_downloads_from_the_official_content_endpoint(self):
        """圖片內容只能跟 api-data 拿；一般 API 網域回不了二進位內容。"""
        self.assertEqual(LINE_DATA_API, "https://api-data.line.me/v2/bot")

    def test_the_stored_marker_says_the_image_was_not_sent_to_ai(self):
        """這一條**刻意**仍然是字串比對，因為它守的就是一段字串。

        `customer_image_stored:not_sent_to_ai` 是寫進 messages 資料表的標記文字，
        客服在工作台上看到的就是它。它的「值」本身才是規格，不是某個呼叫。

        退一步的地方在於比對的位置：真的跑一次 `_capture_line_image` 需要
        真的連線池、httpx 串流與私有圖片儲存，那三樣都跟這句標記無關。
        所以只把範圍縮到這支函式的原始碼（而不是整份 line_channel.py），
        讓「哪裡該出現這句標記」這件事還是被釘住的。
        """
        self.assertIn("customer_image_stored:not_sent_to_ai",
                      inspect.getsource(_capture_line_image))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
