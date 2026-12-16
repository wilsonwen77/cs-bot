"""WhatsApp／Messenger／Instagram 三通路 webhook：GET 驗證、POST 收訊→管線→送出、簽章拒絕。

用假 tenants/store/core，patch 各通路的 run_inbound 與送出函式。預設 app_secret 空＝簽章放行（開發），
另有「設了 app_secret＋壞簽章→403」的負向對照。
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

from app.channels import instagram_channel, messenger_channel, whatsapp_channel  # noqa: E402
from app.channel_pipeline import InboundResult  # noqa: E402

WA_UPDATE = {"entry": [{"changes": [{"value": {"messages": [
    {"from": "886900", "type": "text", "text": {"body": "哈囉"}}]}}]}]}
MSG_UPDATE = {"entry": [{"messaging": [{"sender": {"id": "u1"}, "message": {"text": "哈囉"}}]}]}


def make_client(module, tenant=SimpleNamespace(id=1, slug="default")):
    app = FastAPI()
    app.include_router(module.router)
    app.state.tenants = SimpleNamespace(by_slug=lambda slug: tenant)
    app.state.store = object()
    app.state.core = object()
    return TestClient(app)


class WhatsAppTests(unittest.TestCase):
    def test_get_verify_echoes_challenge(self):
        client = make_client(whatsapp_channel)
        with patch.object(whatsapp_channel.settings, "whatsapp_verify_token", "vt"):
            resp = client.get("/whatsapp/webhook",
                              params={"hub.mode": "subscribe", "hub.verify_token": "vt", "hub.challenge": "CHAL"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.text, "CHAL")

    def test_get_verify_wrong_token_403(self):
        client = make_client(whatsapp_channel)
        with patch.object(whatsapp_channel.settings, "whatsapp_verify_token", "vt"):
            resp = client.get("/whatsapp/webhook",
                              params={"hub.mode": "subscribe", "hub.verify_token": "bad", "hub.challenge": "C"})
        self.assertEqual(resp.status_code, 403)

    def test_post_text_runs_pipeline_and_sends(self):
        client = make_client(whatsapp_channel)
        with patch.object(whatsapp_channel, "run_inbound",
                          new=AsyncMock(return_value=InboundResult(reply_text="回覆"))) as ri, \
             patch.object(whatsapp_channel, "send_message", new=AsyncMock(return_value=True)) as sm:
            resp = client.post("/whatsapp/webhook", json=WA_UPDATE)
        self.assertEqual(resp.status_code, 200)
        ri.assert_awaited_once()
        self.assertEqual(sm.await_args.args, ("886900", "回覆"))

    def test_post_status_callback_ignored(self):
        client = make_client(whatsapp_channel)
        with patch.object(whatsapp_channel, "run_inbound", new=AsyncMock()) as ri, \
             patch.object(whatsapp_channel, "send_message", new=AsyncMock()) as sm:
            resp = client.post("/whatsapp/webhook",
                               json={"entry": [{"changes": [{"value": {"statuses": [{"status": "read"}]}}]}]})
        self.assertEqual(resp.status_code, 200)
        ri.assert_not_awaited()
        sm.assert_not_awaited()

    def test_bad_signature_rejected(self):
        client = make_client(whatsapp_channel)
        with patch.object(whatsapp_channel.settings, "whatsapp_app_secret", "s"), \
             patch.object(whatsapp_channel, "run_inbound", new=AsyncMock()) as ri:
            resp = client.post("/whatsapp/webhook", json=WA_UPDATE,
                               headers={"X-Hub-Signature-256": "sha256=bad"})
        self.assertEqual(resp.status_code, 403)
        ri.assert_not_awaited()


class MessengerTests(unittest.TestCase):
    def test_post_text_runs_pipeline_and_sends(self):
        client = make_client(messenger_channel)
        with patch.object(messenger_channel, "run_inbound",
                          new=AsyncMock(return_value=InboundResult(reply_text="回覆"))) as ri, \
             patch.object(messenger_channel, "send_messenger_message", new=AsyncMock(return_value=True)) as sm:
            resp = client.post("/messenger/webhook", json=MSG_UPDATE)
        self.assertEqual(resp.status_code, 200)
        ri.assert_awaited_once()
        self.assertEqual(sm.await_args.args[:2], (messenger_channel.settings.messenger_page_token, "u1"))

    def test_get_verify(self):
        client = make_client(messenger_channel)
        with patch.object(messenger_channel.settings, "messenger_verify_token", "vt"):
            resp = client.get("/messenger/webhook",
                              params={"hub.mode": "subscribe", "hub.verify_token": "vt", "hub.challenge": "OK"})
        self.assertEqual((resp.status_code, resp.text), (200, "OK"))


class InstagramTests(unittest.TestCase):
    def test_post_text_runs_pipeline_and_sends(self):
        client = make_client(instagram_channel)
        with patch.object(instagram_channel, "run_inbound",
                          new=AsyncMock(return_value=InboundResult(reply_text="回覆"))) as ri, \
             patch.object(instagram_channel, "send_messenger_message", new=AsyncMock(return_value=True)) as sm:
            resp = client.post("/instagram/webhook", json=MSG_UPDATE)
        self.assertEqual(resp.status_code, 200)
        ri.assert_awaited_once()
        self.assertEqual(sm.await_args.args[1], "u1")


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
