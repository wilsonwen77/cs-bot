"""同意條款版本的寫入路徑，拿真的 PostgreSQL 與真的 HTTP 請求跑一次（2026-09-07）。

## 這一檔在守哪一個洞

稽核判定：「欄位有、顯示有、提示有，就是沒有地方寫進去。」
`app/members.record_consent` 從 2026-09-04 寫好之後零呼叫端，而會員頁的
「下一步建議」卻一直在叫客服「記下同意的是哪一版」。客服照著提示去找、
找不到，於是那句提示變成一句訓練使用者不要相信畫面的話。

## 為什麼是真庫真請求，不是比對原始碼字串

這個專案剛清掉一整批 `assertIn("某段字", 原始碼)` 的假護欄：註解與 docstring
會把「不准做 X」的測試騙成永遠綠或永遠紅。這一檔要證明的四件事，每一件都
只有真的送請求、真的回頭查那一列才答得出來：

  1. **寫得進去。** 端點存在不等於端點能用——路由被吃掉、SQL 參數型別不合、
     欄位名打錯，這三種在假 pool 上全都不會有意見。
  2. **沒權限的寫不進去，而且資料庫沒有變。** 只斷言 403 不夠：「擋了」與
     「擋了但還是寫進去了」在狀態碼上一模一樣，而後者是最壞的形狀。
  3. **提示會跟著消失。** 記錄之前那句話要在、記錄之後要不在。少了後半段，
     客服會一直重記同一件事。
  4. **「誰記的」留得下來。** members 只有版本與時間兩欄，記錄者是誰只有
     admin_audit_logs 答得出來。這裡直接去查那一列。

## 為什麼堅持「客服代記」這件事要被測到

這一列日後會被拿去回答顧客那句「你憑什麼發行銷訊息給我」。它的證據力是
「客服確認過」，不是「顧客本人按過」。畫面若沒有把這個差別講清楚，第一個
拿它當顧客本人同意的人不會知道自己弄錯了。所以文案本身就是功能的一部分。

端點走 httpx 的 ASGI transport 而不是 TestClient：TestClient 會另外起一個
事件迴圈，而 asyncpg 的連線池綁在測試自己的迴圈上，兩者混用會炸
（沿用 tests/test_admin_member_tags_live.py 的做法）。
"""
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
from app import admin, admin_members as page, members  # noqa: E402
from app.admin_auth import Actor  # noqa: E402

TAIPEI = timezone(timedelta(hours=8))

# 記錄之前那句「下一步建議」。整句寫在這裡而不是抓片語，是因為這一條測的就是
# 「它會不會消失」——抓得太寬鬆的話，換一句別的話它也還是綠的。
MISSING_CONSENT_HINT = "沒有記錄同意條款的版本"


class FakeTenant:
    def __init__(self, id_, name, slug):
        self.id, self.name, self.slug = id_, name, slug


class FakeTenants:
    def __init__(self, tenants):
        self._tenants = list(tenants)

    def all(self):
        return self._tenants


