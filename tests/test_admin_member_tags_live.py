"""標籤管理那三個端點，拿真的 PostgreSQL 與真的 HTTP 請求各跑一次。

為什麼這一檔非有不可，而不是靠 `tests/test_admin_members.py` 的原始碼斷言：

  1. **端點存在不等於端點能用。** 原始碼斷言看得到「有寫權限檢查」，
     看不到「這條路走得通」。今天已經踩過一次路由順序被吃掉的坑——
     字面路徑 `/admin/members/tags` 若註冊在 `/admin/members/{member_id}`
     後面，FastAPI 會拿 "tags" 去轉 int，使用者收到一頁 422，
     而路由清單、log、`app.openapi()` 全部看起來正常。
     那種壞法只有真的送一個請求進去才看得見。

  2. **假 pool 對 SQL 合不合法沒有意見。** 本專案有前科：sql/026 刪掉一條
     唯一約束之後，後台憑證表單的 ON CONFLICT 當場失效、一次都存不進去，
     而 1782 條測試全綠。`member_tags._SET_TAG_ACTIVE` 那句
     `AND (NOT is_system OR $3)` 正是同一族的東西——它是布林參數同時
     出現在賦值與條件裡，型別推導有沒有問題只有資料庫答得出來。

  3. **品牌牆的 deny 面要真的被走過一次。** 「看得到 ≠ 可以拿來用」：
     清單頁只撈得到你管得到的品牌，但只要路由收了一個 tag_id 要去動它，
     就得自己再問一次歸屬。這裡有一個真的越不過去的人（只被授權一個品牌），
     拿著隔壁品牌的 tag_id 來按改名與退役，兩次都必須被擋，
     而且**資料庫裡那一列一個字都不能變**——只看 403 不夠，
     「擋了但還是寫進去了」在狀態碼上看起來一模一樣。

端點走 httpx 的 ASGI transport 而不是 TestClient：TestClient 會另外起一個
事件迴圈，而 asyncpg 的連線池綁在測試自己的迴圈上，兩者混用會炸
（沿用 tests/test_admin_catalog.py 的做法）。
"""
import pathlib
import sys
import unittest
import uuid
from unittest import mock

import httpx
from fastapi import FastAPI

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import admin_members as page, member_tags, members  # noqa: E402
from app.admin_auth import Actor  # noqa: E402


class FakeTenant:
    def __init__(self, id_, name, slug):
        self.id, self.name, self.slug = id_, name, slug


class FakeTenants:
    def __init__(self, tenants):
        self._tenants = list(tenants)

    def all(self):
        return self._tenants


