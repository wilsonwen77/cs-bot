# -*- coding: utf-8 -*-
"""工作台工單的時間與顧客欄位（真 PostgreSQL）。

團隊 2026-09-11：「轉人工單需要有時間，欄位要正確，請參考顧客圖片」。
實查三件事：清單的時間直接用 UTC 格式化（比台北慢 8 小時）；展開的卡片只有「等了幾小時」；
members 自 026 起同一個人可能兩列（E2），直接 JOIN 讓同一張工單出現兩次、姓名頭像接到空白那列。

守的是：
    時間欄是台北時間；卡片有建單／接手／結案的絕對時間
    同一個人兩列時工單只出現一次，姓名與頭像來自有資料的那列
"""
from __future__ import annotations

import pathlib
import re
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import db_isolated_schema  # noqa: E402
from app import admin  # noqa: E402

CREATED = datetime(2026, 9, 10, 9, 57, tzinfo=timezone.utc)      # 台北 17:57
ASSIGNED = CREATED + timedelta(minutes=20)                          # 台北 18:17
RESOLVED = CREATED + timedelta(hours=1)                             # 台北 18:57


class WorkbenchTicketFieldsTests(db_isolated_schema.IsolatedSchemaTestCase):
    WHAT = "工作台工單的台北時間與顧客欄位"
    PREFIX = "qf_wb_fields"
    EXTRA_MIGRATIONS = ("005-agent-presence.sql", "041-handoff-actor-ids.sql", "008-media-management.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval("INSERT INTO services (slug, name) VALUES ($1, 's') RETURNING id", f"wb-{stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants (service_id, slug, name) VALUES ($1, $2, '品牌') RETURNING id", sid, f"wb{stamp}")
            self.account = await conn.fetchval(
                "INSERT INTO tenant_channels(tenant_id, kind, credentials, is_active) VALUES($1,'line','{}'::jsonb,TRUE) RETURNING id",
                self.tenant_id)
            self.uid = f"U{stamp}"
            conv = await conn.fetchval(
                "INSERT INTO conversations (tenant_id, channel, external_user_id) VALUES ($1, 'line', $2) RETURNING id",
                self.tenant_id, self.uid)
            self.handoff = await conn.fetchval(
                "INSERT INTO handoffs (conversation_id, reason, transcript, lang, created_at, assigned_at, resolved_at,"
                " assigned_session_id, assigned_agent_name) VALUES ($1, 'user_request', '顧客：想問定位鞋墊', 'zh-TW', $2, $3, $4, $5, '小美')"
                " RETURNING id", conv, CREATED, ASSIGNED, RESOLVED, "11111111-1111-1111-1111-111111111111")
            # E2 的形狀：0 那列有姓名頭像，真實帳號那列空白
            await conn.execute(
                "INSERT INTO members(tenant_id, channel, channel_account_id, external_user_id, display_name, picture_url)"
                " VALUES($1,'line',0,$2,'王小明','https://img.example/wang.jpg')", self.tenant_id, self.uid)
            await conn.execute(
                "INSERT INTO members(tenant_id, channel, channel_account_id, external_user_id) VALUES($1,'line',$3,$2)",
                self.tenant_id, self.uid, self.account)

    async def _render(self) -> str:
        async def _no_events(ids):
            return {}

        async def _nobody_online(tenant_ids):
            return []

        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            pool=self.pool, store=SimpleNamespace(handoff_events=_no_events, online_agents=_nobody_online),
            tenants=SimpleNamespace(all=lambda: [SimpleNamespace(id=self.tenant_id)]))), cookies={})
        with patch.object(admin, "_authed", return_value=True), \
             patch.object(admin, "actor_from_token", return_value=SimpleNamespace(role="admin", tenant_ids={self.tenant_id})), \
             patch.object(admin, "_allowed", return_value=True):
            response = await admin.handoffs(request, csbot_admin="x")
        return response.body.decode("utf-8")

    async def test_population(self):
        body = await self._render()
        self.assertIn(f"id='handoff-{self.handoff}'", body, "工單沒渲染出來——量錯對象了")

    async def test_history_lists_all_of_this_customers_tickets(self):
        """#6（2026-10-08）右欄「處理歷程」：列出此顧客**跨對話**的所有工單、工單數正確。

        資料模型：conversations 對 (tenant, channel, external_user_id) 有唯一約束，
        一位顧客每通路只有一通對話；「此顧客的多張工單」＝同一 conversation 上的多個
        handoff（顧客多次轉真人）。這條專門擋「假連線驗不到歷程分組」的洞——
        用真 PostgreSQL seed 同一對話的第二個 handoff，若分組查詢壞掉（只回本單）這裡會紅。"""
        async with self.pool.acquire() as conn:
            conv = await conn.fetchval("SELECT conversation_id FROM handoffs WHERE id=$1", self.handoff)
            self.handoff2 = await conn.fetchval(
                "INSERT INTO handoffs (conversation_id, reason, transcript, lang, created_at)"
                " VALUES ($1, 'user_request', '顧客：想問上次的訂單', 'zh-TW', $2) RETURNING id",
                conv, CREATED + timedelta(days=1))
        body = await self._render()
        self.assertIn("共 2 張", body, "處理歷程標頭要算到此顧客 2 張工單")
        self.assertIn(f"#{self.handoff2}・", body, "歷程缺同顧客的另一張工單（沒撈到＝只看本單的假象）")
        self.assertIn(f"/admin/conversations/{conv}", body, "歷程每列要能跳轉到該單對話")

    async def test_a_split_member_does_not_duplicate_the_ticket_and_the_named_row_wins(self):
        body = await self._render()
        self.assertEqual(1, body.count(f"id='handoff-{self.handoff}'"), "同一張工單出現了兩次")
        self.assertIn("王小明", body)
        self.assertIn("https://img.example/wang.jpg", body, "頭像要來自有資料的那列")
        self.assertNotIn("未留姓名", body)

    async def test_an_empty_string_name_does_not_beat_a_real_name(self):
        """Codex r5 F4：啟用帳號那列的姓名是空字串（不是 NULL）時，仍要選有真名的那列。"""
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE members SET display_name='  ' WHERE tenant_id=$1 AND channel_account_id=$2",
                               self.tenant_id, self.account)
        body = await self._render()
        self.assertIn("王小明", body)
        self.assertIn("https://img.example/wang.jpg", body)

    async def test_list_time_is_taipei_not_utc(self):
        body = await self._render()
        time_col = re.search(r"class='mail-col mail-time'>([0-9\- :]+)<", body)
        self.assertIsNotNone(time_col, "找不到時間欄")
        # 含年份的完整日期（2026-09-12 團隊：「清單好像忘了日期」），格式跟對話紀錄頁一樣
        self.assertEqual("2026-09-10 17:57", time_col.group(1), "時間欄要是台北時間、含完整日期，不是 UTC 也不是只有月日")

    async def test_a_resolved_row_keeps_its_five_grid_cells(self):
        """2026-09-12 團隊「清單好像忘了日期」的真正根因：結案列沒有未讀點，那個 span 被整個省略，
        grid 少一格 → 時間被擠進 10px 的點欄、後面每一欄都左移一格。結案列也要有佔位，時間永遠是第二格。
        2026-10-06 再改版：清單由八欄精簡成五欄（未讀點／時間／名稱·需求／負責人／動作），
        防左移的意圖不變——首格仍是佔位、次格仍是時間、末格是動作鈕。"""
        body = await self._render()   # 這張工單已結案（RESOLVED）
        row = re.search(r"<summary class='mail-row'>(.*?)</summary>", body, re.S)
        self.assertIsNotNone(row, "找不到清單列")
        # 五個 grid 直接子格：未讀點(結案＝spacer)／mail-col mail-time／mail-col mail-name／
        # mail-col mail-owner／mail-act。name 欄內的 mail-source／mail-kind 是巢狀子 span、非 mail-col，不計。
        cells = re.findall(r"<span class='(mail-dot[^']*|mail-cell-spacer|mail-col [^']+|mail-act)'", row.group(1))
        self.assertEqual(5, len(cells), f"結案列的格子數不對：{cells}")
        self.assertEqual("mail-cell-spacer", cells[0], f"第一格要是未讀點的位置（結案時是空佔位）：{cells}")
        self.assertEqual("mail-col mail-time", cells[1], f"時間要在第二格：{cells}")
        self.assertEqual("mail-act", cells[-1], f"末格要是動作鈕：{cells}")

    async def test_card_shows_created_assigned_and_resolved_times(self):
        body = await self._render()
        times = re.search(r"class='muted ticket-times'>(.*?)</p>", body)
        self.assertIsNotNone(times, "卡片沒有絕對時間那一行")
        text = times.group(1)
        for label, want in (("建單", "17:57"), ("接手", "18:17"), ("結案", "18:57")):
            self.assertRegex(text, rf"{label} [^　]*{want}", f"{label} 時間不對或沒有：{text}")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
