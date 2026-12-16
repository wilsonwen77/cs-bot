"""後台會員卡「內部人員」標記（members.kind='staff'），拿真的 PostgreSQL 與真的 HTTP 請求跑（2026-09-19）。

## 這一檔在守什麼

零流量健檢（scripts/daily_health_check.py，adb3a74）已經會排除 kind='staff' 的 LINE 帳號，
但後台一直沒有地方可以把人標成 staff——團隊 自己測試的訊息只能靠口頭說明排除。
這一刀在會員卡上加切換鈕，而切換鈕碰的是「誰算顧客」，所以每一條規則都要在伺服器端成立：

  1. **允許**：admin／supervisor 可以標、可以取消；同一個 LINE 帳號的**所有**會員列一起動，
     每一列各自記住原本的 kind（含 NULL），取消時各自還原。
  2. **拒絕**：agent、別的品牌、網頁會員、緊急權杖——各自被擋，而且**資料庫沒有變、稽核沒有多一筆**。
     只斷言 403 不夠：「擋了」與「擋了但還是寫進去了」狀態碼一模一樣。
  3. **依賴**：留資流程（save_contact）偵測到機構／市話時不能把 staff 蓋回 org_partner；
     健檢 SQL 在標記後真的排除、取消後真的恢復（原樣跑 QUERIES["traffic"]）。
  4. **同一交易**：稽核寫不進去 → 資料不改；資料改不進去 → 稽核也不留。
     兩個方向都用資料庫真的失敗來驗（外鍵、觸發器），不是讀原始碼確認順序。

## 為什麼不用假 pool

PRIOR-HISTORY 第 14 條：在線提示用假 store，真 SQL 的品牌隔離一次都沒驗到。
這一刀的 FOR UPDATE、`?` 運算子、jsonb 合併、JSON null 與 SQL NULL 的區分，
在假 pool 上全部不會有意見。

端點走 httpx 的 ASGI transport（沿用 tests/test_admin_member_consent_live.py 的做法）：
TestClient 會另起事件迴圈，而 asyncpg 的連線池綁在測試自己的迴圈上。
"""
import json
import pathlib
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest import mock

import httpx
from fastapi import FastAPI

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import admin, admin_members as page, customer_profiles, members  # noqa: E402
from app.admin_auth import Actor  # noqa: E402
from scripts import daily_health_check as hc  # noqa: E402

# 同一個 LINE 帳號在兩個帳號座標下各有一列（sql/026 的唯一鍵含 channel_account_id；
# 正式庫的重複列就是這個形狀）。刻意一列 NULL、一列 org_partner：
# 前值要是被複製成同一個，取消時 org_partner 那列會被還原成 NULL。
ACCOUNT_A, ACCOUNT_B = 0, 7


class FakeTenant:
    def __init__(self, id_, name, slug):
        self.id, self.name, self.slug = id_, name, slug


class FakeTenants:
    def __init__(self, tenants):
        self._tenants = list(tenants)

    def all(self):
        return self._tenants


