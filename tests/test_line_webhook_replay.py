"""LINE webhook 重放防護。

守的是成本與對話品質：簽章驗證只證明「這份 body 是 LINE 簽的」，不證明
「這是第一次送來」。攔到一次合法請求就無限重送，每次都會跑完整 RAG＋LLM，
既燒帳單也把重複訊息塞進顧客紀錄。這組測試釘住四件事：
重複事件不重跑、不同事件不受影響、時間窗過期會回收、缺欄位時放行不掛掉。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".venv" / "Lib" / "site-packages"))
sys.path.insert(0, str(ROOT))

from app.channels import line_channel
from app.tenants import Tenant

DESTINATION = "Uffffffffffffffffffffffffffffffff"
CHANNEL_SECRET = "test-channel-secret"
CHANNEL_TOKEN = "test-channel-token"


def _text_event(event_id: str = "evt-1", *, message_id: str = "msg-1",
                text: str = "你好", timestamp: int = 1735689600000) -> dict:
    event = {
        "type": "message",
        "replyToken": "reply-token-1",
        "timestamp": timestamp,
        "source": {"type": "user", "userId": "U-customer-1"},
        "message": {"type": "text", "id": message_id, "text": text},
    }
    if event_id is not None:
        event["webhookEventId"] = event_id
    return event


def _payload(events: list[dict]) -> bytes:
    return json.dumps({"destination": DESTINATION, "events": events}).encode("utf-8")


def _signature(body: bytes) -> str:
    mac = hmac.new(CHANNEL_SECRET.encode("utf-8"), body, hashlib.sha256).digest()
    return base64.b64encode(mac).decode("utf-8")


def _request(body: bytes):
    tenant = Tenant(id=21, slug="uttec", name="尋易")
    tenants = SimpleNamespace(
        by_line_destination=lambda d: (tenant, {
            "channel_secret": CHANNEL_SECRET,
            "channel_token": CHANNEL_TOKEN,
        }) if d == DESTINATION else None,
    )

    async def _body():
        return body

    return SimpleNamespace(
        body=_body,
        app=SimpleNamespace(state=SimpleNamespace(tenants=tenants, media_tasks=set())),
    )


class LineWebhookReplayTests(unittest.TestCase):
    def setUp(self):
        # 去重表是模組級狀態；每條測試都從乾淨狀態開始，避免互相汙染。
        line_channel._seen_events.clear()
        self.addCleanup(line_channel._seen_events.clear)

    def _post(self, events: list[dict]) -> tuple[list[dict], list[str], dict]:
        """送一次 webhook，回傳（被真正處理的事件、被回覆的歡迎詞、HTTP 回應）。"""
        handled: list[dict] = []
        welcomed: list[str] = []

        async def fake_handle(_app, event, _tenant, _token):
            handled.append(event)

        async def fake_reply(token, _text, _access_token, _options=None):
            welcomed.append(token)

        body = _payload(events)
        request = _request(body)

        async def run():
            result = await line_channel.line_webhook(request, x_line_signature=_signature(body))
            # 事件是丟背景任務處理的，讓那些任務有機會跑起來再斷言。
            await asyncio.sleep(0)
            return result

        with patch.object(line_channel, "_handle_event", fake_handle), \
             patch.object(line_channel, "reply", fake_reply):
            response = asyncio.run(run())
        return handled, welcomed, response

    def test_replaying_the_same_event_processes_it_only_once(self):
        event = _text_event("evt-replay")
        first, _, first_response = self._post([event])
        second, _, second_response = self._post([event])

        self.assertEqual(len(first), 1, "第一次必須正常處理")
        self.assertEqual(second, [], "同一個事件重送不可以再跑一次 RAG＋LLM")
        # 重複事件必須安靜丟棄。回非 200 會讓 LINE 判定失敗、再重送一次，反而更糟。
        self.assertEqual(first_response, {"ok": True})
        self.assertEqual(second_response, {"ok": True})

    def test_a_duplicate_inside_one_batch_is_dropped_too(self):
        event = _text_event("evt-batch")
        handled, _, _ = self._post([event, dict(event)])
        self.assertEqual(len(handled), 1)

    def test_different_events_are_all_processed(self):
        handled, _, _ = self._post([
            _text_event("evt-a", message_id="msg-a"),
            _text_event("evt-b", message_id="msg-b"),
        ])
        self.assertEqual(len(handled), 2, "不同事件不可以被去重擋掉")

    def test_the_same_words_twice_from_a_real_customer_still_get_answered(self):
        # 真顧客連打兩句一模一樣的話，LINE 會給兩個不同的事件 id，必須各處理一次。
        first, _, _ = self._post([_text_event("evt-1", message_id="msg-1", text="在嗎")])
        second, _, _ = self._post([_text_event("evt-2", message_id="msg-2", text="在嗎")])
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)

    def test_follow_events_are_deduplicated_as_well(self):
        follow = {"type": "follow", "webhookEventId": "evt-follow",
                  "replyToken": "reply-follow", "source": {"userId": "U-customer-1"}}
        _, first_welcomes, _ = self._post([follow])
        _, second_welcomes, _ = self._post([follow])
        self.assertEqual(len(first_welcomes), 1)
        self.assertEqual(second_welcomes, [], "重送的 follow 不該再發一次歡迎詞")

    def test_events_without_any_id_are_still_handled(self):
        # 缺欄位不可以讓整個 webhook 掛掉，也不可以把合法訊息吃掉：放行。
        event = _text_event(None)
        event["message"].pop("id")
        first, _, _ = self._post([event])
        second, _, _ = self._post([dict(event)])
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1, "取不到事件鍵時應放行，寧可多處理一次")

    def test_message_id_and_timestamp_are_used_when_webhook_event_id_is_missing(self):
        no_event_id = _text_event(None, message_id="msg-fallback")
        first, _, _ = self._post([no_event_id])
        second, _, _ = self._post([dict(no_event_id)])
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [], "沒有 webhookEventId 時要退回 message.id + timestamp 去重")

    def test_entries_older_than_the_window_stop_blocking(self):
        event = _text_event("evt-expiring")
        first, _, _ = self._post([event])
        self.assertEqual(len(first), 1)
        # 把紀錄時間往前推超過時間窗，模擬過期。
        for key in list(line_channel._seen_events):
            line_channel._seen_events[key] -= line_channel._EVENT_TTL_SECONDS + 1
        second, _, _ = self._post([event])
        self.assertEqual(len(second), 1, "超過時間窗的舊紀錄不該永遠擋著")

    def test_expired_entries_are_evicted_so_memory_stays_bounded(self):
        now = 10_000.0
        stale_age = line_channel._EVENT_TTL_SECONDS + 1
        for i in range(line_channel._EVENT_CACHE_MAX):
            line_channel._seen_events[f"stale-{i}"] = now - stale_age
        self.assertFalse(line_channel._is_replayed_event("fresh-key", now))
        # 過期紀錄應該被回收，不是無限累積。
        self.assertLess(len(line_channel._seen_events), line_channel._EVENT_CACHE_MAX)
        self.assertIn("fresh-key", line_channel._seen_events)

    def test_cache_never_grows_past_the_cap_even_with_no_expired_entries(self):
        now = 10_000.0
        for i in range(line_channel._EVENT_CACHE_MAX):
            line_channel._seen_events[f"live-{i}"] = now - i * 0.001
        for i in range(50):
            line_channel._is_replayed_event(f"new-{i}", now)
        self.assertLessEqual(len(line_channel._seen_events), line_channel._EVENT_CACHE_MAX,
                             "容量上限存在的理由就是記憶體不能無限長")

    def test_dedup_runs_after_signature_verification(self):
        # 順序反了就等於讓沒驗簽的垃圾請求污染去重表。
        source = (ROOT / "app" / "channels" / "line_channel.py").read_text(encoding="utf-8")
        verify_at = source.index("if not verify_signature(")
        dedup_at = source.index("_is_replayed_event(key, now)")
        self.assertLess(verify_at, dedup_at)

    def test_a_forged_replay_without_a_valid_signature_is_still_rejected(self):
        from fastapi import HTTPException

        body = _payload([_text_event("evt-forged")])
        request = _request(body)
        with self.assertRaises(HTTPException) as caught:
            asyncio.run(line_channel.line_webhook(request, x_line_signature="not-a-signature"))
        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(line_channel._seen_events, {},
                         "驗簽失敗的請求不可以在去重表留下任何痕跡")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
