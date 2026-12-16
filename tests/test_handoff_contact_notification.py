# -*- coding: utf-8 -*-
"""聯絡完成通知：顧客留下電話那一刻要響鈴，同一張工單只響一次。

全行為式：假 SMTP 收集信件、假 pool 模擬蓋章語意；不打真信、不碰真庫。
"""
from __future__ import annotations

import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import handoff_notifications, notify

TENANT = SimpleNamespace(id=21, slug="uttec", name="UT 尋易",
                         settings={"notify_email": "agent@example.com"})
TENANT_NO_OVERRIDE = SimpleNamespace(id=22, slug="fit-notes", name="Fit-Notes", settings={})


class _SentBox:
    def __init__(self):
        self.messages = []

    def send(self, msg):
        self.messages.append(msg)


def _patched_smtp(box, fail=False):
    def _send(msg):
        if fail:
            raise RuntimeError("SMTP down")
        box.send(msg)
    return patch.object(notify, "_send_sync", _send)


def _smtp_configured():
    return patch.multiple(notify.settings, smtp_host="smtp.example.com",
                          smtp_user="bot@example.com", smtp_from="bot@example.com",
                          handoff_notify_to="fallback@example.com")


class ContactCompletedMailTests(unittest.IsolatedAsyncioTestCase):
    async def test_mail_goes_to_brand_override_with_actionable_subject(self):
        box = _SentBox()
        with _smtp_configured(), _patched_smtp(box):
            ok = await notify.notify_handoff_contact_completed(
                TENANT, "電話：0912-000-111\n問題：想了解家庭方案", "客戶：請轉人工")
        self.assertTrue(ok)
        self.assertEqual(len(box.messages), 1)
        msg = box.messages[0]
        self.assertEqual(msg["To"], "agent@example.com")
        self.assertIn("可回電", msg["Subject"])
        body = msg.get_content()
        self.assertIn("0912-000-111", body)
        self.assertIn("家庭方案", body)
        self.assertIn("UT 尋易", body)

    async def test_falls_back_to_global_recipient(self):
        box = _SentBox()
        with _smtp_configured(), _patched_smtp(box):
            await notify.notify_handoff_contact_completed(
                TENANT_NO_OVERRIDE, "Email：a@b.c", "t")
        self.assertEqual(box.messages[0]["To"], "fallback@example.com")


class _MarkPool:
    """模擬蓋章語意：第一次回工單列、之後回 None（章已在）。"""

    def __init__(self):
        self.marked = False

    def acquire(self):
        outer = self

        class _Conn:
            async def fetchrow(self, sql, conv_id):
                if outer.marked:
                    return None
                outer.marked = True
                return {"id": 7, "transcript": "客戶：請轉人工\n【系統】contact_notify:completed:v1"}

        class _Ctx:
            async def __aenter__(self):
                return _Conn()

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


class OncePerTicketTests(unittest.IsolatedAsyncioTestCase):
    async def test_second_completion_sends_no_second_mail(self):
        box = _SentBox()
        app = SimpleNamespace(state=SimpleNamespace(pool=_MarkPool()))
        with _smtp_configured(), _patched_smtp(box):
            await handoff_notifications.notify_contact_completed_safely(
                app, TENANT, 5, "電話：0900")
            await handoff_notifications.notify_contact_completed_safely(
                app, TENANT, 5, "電話：0900")
        self.assertEqual(len(box.messages), 1, "同一張工單只准響一次鈴")

    async def test_smtp_failure_never_escapes_to_the_caller(self):
        app = SimpleNamespace(state=SimpleNamespace(pool=_MarkPool()))
        with _smtp_configured(), _patched_smtp(_SentBox(), fail=True):
            await handoff_notifications.notify_contact_completed_safely(
                app, TENANT, 5, "電話：0900")
        # 走到這裡沒例外就是通過：顧客那邊的回覆絕不因通知失敗而炸。

    async def test_no_open_ticket_sends_nothing(self):
        box = _SentBox()
        pool = _MarkPool(); pool.marked = True  # 模擬「沒有可蓋章的工單」
        app = SimpleNamespace(state=SimpleNamespace(pool=pool))
        with _smtp_configured(), _patched_smtp(box):
            await handoff_notifications.notify_contact_completed_safely(
                app, TENANT, 5, "電話：0900")
        self.assertEqual(box.messages, [], "409 情境（無待處理工單）不寄信")


class WiringTests(unittest.TestCase):
    """四個掛點都要接上——漏一個，那個通道的顧客留了電話就沒鈴。"""

    def test_web_channel_fires_after_contact_saved(self):
        src = (ROOT / "app/channels/web_channel.py").read_text(encoding="utf-8")
        self.assertEqual(src.count("notify_contact_completed_safely("), 2,
                         "web 兩掛點；數字對不上代表有人拆線")

    def test_line_channel_fires_after_contact_saved(self):
        src = (ROOT / "app/channels/line_channel.py").read_text(encoding="utf-8")
        self.assertEqual(src.count("notify_contact_completed_safely("), 3,
                         "LINE 三掛點")


class RealDatabaseDedupTests(unittest.IsolatedAsyncioTestCase):
    """防重章的真正承重點是那句 SQL 的 NOT LIKE——假 pool 測不到它。

    突變實測：拿掉 SQL 裡的 NOT LIKE，上面用假 pool 的測試照樣全綠
    （替身自己實作了防重），只有這條打真資料庫的會紅。
    """

    async def test_second_mark_returns_none_on_a_real_database(self):
        import db_guard
        import db_isolated_schema
        url = db_guard.require_database(self, "聯絡完成通知的同單防重")
        import asyncpg
        conn = await asyncpg.connect(url)
        schema = None
        try:
            schema = await db_isolated_schema.create(conn, "qf_bell")
            await conn.execute(
                "INSERT INTO services (id, slug, name) VALUES (1,'s','S') ON CONFLICT DO NOTHING")
            tid = await conn.fetchval(
                "INSERT INTO tenants (slug, name, service_id) VALUES ('t1','T',1) RETURNING id")
            cid = await conn.fetchval(
                "INSERT INTO conversations (tenant_id, channel, external_user_id, status) "
                "VALUES ($1,'web','u1','handoff') RETURNING id", tid)
            await conn.execute(
                "INSERT INTO handoffs (conversation_id, reason, transcript, lang) "
                "VALUES ($1,'user_request','客戶：請轉人工','zh-TW')", cid)

            pool = await asyncpg.create_pool(
                url, min_size=1, max_size=2,
                server_settings=db_isolated_schema.pool_settings(schema))
            try:
                first = await handoff_notifications.mark_contact_notify_once(pool, cid)
                second = await handoff_notifications.mark_contact_notify_once(pool, cid)
            finally:
                await pool.close()
            self.assertIsNotNone(first, "第一次要蓋到章")
            self.assertIn(handoff_notifications.CONTACT_NOTIFY_MARKER, first.transcript)
            self.assertIsNone(second, "第二次蓋章必須失敗——這正是 SQL NOT LIKE 在承重")
        finally:
            if schema:
                await db_isolated_schema.drop(conn, schema)
            await conn.close()

if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
