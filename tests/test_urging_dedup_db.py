"""刀 A：同一顧客重複轉真人＝一張單＋催促計數＋通知節流。

實據（2026-09-03）：同一位 LINE 顧客一天按出 3 張工單、3 封通知。
這裡驗三件事，全部在真 PostgreSQL 的隔離 schema 上：
  1. 同身份（tenant×channel×external_user_id）再催→不開新單、count+1，
     跨 conversation 也要黏在同一張單上。
  2. 品牌牆（團隊 裁示）：同一 external id 在不同品牌＝不同客戶，各開各的單。
  3. 通知節流：緊接著的再催不寄信；未結超過 4 小時的再催寄升級通知。
節流門檻本身用純函式單元測，不必碰資料庫。
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import db_isolated_schema
from app.store import Store, should_notify_escalation

WHAT = "轉真人去重與催促通知節流，"


class ThrottleTests(unittest.TestCase):
    def test_quick_repeat_is_silent(self):
        notify, label = should_notify_escalation(
            count=2, minutes_since_last=3, hours_since_created=0.1)
        self.assertEqual((notify, label), (False, "quiet"))

    def test_half_hour_gap_notifies(self):
        notify, label = should_notify_escalation(
            count=2, minutes_since_last=31, hours_since_created=1)
        self.assertEqual((notify, label), (True, "remind"))

    def test_third_time_notifies_even_within_the_gap(self):
        notify, label = should_notify_escalation(
            count=3, minutes_since_last=20, hours_since_created=1)
        self.assertEqual((notify, label), (True, "remind"))

    def test_stale_ticket_escalates_after_the_quiet_window(self):
        notify, label = should_notify_escalation(
            count=2, minutes_since_last=20, hours_since_created=5)
        self.assertEqual((notify, label), (True, "urgent"))

    def test_old_ticket_rapid_urging_stays_quiet(self):
        # Codex 審查（Major）：老單連催 5 次不能連寄 5 封升級信——
        # 靜默期是最外層的閘，urgent 也要吃。
        notify, label = should_notify_escalation(
            count=5, minutes_since_last=3, hours_since_created=5)
        self.assertEqual((notify, label), (False, "quiet"))


class EscalationDbTests(db_isolated_schema.IsolatedSchemaTestCase):
    WHAT = WHAT
    PREFIX = "qf_escal"
    POOL_MAX_SIZE = 12   # 併發測試十連發＋set_status 的第二條連線要有餘裕

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.pool.acquire() as conn:
            service = await conn.fetchval("SELECT id FROM services ORDER BY id LIMIT 1")
            self.tenant = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'escal-a','Escal A','{}') RETURNING id", service)
            self.tenant_b = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'escal-b','Escal B','{}') RETURNING id", service)
        self.store = Store(self.pool)
        self.notifications: list[str] = []

        async def _fake_notify(tenant, reason, question, transcript):
            self.notifications.append(reason)

        self._notify_patch = patch("app.store._notify_safely", _fake_notify)
        self._notify_patch.start()
        self.addCleanup(self._notify_patch.stop)

    async def _conversation(self, tenant_id: int, ext: str) -> int:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "INSERT INTO conversations(tenant_id,channel,external_user_id,preferred_lang)"
                " VALUES($1,'line',$2,'zh-TW') RETURNING id", tenant_id, ext)

    async def _handoffs(self):
        async with self.pool.acquire() as conn:
            return await conn.fetch(
                "SELECT id, escalation_count, last_escalated_at, transcript, created_at"
                " FROM handoffs ORDER BY id")

    async def _drain_tasks(self):
        # create_handoff 用 create_task 丟通知；讓事件圈跑一拍收乾淨。
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    async def test_repeat_requests_stick_to_one_ticket(self):
        # conversations 本身有 (tenant,channel,user) 唯一鍵——同一人永遠是
        # 同一條對話，所以「再催」都發生在同一 conversation 上。
        conv = await self._conversation(self.tenant, "U-same")
        await self.store.create_handoff(conv, "user_request", "zh-TW")
        await self.store.create_handoff(conv, "user_request", "zh-TW")
        await self.store.create_handoff(conv, "user_request", "zh-TW")
        await self._drain_tasks()
        rows = await self._handoffs()
        self.assertEqual(len(rows), 1, "同一位顧客不准疊出多張未結單")
        self.assertEqual(rows[0]["escalation_count"], 3)
        self.assertIsNotNone(rows[0]["last_escalated_at"])
        self.assertIn("第 3 次", rows[0]["transcript"])

    async def test_the_brand_wall_keeps_tenants_apart(self):
        # 團隊 2026-09-03 裁示：同一手機/帳號出現在兩個品牌＝兩個客戶。
        conv_a = await self._conversation(self.tenant, "U-shared")
        conv_b = await self._conversation(self.tenant_b, "U-shared")
        await self.store.create_handoff(conv_a, "user_request", "zh-TW")
        await self.store.create_handoff(conv_b, "user_request", "zh-TW")
        await self._drain_tasks()
        rows = await self._handoffs()
        self.assertEqual(len(rows), 2, "品牌牆：不同品牌要各開各的單")
        self.assertEqual([r["escalation_count"] for r in rows], [1, 1])

    async def test_quick_repeat_does_not_renotify(self):
        conv = await self._conversation(self.tenant, "U-quiet")
        await self.store.create_handoff(conv, "user_request", "zh-TW")
        await self.store.create_handoff(conv, "user_request", "zh-TW")
        await self._drain_tasks()
        self.assertEqual(len(self.notifications), 1, "15 分鐘內的再催只記錄不寄信")

    async def test_stale_ticket_gets_an_urgent_notification(self):
        conv = await self._conversation(self.tenant, "U-stale")
        await self.store.create_handoff(conv, "user_request", "zh-TW")
        async with self.pool.acquire() as conn:
            # 老單：建立 5 小時前，上次催促也已超過靜默期。
            await conn.execute(
                "UPDATE handoffs SET created_at = NOW() - interval '5 hours',"
                " last_escalated_at = NOW() - interval '20 minutes'")
        await self.store.create_handoff(conv, "user_request", "zh-TW")
        await self._drain_tasks()
        self.assertEqual(len(self.notifications), 2)
        self.assertIn("升級", self.notifications[-1])

    async def test_ten_simultaneous_requests_make_exactly_one_ticket(self):
        # Codex 審查（Critical）：SELECT→INSERT 的併發窗。advisory xact lock
        # 上了之後，同一位顧客十連發也只能得到一張單。
        conv = await self._conversation(self.tenant, "U-race")
        await asyncio.gather(*[
            self.store.create_handoff(conv, "user_request", "zh-TW")
            for _ in range(10)
        ])
        await self._drain_tasks()
        rows = await self._handoffs()
        self.assertEqual(len(rows), 1, "併發下仍不准疊單")
        self.assertEqual(rows[0]["escalation_count"], 10)

    async def test_web_urging_counts_without_opening_a_ticket(self):
        """LIVE 實測（2026-09-03）抓到的洞：網頁通道在已轉單狀態直接回覆就
        返回，碰不到 create_handoff，所以催促次數對網頁顧客永遠是 1。
        record_urging 是補給那條分支用的：只計數、不建單。"""
        conv = await self._conversation(self.tenant, "U-web-urge")
        await self.store.create_handoff(conv, "user_request", "zh-TW")
        await self._drain_tasks()
        count = await self.store.record_urging(conv, "user_request", "我要找真人")
        self.assertEqual(count, 2)
        rows = await self._handoffs()
        self.assertEqual(len(rows), 1, "催促不准開出第二張單")
        self.assertEqual(rows[0]["escalation_count"], 2)
        self.assertIsNotNone(rows[0]["last_escalated_at"])

    async def test_urging_without_an_open_ticket_is_a_no_op(self):
        conv = await self._conversation(self.tenant, "U-no-ticket")
        self.assertEqual(
            await self.store.record_urging(conv, "user_request", "在嗎"), 0)

    async def test_web_urging_respects_the_quiet_window(self):
        conv = await self._conversation(self.tenant, "U-web-quiet")
        await self.store.create_handoff(conv, "user_request", "zh-TW")
        await self._drain_tasks()
        self.notifications.clear()
        await self.store.record_urging(conv, "user_request", "請轉人工")
        await self._drain_tasks()
        self.assertEqual(self.notifications, [], "15 分鐘內的再催只記錄不寄信")

    async def test_only_a_real_human_request_counts_as_urging(self):
        # 顧客補資料、道謝不該讓計數器跳——判準與 chat_core 同一份關鍵字表。
        from app.channels.web_channel import HUMAN_REQUEST_KEYWORDS, _hit_keyword
        self.assertTrue(_hit_keyword("我要找真人客服", HUMAN_REQUEST_KEYWORDS))
        self.assertFalse(_hit_keyword("我的電話是 0912345678", HUMAN_REQUEST_KEYWORDS))
        web_src = (ROOT / "app" / "channels" / "web_channel.py").read_text(encoding="utf-8")
        # 釘住整段賦值：只查「有沒有出現這個字串」的護欄會被
        # `urged = 0 if True else await store.record_urging(...)` 這種
        # 繞過式突變騙過去（2026-09-03 突變演練現場抓到）。
        self.assertIn("                    urged = await store.record_urging(\n"
                      "                        conv[\"id\"], \"user_request\", req.message, tenant=tenant)",
                      web_src)
        self.assertIn("if _hit_keyword(req.message, HUMAN_REQUEST_KEYWORDS):", web_src)

    async def test_resolved_ticket_does_not_absorb_a_new_request(self):
        conv = await self._conversation(self.tenant, "U-resolved")
        await self.store.create_handoff(conv, "user_request", "zh-TW")
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE handoffs SET resolved_at = NOW()")
        await self.store.create_handoff(conv, "user_request", "zh-TW")
        await self._drain_tasks()
        rows = await self._handoffs()
        self.assertEqual(len(rows), 2, "已結案的單不該吸走新的求助")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