class ConsentRecordingTests(IsolatedSchemaTestCase):
    WHAT = "同意條款版本的寫入路徑（品牌牆兩面、誰記的、提示會消失）"
    PREFIX = "consent"
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "027-forms.sql", "039-tag-retire.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"consent-{stamp}", f"同意條款測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"consent-{stamp}", "我家品牌", sid)
            self.other_tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"consent2-{stamp}", "隔壁品牌", sid)

        self.member_id = await members.ensure_member(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id="U" + uuid.uuid4().hex)
        # 隔壁品牌的顧客。品牌牆要驗，就得有一個真的碰不到的對象。
        self.other_member_id = await members.ensure_member(
            self.pool, tenant_id=self.other_tenant_id, channel="line",
            external_user_id="U" + uuid.uuid4().hex)

        # 只被授權一個品牌的客服。刻意不用全域 admin：admin 對每個品牌都放行，
        # 用它做測試會讓整道牆一次都沒有被走到。
        #
        # 帳號要真的建在 admin_users 裡，不能只捏一個 Actor：admin_audit_logs.user_id
        # 是指向 admin_users 的外鍵，捏出來的 id 會讓稽核寫入撞外鍵。
        # 第一版就是這樣紅的，而且紅得很有意思——端點照設計「稽核寫不進去就不記」，
        # 於是七條寫入測試同時失敗。那證明了那條規則是真的在跑（見 test_p），
        # 但要驗成功路徑，這裡就得有一個真的帳號。
        async with self.pool.acquire() as conn:
            self.user_id = await conn.fetchval(
                "INSERT INTO admin_users(username,display_name,role,password_hash)"
                " VALUES($1,$2,$3,$4) RETURNING id",
                f"amy-{stamp}", "小美", "agent", "x")
        self.actor = Actor(self.user_id, f"amy-{stamp}", "小美", "agent",
                           frozenset({self.tenant_id}))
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
            base_url="http://consent.test", follow_redirects=False,
            cookies={"csbot_admin": "x"})

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._patches:
            patch.stop()
        await super().asyncTearDown()

    # ------------------------------------------------------------ 小工具
    async def _consent_row(self, member_id: int) -> dict:
        """直接去看那一列。端點回什麼不算數，資料庫裡有什麼才算。"""
        async with self.pool.acquire() as conn:
            return dict(await conn.fetchrow(
                "SELECT consent_version, consent_at FROM members WHERE id = $1",
                member_id))

    async def _audit_rows(self) -> list[dict]:
        async with self.pool.acquire() as conn:
            return [dict(r) for r in await conn.fetch(
                "SELECT username, action, path FROM admin_audit_logs"
                " ORDER BY id")]

    async def _record(self, member_id: int, version: str, agreed_at: str = ""):
        return await self.client.post(
            f"/admin/members/{member_id}/consent",
            data={"version": version, "agreed_at": agreed_at})

    # --------------------------------------------------- 這一頁做得到這件事
    async def test_a_the_member_page_offers_somewhere_to_record_it(self):
        """先證明入口存在。做得到但找不到，跟做不到是同一件事。"""
        response = await self.client.get(f"/admin/members/{self.member_id}")
        self.assertEqual(response.status_code, 200)
        self.assertIn(f"/admin/members/{self.member_id}/consent", response.text,
                      "會員頁上沒有任何一張表單通向同意條款的寫入端點")
        self.assertIn('name="version"', response.text)

    async def test_b_the_page_says_this_is_the_agent_writing_it_down(self):
        """文案本身就是功能：它擋的是「有人拿這一列當顧客本人同意的證據」。"""
        response = await self.client.get(f"/admin/members/{self.member_id}")
        self.assertIn("客服代記", response.text,
                      "畫面沒有說這是代記的——日後有人會拿它當顧客本人同意過")
        self.assertIn("不是顧客本人", response.text)

    # ------------------------------------------------------------ 寫得進去
    async def test_c_recording_actually_lands_in_the_database(self):
        """allow 面：有權限的人按下去，那一列真的變了。"""
        response = await self._record(self.member_id, "2026-09 會員條款 v3")
        self.assertEqual(response.status_code, 303, response.text)
        row = await self._consent_row(self.member_id)
        self.assertEqual(row["consent_version"], "2026-09 會員條款 v3")
        self.assertIsNotNone(row["consent_at"], "記了版本卻沒有時間，合規證據缺一半")

    async def test_d_who_wrote_it_down_is_recoverable(self):
        """「誰記的」不在 members 上，所以它必須在稽核紀錄裡找得到。

        找不到的話，這一列就是一句沒有出處的合規宣稱——那比沒有更糟，
        因為它看起來像證據。
        """
        await self._record(self.member_id, "v9")
        rows = [r for r in await self._audit_rows()
                if r["action"].startswith(page.RECORD_CONSENT)]
        self.assertEqual(len(rows), 1, f"稽核紀錄裡找不到這一次記錄：{rows}")
        self.assertEqual(rows[0]["username"], self.actor.username,
                         "稽核紀錄說不出是誰記的")
        self.assertEqual(rows[0]["action"], "RECORD_CONSENT:v9",
                         "稽核紀錄說不出記的是哪一版")
        self.assertIn(str(self.member_id), rows[0]["path"], "稽核紀錄說不出記的是誰")

    # ------------------------------------------ 提示要跟著消失（稽核第 4 點）
    async def test_e_the_nagging_hint_disappears_once_it_is_recorded(self):
        """記錄前有提示、記錄後沒有。

        這一條是整個缺陷的收口：提示若留著，客服會一直重記同一件事，
        而每一次重記都會蓋掉上一次的版本。
        """
        before = await self.client.get(f"/admin/members/{self.member_id}")
        self.assertIn(MISSING_CONSENT_HINT, before.text,
                      "還沒記就沒有提示了，那這條測試證不了任何事")

        self.assertEqual((await self._record(self.member_id, "v1")).status_code, 303)

        after = await self.client.get(f"/admin/members/{self.member_id}")
        self.assertNotIn(MISSING_CONSENT_HINT, after.text,
                         "記錄之後還在叫客服去記——他會一直重記，一直蓋掉舊版本")
        self.assertIn("v1", after.text, "記完之後畫面上看不到記了什麼")

    # -------------------------------------------------------------- 品牌牆
    async def test_f_writing_to_another_brands_member_is_refused_and_changes_nothing(self):
        """deny 面，也是突變驗證要打的那一條。

        只斷言 403 不夠：「擋了」與「擋了但還是寫進去了」在狀態碼上一模一樣，
        而後者才是真正的事故。所以這裡回頭查隔壁品牌那一列。
        """
        response = await self._record(self.other_member_id, "我塞的")
        self.assertEqual(response.status_code, 403)
        row = await self._consent_row(self.other_member_id)
        self.assertIsNone(row["consent_version"],
                          "被擋下來的請求還是改到了隔壁品牌的顧客")
        self.assertEqual(
            [r for r in await self._audit_rows()
             if r["action"].startswith(page.RECORD_CONSENT)], [],
            "被擋下來的請求還是留下了一筆「有人記過」的稽核紀錄")

    async def test_g_another_brands_member_page_is_refused_too(self):
        """GET 也要擋。讀取頁比寫入頁先漏是這個專案的前科。"""
        response = await self.client.get(f"/admin/members/{self.other_member_id}")
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("同意條款版本", response.text)

    async def test_h_a_member_that_does_not_exist_looks_exactly_like_a_refusal(self):
        """不存在與不是你的要回同一種結果，否則這支端點就是一台會員探測器。"""
        response = await self._record(self.other_member_id + 100000, "v1")
        self.assertEqual(response.status_code, 403)

    # ------------------------------------------------------------ 輸入驗證
    async def test_i_an_empty_version_is_refused_and_writes_nothing(self):
        """沒有版本的同意紀錄回答不了「他當初同意的是什麼」。"""
        response = await self._record(self.member_id, "   ")
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers["location"], "擋了卻沒說為什麼")
        row = await self._consent_row(self.member_id)
        self.assertIsNone(row["consent_version"], "空白版本還是寫進去了")
        self.assertEqual(
            [r for r in await self._audit_rows()
             if r["action"].startswith(page.RECORD_CONSENT)], [],
            "驗證還沒過就先寫了稽核，真正的紀錄會被按錯的嘗試淹掉")

    async def test_j_a_future_consent_time_is_refused_and_writes_nothing(self):
        """未來的同意時間不是紀錄，是提醒自己之後要去問。"""
        future = (datetime.now(TAIPEI) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
        response = await self._record(self.member_id, "v1", agreed_at=future)
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers["location"])
        row = await self._consent_row(self.member_id)
        self.assertIsNone(row["consent_version"], "未來時間的紀錄還是寫進去了")

    async def test_k_a_version_that_is_too_long_is_refused(self):
        """太長的版本會被稽核那一欄截斷，於是紀錄說不出記的是哪一版。"""
        response = await self._record(self.member_id, "v" * (page.CONSENT_VERSION_MAX + 1))
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers["location"])
        self.assertIsNone((await self._consent_row(self.member_id))["consent_version"])

    async def test_l_the_time_on_the_form_is_read_as_taipei_time(self):
        """客服填的是台北時間。當成 UTC 存的話會整整早八小時——

        而那個錯在畫面上長得像「他昨天就同意了」，不像壞掉。
        """
        response = await self._record(self.member_id, "v1", agreed_at="2026-09-01T09:00")
        self.assertEqual(response.status_code, 303)
        stored = (await self._consent_row(self.member_id))["consent_at"]
        self.assertEqual(stored.astimezone(timezone.utc),
                         datetime(2026, 9, 1, 1, 0, tzinfo=timezone.utc),
                         "同意時間被當成 UTC 存了，差了八小時")

    async def test_m_leaving_the_time_blank_means_now(self):
        """留空是常態：客服當場問、顧客當場答。"""
        before = datetime.now(timezone.utc)
        await self._record(self.member_id, "v1")
        stored = (await self._consent_row(self.member_id))["consent_at"]
        self.assertGreaterEqual(stored, before - timedelta(seconds=5))
        self.assertLessEqual(stored, datetime.now(timezone.utc) + timedelta(seconds=5))

    # ---------------------------------------------------------- 蓋掉舊版本
    async def test_n_recording_again_replaces_the_version_and_asks_first(self):
        """members 只留得下一個版本，所以第二次是覆蓋，不是新增。

        覆蓋是破壞性的（舊版本之後只剩稽核紀錄查得到），所以畫面要先問一次。
        """
        await self._record(self.member_id, "v1")
        page_html = (await self.client.get(f"/admin/members/{self.member_id}")).text
        self.assertIn("confirm(", page_html, "蓋掉已經記過的版本竟然不問一聲")

        await self._record(self.member_id, "v2")
        self.assertEqual((await self._consent_row(self.member_id))["consent_version"], "v2")
        # 兩次都留得下痕跡：members 上只剩 v2，但「曾經記過 v1」查得回來。
        actions = [r["action"] for r in await self._audit_rows()
                   if r["action"].startswith(page.RECORD_CONSENT)]
        self.assertEqual(actions, ["RECORD_CONSENT:v1", "RECORD_CONSENT:v2"])

    async def test_p_nothing_is_recorded_when_the_audit_write_fails(self):
        """稽核寫不進去時，同意版本也不准寫進去。

        這是「先寫稽核、再寫資料」那個順序唯一的意義所在。反過來的話，會留下
        一列說不出來源的合規證據——它看起來像證據，但沒有人答得出是誰記的。

        用真的失敗（讓 audit 拋例外）而不是讀原始碼確認順序：順序寫對了但
        例外被吞掉、後面照樣寫下去，在原始碼上看起來完全正常。
        """
        async def exploding_audit(*args, **kwargs):
            raise RuntimeError("稽核表爆炸了")

        with mock.patch.object(page, "audit", exploding_audit):
            response = await self._record(self.member_id, "v1")

        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers["location"], "稽核失敗了卻沒說")
        row = await self._consent_row(self.member_id)
        self.assertIsNone(row["consent_version"],
                          "稽核沒寫成，同意版本卻寫進去了——這一列從此說不出是誰記的")

    async def test_q_the_data_wall_blocks_a_wrong_first_wall_result(self):
        """第一道品牌查詢若錯配，資料層仍須拒絕隔壁品牌的 UPDATE。

        這裡故意讓頁面以為隔壁品牌會員屬於我家；只有真正傳 tenant_id 到
        members.record_consent 的路由才會擋住，回成功則是另一個假成功漏洞。
        """
        async def wrong_tenant(*args, **kwargs):
            return self.tenant_id

        with mock.patch.object(page, "_member_tenant", wrong_tenant):
            response = await self._record(self.other_member_id, "v-wrong-wall")

        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers["location"],
                      "資料層 UPDATE 0 卻向客服宣稱同意已記下")
        row = await self._consent_row(self.other_member_id)
        self.assertIsNone(row["consent_version"],
                          "第一道品牌查詢錯配時竟改到了隔壁品牌會員")

    async def test_o_the_recorded_version_is_escaped_on_the_page(self):
        """版本代號是使用者輸入，它會原樣印回這一頁上。"""
        await self._record(self.member_id, "<b>粗體</b>")
        html_text = (await self.client.get(f"/admin/members/{self.member_id}")).text
        self.assertNotIn("<b>粗體</b>", html_text, "版本代號沒有跳脫就印回頁面了")
        self.assertIn("&lt;b&gt;粗體&lt;/b&gt;", html_text)