class StaffFlagTests(IsolatedSchemaTestCase):
    WHAT = "會員卡內部人員標記（權限、品牌牆、網頁拒絕、逐列前值、同交易稽核、留資保留、健檢連動）"
    PREFIX = "staffflag"
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "027-forms.sql", "039-tag-retire.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        self.stamp = stamp
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"staff-{stamp}", f"內部人員測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"staff-{stamp}", "我家品牌", sid)
            self.other_tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"staff2-{stamp}", "隔壁品牌", sid)

            self.line_user = "Ustaff" + uuid.uuid4().hex
            self.row_a = await self._insert_member(conn, self.tenant_id, "line", ACCOUNT_A,
                                                   self.line_user, None)
            self.row_b = await self._insert_member(conn, self.tenant_id, "line", ACCOUNT_B,
                                                   self.line_user, "org_partner")
            # 網頁會員：同品牌、看得到、但不准切換（健檢不看網頁會員的 kind，標了就是死資料）。
            self.web_member = await self._insert_member(
                conn, self.tenant_id, "web", 0, f"web-{uuid.uuid4()}", None)
            # 隔壁品牌的 LINE 會員。
            self.other_member = await self._insert_member(
                conn, self.other_tenant_id, "line", 0, "Uother" + uuid.uuid4().hex, None)

            # 帳號要真的建在 admin_users：admin_audit_logs.user_id 是外鍵。
            self.users = {}
            for role in ("admin", "supervisor", "agent"):
                self.users[role] = await conn.fetchval(
                    "INSERT INTO admin_users(username,display_name,role,password_hash)"
                    " VALUES($1,$2,$3,'x') RETURNING id", f"{role}-{stamp}", role, role)

        self.actor = self._actor("supervisor")
        self._patches = [
            mock.patch.object(page, "_authed", lambda token: True),
            mock.patch.object(page, "actor_from_token", lambda token: self.actor)]
        for patch in self._patches:
            patch.start()

        app = FastAPI()
        app.include_router(page.router)
        app.state.pool = self.pool
        app.state.tenants = FakeTenants([
            FakeTenant(self.tenant_id, "我家品牌", "mine"),
            FakeTenant(self.other_tenant_id, "隔壁品牌", "theirs")])
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://staff.test", follow_redirects=False,
            cookies={"csbot_admin": "x"})

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._patches:
            patch.stop()
        await super().asyncTearDown()

    # ------------------------------------------------------------ 小工具
    @staticmethod
    async def _insert_member(conn, tenant_id, channel, account_id, external_id, kind):
        return await conn.fetchval(
            "INSERT INTO members(tenant_id, channel, channel_account_id, external_user_id, kind)"
            " VALUES($1,$2,$3,$4,$5) RETURNING id", tenant_id, channel, account_id, external_id, kind)

    def _actor(self, role, *, tenants=None, user_id=None):
        """supervisor／agent 只授權我家品牌；admin 不帶品牌（admin 本來就看全部）。"""
        if tenants is None:
            tenants = frozenset() if role == "admin" else frozenset({self.tenant_id})
        uid = self.users[role] if user_id is None else user_id
        return Actor(uid, f"{role}-{self.stamp}", role, role, tenants)

    async def _toggle(self, member_id, on):
        return await self.client.post(f"/admin/members/{member_id}/staff", data={"on": on})

    async def _rows(self, *member_ids):
        """直接去看那幾列。端點回什麼不算數，資料庫裡有什麼才算。"""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, kind, custom_fields::text AS cf FROM members WHERE id = ANY($1::bigint[])"
                " ORDER BY id", list(member_ids))
        return {r["id"]: (r["kind"], json.loads(r["cf"])) for r in rows}

    async def _staff_audits(self):
        async with self.pool.acquire() as conn:
            return [dict(r) for r in await conn.fetch(
                "SELECT username, role, action, path FROM admin_audit_logs"
                " WHERE action LIKE 'MEMBER_STAFF%' ORDER BY id")]

    async def _assert_untouched(self, *member_ids, before):
        after = await self._rows(*member_ids)
        self.assertEqual(after, before, "被擋下來的請求還是改到了資料")
        self.assertEqual(await self._staff_audits(), [],
                         "被擋下來的請求還是留下了一筆「有人改過」的稽核紀錄")

    # ------------------------------------------------------------ 1. 允許
    async def test_a_supervisor_marks_every_row_of_the_line_account_and_keeps_each_previous_kind(self):
        response = await self._toggle(self.row_a, "1")
        self.assertEqual(response.status_code, 303, response.text)
        rows = await self._rows(self.row_a, self.row_b)
        self.assertEqual(rows[self.row_a][0], "staff")
        self.assertEqual(rows[self.row_b][0], "staff", "只標到被點的那一列；另一列在健檢與畫面上會對不上")
        # 前值鍵存在、值是 JSON null——和「沒存前值」是兩件事。
        self.assertIn(members.KIND_BEFORE_STAFF, rows[self.row_a][1])
        self.assertIsNone(rows[self.row_a][1][members.KIND_BEFORE_STAFF])
        self.assertEqual(rows[self.row_b][1][members.KIND_BEFORE_STAFF], "org_partner",
                         "被點那一列的前值被複製到了其他列")
        audits = await self._staff_audits()
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["action"],
                         "MEMBER_STAFF:on:before=null,org_partner:after=staff,staff:rows=2")
        self.assertEqual(audits[0]["path"], f"/admin/members/{self.row_a}/staff")
        self.assertEqual(audits[0]["role"], "supervisor")

    async def test_b_unmarking_restores_each_row_including_null_and_drops_the_key(self):
        await self._toggle(self.row_a, "1")
        response = await self._toggle(self.row_b, "0")   # 從另一張卡取消：同一組列
        self.assertEqual(response.status_code, 303, response.text)
        rows = await self._rows(self.row_a, self.row_b)
        self.assertEqual(rows[self.row_a], (None, {}), "前值是 NULL 的那一列沒有還原成 NULL")
        self.assertEqual(rows[self.row_b], ("org_partner", {}), "前值是 org_partner 的那一列沒有還原")
        actions = [a["action"] for a in await self._staff_audits()]
        self.assertEqual(actions[-1],
                         "MEMBER_STAFF:off:before=staff,staff:after=null,org_partner:rows=2")

    async def test_c_admin_without_brand_assignment_can_toggle(self):
        self.actor = self._actor("admin")
        response = await self._toggle(self.row_a, "1")
        self.assertEqual(response.status_code, 303, response.text)
        rows = await self._rows(self.row_a, self.row_b)
        self.assertEqual({k for k, _ in rows.values()}, {"staff"})

    async def test_d_marking_twice_keeps_the_original_previous_value_and_writes_no_second_audit(self):
        await self._toggle(self.row_a, "1")
        response = await self._toggle(self.row_a, "1")
        self.assertEqual(response.status_code, 303)
        rows = await self._rows(self.row_a, self.row_b)
        self.assertIsNone(rows[self.row_a][1][members.KIND_BEFORE_STAFF],
                          "重複按把前值蓋成了 staff，之後取消就還原不回來")
        self.assertEqual(rows[self.row_b][1][members.KIND_BEFORE_STAFF], "org_partner")
        self.assertEqual(len(await self._staff_audits()), 1, "沒有改到任何一列卻留了一筆稽核")

    async def test_e_unmarking_a_row_without_a_stored_previous_value_restores_null_and_says_unknown(self):
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE members SET kind='staff' WHERE id = ANY($1::bigint[])",
                               [self.row_a, self.row_b])
        response = await self._toggle(self.row_a, "0")
        self.assertEqual(response.status_code, 303, response.text)
        rows = await self._rows(self.row_a, self.row_b)
        self.assertEqual({k for k, _ in rows.values()}, {None})
        self.assertEqual(await self._staff_audits(), [{
            "username": f"supervisor-{self.stamp}", "role": "supervisor",
            "action": "MEMBER_STAFF:off:before=staff,staff:after=unknown,unknown:rows=2",
            "path": f"/admin/members/{self.row_a}/staff"}])

    # ------------------------------------------------------------ 2. 拒絕
    async def test_f_agent_is_refused_and_nothing_changes(self):
        self.actor = self._actor("agent")
        before = await self._rows(self.row_a, self.row_b)
        response = await self._toggle(self.row_a, "1")
        self.assertEqual(response.status_code, 403)
        await self._assert_untouched(self.row_a, self.row_b, before=before)

    async def test_g_another_brands_member_is_refused_and_nothing_changes(self):
        before = await self._rows(self.other_member)
        response = await self._toggle(self.other_member, "1")
        self.assertEqual(response.status_code, 403)
        await self._assert_untouched(self.other_member, before=before)

    async def test_h_a_web_member_is_refused_on_the_server_not_just_hidden(self):
        before = await self._rows(self.web_member)
        response = await self._toggle(self.web_member, "1")
        self.assertEqual(response.status_code, 403,
                         "網頁會員被標成 staff：畫面上沒有取消鈕、健檢也不看它，成了死資料")
        await self._assert_untouched(self.web_member, before=before)

    async def test_i_the_emergency_token_is_refused_by_the_handler_too(self):
        """中介層靠前綴擋緊急權杖（見 EmergencyPrefixTests）；handler 自己再擋一次，
        這樣就算哪天前綴被改窄，也不會出現 user_id 為 NULL、追不到人的內部人員標記。"""
        self.actor = Actor(None, admin.EMERGENCY_ADMIN, "緊急管理員", "admin", frozenset())
        before = await self._rows(self.row_a, self.row_b)
        response = await self._toggle(self.row_a, "1")
        self.assertEqual(response.status_code, 403)
        await self._assert_untouched(self.row_a, self.row_b, before=before)

    async def test_j_a_member_that_does_not_exist_looks_exactly_like_a_refusal(self):
        response = await self._toggle(987654321, "1")
        self.assertEqual(response.status_code, 403)

    async def test_k_an_unknown_on_value_changes_nothing(self):
        before = await self._rows(self.row_a, self.row_b)
        response = await self._toggle(self.row_a, "yes")
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers["location"])
        await self._assert_untouched(self.row_a, self.row_b, before=before)

    # ------------------------------------------------------------ 4. 同一交易
    async def test_l_when_the_audit_write_fails_the_data_is_not_changed(self):
        """稽核外鍵指向不存在的帳號 → INSERT 真的失敗 → 整個交易 rollback。"""
        self.actor = self._actor("supervisor", user_id=2_000_000_000)
        before = await self._rows(self.row_a, self.row_b)
        response = await self._toggle(self.row_a, "1")
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers["location"])
        await self._assert_untouched(self.row_a, self.row_b, before=before)

    async def test_m_when_the_data_write_fails_no_audit_row_is_left(self):
        """反方向：資料那一句真的失敗（觸發器拋例外），稽核那一筆也不能留下來。"""
        async with self.pool.acquire() as conn:
            await conn.execute("""
                CREATE FUNCTION refuse_member_update() RETURNS trigger LANGUAGE plpgsql AS
                $$ BEGIN RAISE EXCEPTION 'refused by test'; END $$""")
            await conn.execute("CREATE TRIGGER refuse_member_update BEFORE UPDATE ON members"
                               " FOR EACH ROW EXECUTE FUNCTION refuse_member_update()")
        before = await self._rows(self.row_a, self.row_b)
        response = await self._toggle(self.row_a, "1")
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers["location"])
        await self._assert_untouched(self.row_a, self.row_b, before=before)

    async def test_n_a_long_audit_line_is_shortened_before_it_can_be_cut_off(self):
        """admin_auth.audit 的欄位上限是 80 字；截斷會切掉句尾的 rows=。"""
        async with self.pool.acquire() as conn:
            for account in range(20, 26):
                await self._insert_member(conn, self.tenant_id, "line", account, self.line_user, None)
        response = await self._toggle(self.row_a, "1")
        self.assertEqual(response.status_code, 303, response.text)
        audits = await self._staff_audits()
        self.assertEqual([a["action"] for a in audits], ["MEMBER_STAFF:on:rows=8:detail=log"])

    # ------------------------------------------------------------ 3. 依賴
    async def test_o_save_contact_keeps_staff_and_records_the_org_partner_it_saw(self):
        await self._toggle(self.row_a, "1")
        saved = await customer_profiles.save_contact(
            self.pool, self.tenant_id, "line", self.line_user, "我是某某診所，市話 02-2345-6789")
        self.assertTrue(saved)
        rows = await self._rows(self.row_a)
        self.assertEqual(rows[self.row_a][0], "staff", "留資把內部人員蓋回了 org_partner")
        self.assertEqual(rows[self.row_a][1][members.KIND_BEFORE_STAFF], "org_partner",
                         "留資看到的機構身分沒有記進前值，取消後會還原成 NULL")
        await self._toggle(self.row_a, "0")
        self.assertEqual((await self._rows(self.row_a))[self.row_a], ("org_partner", {}))

    async def test_p_save_contact_without_an_org_hint_does_not_erase_the_previous_value(self):
        await self._toggle(self.row_a, "1")
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE members SET custom_fields = jsonb_build_object($2::text, 'org_partner')"
                " WHERE id = $1", self.row_a, members.KIND_BEFORE_STAFF)
        await customer_profiles.save_contact(
            self.pool, self.tenant_id, "line", self.line_user, "手機 0912345678")
        rows = await self._rows(self.row_a)
        self.assertEqual(rows[self.row_a], ("staff", {members.KIND_BEFORE_STAFF: "org_partner"}))

    async def test_q_save_contact_still_marks_an_ordinary_member_as_org_partner(self):
        """反面：保留 staff 的 CASE 不能順手把一般會員的 org_partner 判斷弄壞。"""
        await customer_profiles.save_contact(
            self.pool, self.tenant_id, "line", self.line_user, "我是某某診所，市話 02-2345-6789")
        rows = await self._rows(self.row_a)
        self.assertEqual(rows[self.row_a], ("org_partner", {}))

    async def test_r_the_health_check_query_excludes_a_marked_line_account_and_counts_it_again_after(self):
        now = datetime.now(timezone.utc)
        async with self.pool.acquire() as conn:
            conv = await conn.fetchval(
                "INSERT INTO conversations(tenant_id, channel, external_user_id, created_at, updated_at)"
                " VALUES($1,'line',$2,$3,$3) RETURNING id", self.tenant_id, self.line_user,
                now - timedelta(hours=1))
            await conn.execute("INSERT INTO messages(conversation_id, role, content, created_at)"
                               " VALUES($1,'user','內部測試',$2)", conv, now - timedelta(minutes=30))

        async def customer_messages():
            async with self.pool.acquire() as conn:
                row = await conn.fetchrow(hc.QUERIES["traffic"], now - timedelta(hours=12),
                                          now - timedelta(days=hc.BASELINE_DAYS))
            return row["customer_messages_today"]

        self.assertEqual(await customer_messages(), 1)
        await self._toggle(self.row_a, "1")
        self.assertEqual(await customer_messages(), 0, "標成內部人員之後健檢仍把他算成顧客")
        await self._toggle(self.row_a, "0")
        self.assertEqual(await customer_messages(), 1, "取消之後健檢沒有把他算回顧客")

    # ------------------------------------------------------------ 畫面
    async def test_s_the_card_shows_the_toggle_to_a_supervisor_on_a_line_member(self):
        response = await self.client.get(f"/admin/members/{self.row_a}")
        self.assertEqual(response.status_code, 200)
        self.assertIn(f"action='/admin/members/{self.row_a}/staff'", response.text)
        self.assertIn("所有會員列", response.text)

    async def test_t_the_card_hides_the_toggle_from_an_agent_and_on_a_web_member(self):
        self.actor = self._actor("agent")
        response = await self.client.get(f"/admin/members/{self.row_a}")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("/staff'", response.text)
        self.actor = self._actor("supervisor")
        response = await self.client.get(f"/admin/members/{self.web_member}")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("/staff'", response.text)