class MemberTagAdminTests(IsolatedSchemaTestCase):
    WHAT = "標籤管理後台（品牌牆 deny 面、改名不動 slug、退役／恢復、系統標籤）"
    PREFIX = "tagadmin"
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "027-forms.sql", "039-tag-retire.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"tag-{stamp}", f"標籤後台測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"tag-{stamp}", "我家品牌", sid)
            self.other_tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"tag2-{stamp}", "隔壁品牌", sid)

        # 我家的一般標籤、我家的系統標籤、隔壁家的標籤。
        self.tag_id = await member_tags.create_tag(
            self.pool, tenant_id=self.tenant_id, slug="vip", name="貴賓")
        self.system_tag_id = await member_tags.create_tag(
            self.pool, tenant_id=self.tenant_id, slug="blocked-us",
            name="封鎖過我們", category=member_tags.SYSTEM, is_system=True)
        self.other_tag_id = await member_tags.create_tag(
            self.pool, tenant_id=self.other_tenant_id, slug="vip",
            name="隔壁家的貴賓")

        # 這個帳號只被授權管理自己的品牌——品牌牆要驗，就得有一個真的越不過去的人。
        # 刻意不用全域 admin：admin 對每個品牌都放行，用它做測試會讓牆整段沒被走到。
        self.actor = Actor(7, "amy", "小美", "agent", frozenset({self.tenant_id}))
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
            base_url="http://tags.test", follow_redirects=False,
            cookies={"csbot_admin": "x"})

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._patches:
            patch.stop()
        await super().asyncTearDown()

    # ------------------------------------------------------------ 小工具
    async def _row(self, tag_id: int) -> dict:
        async with self.pool.acquire() as conn:
            return dict(await conn.fetchrow(
                "SELECT slug, name, is_active FROM member_tags WHERE id = $1", tag_id))

    async def _rename(self, tag_id: int, name: str):
        return await self.client.post(
            f"/admin/members/tags/{tag_id}/rename", data={"name": name})

    async def _set_active(self, tag_id: int, active: str):
        return await self.client.post(
            f"/admin/members/tags/{tag_id}/active", data={"active": active})

    # ----------------------------------------------------------- 路由順序
    async def test_a_the_literal_path_is_not_eaten_by_the_member_id_route(self):
        """`/admin/members/tags` 要真的打得開，不是回一頁 422。

        這條測的是註冊順序：參數路由若先註冊，"tags" 會被拿去轉 int，
        而路由清單看起來完全正常——只有真的送一個請求才看得見。
        """
        response = await self.client.get("/admin/members/tags")
        self.assertEqual(response.status_code, 200,
                         f"標籤管理頁打不開：{response.status_code}，"
                         "422 代表被 /admin/members/{member_id} 吃掉了")
        self.assertIn("標籤管理", response.text)

    # ------------------------------------------------------------- 品牌牆
    async def test_b_the_page_never_shows_another_brands_tags(self):
        """觀看點：清單只撈得到我管得到的品牌。"""
        response = await self.client.get("/admin/members/tags")
        self.assertIn("貴賓", response.text)
        self.assertNotIn("隔壁家的貴賓", response.text, "隔壁品牌的標籤外洩到這一頁了")

    async def test_c_renaming_another_brands_tag_is_refused(self):
        """⚠️ 這是品牌牆的 deny 面，也是突變驗證要打的那一條。

        拿掉 `_guard_tag` 裡的歸屬比對，A 品牌的人就改得動 B 品牌的標籤名稱，
        而那個名稱會出現在隔壁家後台的分眾畫面上。這個測試必須變紅。

        只斷言 403 不夠：「擋了」與「擋了但還是寫進去了」在狀態碼上一模一樣，
        所以資料庫裡那一列也要一個字都沒變。
        """
        response = await self._rename(self.other_tag_id, "我改的")
        self.assertEqual(response.status_code, 403)
        row = await self._row(self.other_tag_id)
        self.assertEqual(row["name"], "隔壁家的貴賓", "被擋下來的請求還是改到了隔壁品牌")

    async def test_d_retiring_another_brands_tag_is_refused(self):
        """退役比改名更兇：它會讓隔壁家的人從此挑不到那個標籤。"""
        response = await self._set_active(self.other_tag_id, "0")
        self.assertEqual(response.status_code, 403)
        row = await self._row(self.other_tag_id)
        self.assertTrue(row["is_active"], "被擋下來的請求還是把隔壁品牌的標籤停掉了")

    async def test_e_a_tag_id_that_does_not_exist_looks_exactly_like_a_refusal(self):
        """不存在與不是你的要回同一種結果。

        分得出來的話，這個端點就變成「用連號 id 數出別家品牌有幾個標籤」的工具。
        """
        response = await self._rename(self.other_tag_id + 100000, "隨便")
        self.assertEqual(response.status_code, 403)

    # --------------------------------------------------------------- 改名
    async def test_f_renaming_changes_the_name_and_never_the_slug(self):
        """改名只動顯示名稱。slug 一旦變了，引用它的分眾與群發會安靜失效。"""
        response = await self._rename(self.tag_id, "白金貴賓")
        self.assertEqual(response.status_code, 303)
        row = await self._row(self.tag_id)
        self.assertEqual(row["name"], "白金貴賓")
        self.assertEqual(row["slug"], "vip", "改名動到了 slug——既有分眾會從此挑不到人")

    async def test_g_an_empty_name_is_refused_with_a_reason(self):
        """清單上認不出來的標籤等於不存在，所以空白名字要被擋、而且要說為什麼。"""
        response = await self._rename(self.tag_id, "   ")
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers["location"])
        row = await self._row(self.tag_id)
        self.assertEqual(row["name"], "貴賓", "空白名字還是寫進去了")

    # ---------------------------------------------------------- 退役／恢復
    async def test_h_retiring_and_restoring_is_a_round_trip(self):
        """退役是可逆的——這正是它不是刪除的意思。"""
        self.assertEqual((await self._set_active(self.tag_id, "0")).status_code, 303)
        self.assertFalse((await self._row(self.tag_id))["is_active"])

        self.assertEqual((await self._set_active(self.tag_id, "1")).status_code, 303)
        self.assertTrue((await self._row(self.tag_id))["is_active"])

    async def test_i_retiring_never_removes_anybody_from_the_tag(self):
        """退役不動 `member_tag_links`——那些連結是既有分眾的依據。

        刪掉的後果是一批人從此收不到該收的活動，而且沒有任何跡象。
        """
        member_id = await members.ensure_member(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")
        await member_tags.attach(self.pool, member_id=member_id, tag_slug="vip",
                                 source="test")

        await self._set_active(self.tag_id, "0")

        async with self.pool.acquire() as conn:
            still_linked = await conn.fetchval(
                "SELECT count(*)::int FROM member_tag_links WHERE tag_id = $1",
                self.tag_id)
        self.assertEqual(still_linked, 1, "退役把人從標籤上撕下來了——那是刪除，不是退役")

    async def test_j_a_system_tag_cannot_be_retired_but_can_always_be_restored(self):
        """系統標籤停不掉，但永遠救得回來。

        擋住它的是 `member_tags._SET_TAG_ACTIVE` 的 `AND (NOT is_system OR $3)`，
        不是畫面上那顆 disabled 的按鈕——POST 是誰都能自己發的，這裡就直接發。
        """
        response = await self._set_active(self.system_tag_id, "0")
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers["location"], "系統標籤退役失敗卻沒說")
        self.assertTrue((await self._row(self.system_tag_id))["is_active"],
                        "系統標籤被停掉了——貼它的程式流程會從此安靜地少貼一個標籤")

        # 反面：若哪天有人用別的方式把它停掉了，這一頁要救得回來，
        # 而不是連救都救不了。
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE member_tags SET is_active = FALSE WHERE id = $1",
                self.system_tag_id)
        response = await self._set_active(self.system_tag_id, "1")
        self.assertEqual(response.status_code, 303)
        self.assertTrue((await self._row(self.system_tag_id))["is_active"],
                        "系統標籤恢復不了——那就是連救都救不了")

    async def test_k_the_page_shows_which_tags_are_retired(self):
        await self._set_active(self.tag_id, "0")
        response = await self.client.get("/admin/members/tags")
        self.assertIn("已退役", response.text)
        self.assertIn("恢復", response.text, "退役之後沒有給恢復的路")

    # ------------------------------------------- 退役之後，會員頁長什麼樣
    async def test_l_a_retired_tag_leaves_the_pick_list_but_stays_on_the_member(self):
        """產品判斷的兩半，一次驗完。

        濾掉的是「可以挑的清單」（下拉選單），不是「他身上有什麼」——
        `member_tag_links` 沒有被動過，舊的分眾條件照樣撈得到他。
        會員頁若連顯示都不顯示，客服會照著一份缺一塊的檔案做判斷，
        然後答不出顧客那句「我為什麼會收到這封信」。
        """
        member_id = await members.ensure_member(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")
        await member_tags.attach(self.pool, member_id=member_id, tag_slug="vip",
                                 source="test")
        await self._set_active(self.tag_id, "0")

        response = await self.client.get(f"/admin/members/{member_id}")
        self.assertEqual(response.status_code, 200)
        self.assertIn("貴賓", response.text, "退役的標籤從會員頁上整個消失了")
        self.assertIn("已退役", response.text, "看不出這個標籤已經退役")
        self.assertNotIn("<option value='vip'>", response.text,
                         "退役的標籤還留在「貼上標籤」的選單裡")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
