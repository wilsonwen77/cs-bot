"""Email 通路：信件解析、poll_once orchestration、停用時早退（不連 IMAP）。用假物件、免 DB/IMAP。"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.channels import email_channel  # noqa: E402
from app.chat_core import Reply  # noqa: E402


def _raw(frm: str, subject: str, body: str) -> bytes:
    m = EmailMessage()
    m["From"] = frm
    m["Subject"] = subject
    m["Message-ID"] = "<abc@example.com>"
    m.set_content(body)
    return m.as_bytes()


class FakeStore:
    def __init__(self):
        self.messages = []
        self.handoffs = []

    async def get_or_create_conversation(self, tenant_id, channel, external_user_id, channel_account_id=0):
        return {"id": 7, "preferred_lang": "zh-TW", "channel": channel, "external_user_id": external_user_id}

    async def save_message(self, conversation_id, role, content, **meta):
        self.messages.append((role, content))

    async def get_context_history(self, conversation_id, limit=12):
        return [{"role": "user", "content": "剛存的"}]

    async def create_handoff(self, *a, **k):
        self.handoffs.append(a)


class FakeCore:
    def __init__(self, reply):
        self._reply = reply

    async def handle(self, text, tenant, **kw):
        return self._reply


TENANT = SimpleNamespace(id=1, slug="default")


class ParseTests(unittest.TestCase):
    def test_parse_extracts_from_subject_body(self):
        got = email_channel._parse(_raw("客戶 <c@x.com>", "退貨問題", "請問怎麼退貨"))
        self.assertEqual(got["from"], "c@x.com")
        self.assertEqual(got["subject"], "退貨問題")
        self.assertEqual(got["body"], "請問怎麼退貨")
        self.assertEqual(got["message_id"], "<abc@example.com>")

    def test_parse_no_from_returns_none(self):
        self.assertIsNone(email_channel._parse(b"Subject: x\r\n\r\nbody"))


class FetchImapTests(unittest.TestCase):
    """⚠️ M-A 真破口守護：fetch 必須用 BODY.PEEK[]，否則抓取當下就被伺服器標 \\Seen→失敗即靜音漏信。
    用假 IMAP 連線錄下實際送出的 fetch 命令（不繞過 fetch_unseen 本身）。"""

    def test_fetch_uses_body_peek_and_does_not_mark_seen(self):
        raw = _raw("客戶 <c@x.com>", "主旨", "內文哈囉")
        captured = {}

        class FakeIMAP:
            def __init__(self, host, port):
                pass

            def login(self, u, p):
                pass

            def select(self, m):
                pass

            def uid(self, cmd, *args):
                if cmd == "search":
                    return ("OK", [b"7"])
                if cmd == "fetch":
                    captured["fetch"] = args
                    return ("OK", [(b"7 (UID 7 BODY[] {10}", raw)])
                captured["store"] = (cmd, args)  # 不該在 fetch_unseen 裡出現 store
                return ("OK", [b""])

            def logout(self):
                pass

        with patch.object(email_channel.imaplib, "IMAP4_SSL", FakeIMAP):
            out = email_channel.fetch_unseen("h", 993, "u", "p")

        self.assertIn("BODY.PEEK[", str(captured.get("fetch")), "必須 BODY.PEEK 才不會 fetch 當下標已讀")
        self.assertNotIn("RFC822", str(captured.get("fetch")))
        self.assertNotIn("store", captured, "fetch_unseen 不該標已讀（標記在 mark_seen、處理成功後才做）")
        self.assertEqual(out[0]["uid"], "7")
        self.assertEqual(out[0]["body"], "內文哈囉")


class RaisingCore:
    async def handle(self, text, tenant, **kw):
        raise RuntimeError("DB 抖了")


class PollOnceTests(unittest.IsolatedAsyncioTestCase):
    async def test_runs_pipeline_and_replies_and_marks_uid(self):
        store, core = FakeStore(), FakeCore(Reply(text="這是回覆"))
        with patch.object(email_channel, "_reply", new=AsyncMock()) as rp:
            seen = await email_channel.poll_once(store, core, TENANT, fetched=[
                {"from": "c@x.com", "subject": "退貨問題", "body": "怎麼退", "message_id": "<a>", "uid": "5"}])
        self.assertEqual(seen, ["5"], "處理＋回信成功才回報 UID 去標已讀")
        self.assertEqual([r for r, _ in store.messages], ["user", "assistant"])
        self.assertEqual(rp.await_args.args, ("c@x.com", "退貨問題", "這是回覆", "<a>"))

    async def test_failure_does_not_mark_seen(self):
        """⚠️ M-A 核心：處理失敗（例如 DB 抖）→ 不回報 UID → 不標已讀 → 下輪重試，不靜音遺失。"""
        store, core = FakeStore(), RaisingCore()
        with patch.object(email_channel, "_reply", new=AsyncMock()) as rp:
            seen = await email_channel.poll_once(store, core, TENANT, fetched=[
                {"from": "c@x.com", "subject": "問題", "body": "哈囉", "message_id": "<a>", "uid": "9"}])
        self.assertEqual(seen, [], "失敗的信不標已讀（留 UNSEEN 下輪重處理）")
        rp.assert_not_awaited()

    async def test_empty_body_marked_seen_but_no_reply(self):
        store, core = FakeStore(), FakeCore(Reply(text="x"))
        with patch.object(email_channel, "_reply", new=AsyncMock()) as rp:
            seen = await email_channel.poll_once(store, core, TENANT, fetched=[
                {"from": "c@x.com", "subject": "", "body": "", "message_id": None, "uid": "6"}])
        self.assertEqual(seen, ["6"], "空內容無可回覆、但標已讀避免反覆撈")
        rp.assert_not_awaited()


class LoopGuardTests(unittest.IsolatedAsyncioTestCase):
    def _app(self):
        return SimpleNamespace(state=SimpleNamespace(
            tenants=SimpleNamespace(by_slug=lambda s: TENANT), store=FakeStore(), core=FakeCore(Reply(text="x"))))

    async def test_disabled_returns_without_connecting(self):
        """⚠️ 負向對照：未啟用時直接早退、不連 IMAP。用 wait_for：守衛若被拿掉會進無窮迴圈→timeout 失敗（乾淨失敗、不卡住）。"""
        with patch.object(email_channel.settings, "email_enabled", False), \
             patch.object(email_channel, "fetch_unseen", side_effect=AssertionError("不該連 IMAP")):
            await asyncio.wait_for(email_channel.email_poll_loop(self._app(), interval_seconds=0), timeout=1.0)

    async def test_enabled_but_missing_host_returns_without_connecting(self):
        """⚠️ m4：啟用但缺 IMAP host 也要早退、不連。"""
        with patch.object(email_channel.settings, "email_enabled", True), \
             patch.object(email_channel.settings, "email_imap_host", ""), \
             patch.object(email_channel, "fetch_unseen", side_effect=AssertionError("不該連 IMAP")):
            await asyncio.wait_for(email_channel.email_poll_loop(self._app(), interval_seconds=0), timeout=1.0)


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
