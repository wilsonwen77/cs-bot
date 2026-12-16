"""Telegram 薄轉接器測試：update 解析＋webhook 行為（假 tenants/store/core，patch 送出與管線）。

含負向對照：
- 非文字訊息不進管線、不送出。
- secret 不符回 403、不進管線。
- 對應品牌不存在時回提示、不進管線。
"""
from __future__ import annotations

import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.channels import telegram_channel  # noqa: E402
from app.channel_pipeline import InboundResult  # noqa: E402

TEXT_UPDATE = {"message": {"text": "哈囉", "chat": {"id": 555}, "from": {"id": 999}}}


def make_client(tenant=SimpleNamespace(id=1, slug="default")):
    app = FastAPI()
    app.include_router(telegram_channel.router)
    app.state.tenants = SimpleNamespace(by_slug=lambda slug: tenant)
    app.state.store = object()
    app.state.core = object()
    return TestClient(app)


class TelegramExtractTests(unittest.TestCase):
    def test_extract_text_message(self):
        self.assertEqual(telegram_channel._extract(TEXT_UPDATE), ("哈囉", 555, "999"))

    def test_extract_falls_back_to_chat_id_when_no_from(self):
        text, chat_id, uid = telegram_channel._extract({"message": {"text": "hi", "chat": {"id": 77}}})
        self.assertEqual((text, chat_id, uid), ("hi", 77, "77"))

    def test_extract_non_message_update(self):
        self.assertEqual(telegram_channel._extract({"my_chat_member": {}}), (None, None, None))

    def test_extract_non_text_message(self):
        text, _chat, _uid = telegram_channel._extract(
            {"message": {"sticker": {}, "chat": {"id": 1}, "from": {"id": 2}}})
        self.assertIsNone(text, "貼圖等非文字回 text=None")


class TelegramWebhookTests(unittest.TestCase):
    def test_text_message_runs_pipeline_and_sends_reply(self):
        client = make_client()
        with patch.object(telegram_channel, "run_inbound",
                          new=AsyncMock(return_value=InboundResult(reply_text="回覆你", handed_off=False))) as ri, \
             patch.object(telegram_channel, "send_message", new=AsyncMock(return_value=True)) as sm:
            resp = client.post("/telegram/webhook", json=TEXT_UPDATE)
        self.assertEqual(resp.status_code, 200)
        ri.assert_awaited_once()
        sm.assert_awaited_once()
        self.assertEqual(sm.await_args.args, (555, "回覆你"), "送回同一個 chat、內容為管線回覆")

    def test_non_text_ignored_no_pipeline_no_send(self):
        client = make_client()
        with patch.object(telegram_channel, "run_inbound", new=AsyncMock()) as ri, \
             patch.object(telegram_channel, "send_message", new=AsyncMock()) as sm:
            resp = client.post("/telegram/webhook",
                               json={"message": {"sticker": {}, "chat": {"id": 1}, "from": {"id": 2}}})
        self.assertEqual(resp.status_code, 200)
        ri.assert_not_awaited()
        sm.assert_not_awaited()

    def test_bad_secret_rejected_no_pipeline(self):
        client = make_client()
        with patch.object(telegram_channel.settings, "telegram_webhook_secret", "s3cret"), \
             patch.object(telegram_channel, "run_inbound", new=AsyncMock()) as ri:
            resp = client.post("/telegram/webhook", json=TEXT_UPDATE,
                               headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"})
        self.assertEqual(resp.status_code, 403)
        ri.assert_not_awaited()

    def test_good_secret_passes(self):
        client = make_client()
        with patch.object(telegram_channel.settings, "telegram_webhook_secret", "s3cret"), \
             patch.object(telegram_channel, "run_inbound",
                          new=AsyncMock(return_value=InboundResult(reply_text="ok"))) as ri, \
             patch.object(telegram_channel, "send_message", new=AsyncMock(return_value=True)):
            resp = client.post("/telegram/webhook", json=TEXT_UPDATE,
                               headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"})
        self.assertEqual(resp.status_code, 200)
        ri.assert_awaited_once()

    def test_unknown_tenant_sends_error_no_pipeline(self):
        client = make_client(tenant=None)
        with patch.object(telegram_channel, "run_inbound", new=AsyncMock()) as ri, \
             patch.object(telegram_channel, "send_message", new=AsyncMock(return_value=True)) as sm:
            resp = client.post("/telegram/webhook", json=TEXT_UPDATE)
        self.assertEqual(resp.status_code, 200)
        ri.assert_not_awaited()
        sm.assert_awaited_once()  # 回了「設定異常」提示、但沒跑 AI


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