class EmergencyTokenTests(unittest.TestCase):
    """緊急權杖是救援鑰匙，不是合規工具。

    同意條款版本決定「可不可以對這個人行銷」，所以它必須由具名帳號記，
    出事才追得到人——而「誰記的」正是這一格唯一的證據力來源。

    這裡不改 app/admin.py（熱檔）：`EMERGENCY_ADMIN_DENIED` 裡已經有
    `"/admin/members/"`，而 app/main.py 的比對是 `path.startswith(...)`，
    所以新端點已經在禁區內。這條測試釘住的就是那件事還成立——
    哪天有人把前綴改窄（例如只擋 `/admin/members/tags`），這裡會紅。
    """

    def test_recording_consent_is_denied_to_the_emergency_token(self):
        self.assertTrue(
            "/admin/members/8/consent".startswith(admin.EMERGENCY_ADMIN_DENIED),
            "緊急權杖記得下同意條款版本——那把鑰匙就能決定誰可以被行銷了")

    def test_the_readonly_member_list_is_not_caught_by_the_same_prefix(self):
        """反面：救援時看不到現況就修不了東西，唯讀清單不該被誤傷。"""
        self.assertFalse("/admin/members".startswith(admin.EMERGENCY_ADMIN_DENIED))


class ConsentTimeParsingTests(unittest.TestCase):
    """時間那一格的純函式部分。不必開資料庫就跑得完，所以邊界條件放這裡。"""

    NOW = datetime(2026, 9, 7, 12, 0, tzinfo=timezone.utc)

    def test_blank_means_now_and_is_not_an_error(self):
        self.assertEqual(page._parse_consent_time("", now=self.NOW), (None, None))
        self.assertEqual(page._parse_consent_time(None, now=self.NOW), (None, None))

    def test_a_naive_time_is_taken_as_taipei(self):
        parsed, error = page._parse_consent_time("2026-09-01T09:00", now=self.NOW)
        self.assertIsNone(error)
        self.assertEqual(parsed.utcoffset(), timedelta(hours=8))

    def test_gibberish_is_refused_with_a_readable_reason(self):
        parsed, error = page._parse_consent_time("上禮拜", now=self.NOW)
        self.assertIsNone(parsed)
        self.assertIn("格式", error)

    def test_the_future_is_refused(self):
        parsed, error = page._parse_consent_time("2026-09-08T09:00", now=self.NOW)
        self.assertIsNone(parsed)
        self.assertIn("未來", error)

    def test_the_boundary_is_now_not_a_fuzzy_window(self):
        """剛好等於現在要放行：客服當場按下去的那一刻就是這個值。"""
        parsed, error = page._parse_consent_time("2026-09-07T20:00", now=self.NOW)
        self.assertIsNone(error, "台北 20:00 就是 UTC 12:00，這一刻不是未來")
        self.assertIsNotNone(parsed)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