class EmergencyPrefixTests(unittest.TestCase):
    """中介層那一道（app/main.py 以 startswith 比對 EMERGENCY_ADMIN_DENIED）。"""

    def test_the_staff_toggle_is_inside_the_emergency_denied_prefix(self):
        self.assertTrue("/admin/members/8/staff".startswith(admin.EMERGENCY_ADMIN_DENIED))


class BadgeTests(unittest.TestCase):
    """工單／對話清單上的身分標示：staff 顯示「內部人員」，org_partner 照舊。"""

    ROW = {"external_user_id": "Uabcdef0123456789", "channel": "line"}

    def test_staff_shows_the_internal_badge(self):
        cell = admin._customer_cell(self.ROW, {"kind": "staff"})
        self.assertIn("內部人員", cell)
        self.assertNotIn("機構夥伴", cell)

    def test_org_partner_badge_is_unchanged(self):
        cell = admin._customer_cell(self.ROW, {"kind": "org_partner"})
        self.assertIn("機構夥伴・待確認身分", cell)
        self.assertNotIn("內部人員", cell)


class AuditActionTests(unittest.TestCase):
    """稽核文法定死一種（設計 §3）：unknown 只會出現在 OFF 的 after=。"""

    def test_on_and_off_grammar(self):
        self.assertEqual(members.staff_audit_action(True, [None, "org_partner"], ["staff", "staff"]),
                         "MEMBER_STAFF:on:before=null,org_partner:after=staff,staff:rows=2")
        self.assertEqual(members.staff_audit_action(False, ["staff"], ["unknown"]),
                         "MEMBER_STAFF:off:before=staff:after=unknown:rows=1")

    def test_too_long_falls_back_to_the_short_form(self):
        action = members.staff_audit_action(True, [None] * 8, ["staff"] * 8)
        self.assertEqual(action, "MEMBER_STAFF:on:rows=8:detail=log")
        self.assertLessEqual(len(action), members.AUDIT_ACTION_MAX)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
