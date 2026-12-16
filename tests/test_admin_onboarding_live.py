"""品牌上線清單：真 PostgreSQL、真 HTTP，走 allow、deny，與「壞了不等於空的」（2026-09-06，A）。

四個安靜失敗，各一條測試：

  1. **隔壁品牌的內容狀態外洩。** 這一頁一次列所有品牌，正是最容易漏的形狀。
     只被授權一個品牌的人打開它，隔壁品牌的名字與 slug 一個字都不能出現。
  2. **「還沒填」與「查詢失敗」長得一樣。** 一張表壞了（這裡真的把它 DROP 掉）
     不能顯示成 0／還沒填——那會讓人照著去填、填不進去、以為是自己不會用。
     其他格子也不能跟著一起壞。
  3. **填了卻顯示還沒填。** 建一個標籤、寫一句招呼語，那兩格要翻成「已填」。
  4. **「去填」指到只能看、不能建的頁面。** 每個連結對應的 router 底下要真的有
     建立用的 POST 路由——「請洽工程師」那種話的實質內容就是「這裡建不了」。

走 httpx 的 ASGI transport 而不是 TestClient：TestClient 另起事件迴圈，
asyncpg 的連線池綁在測試自己的迴圈上，混用會炸（沿用 tests/test_admin_gaps_brand_wall_live.py）。
"""
import pathlib
import sys
import unittest
import uuid
from unittest import mock

import httpx
from fastapi import APIRouter, FastAPI

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import admin_onboarding as page, member_tags  # noqa: E402
from app.admin_auth import Actor  # noqa: E402


class FakeTenant:
    def __init__(self, id_, name, slug):
        self.id, self.name, self.slug = id_, name, slug


class FakeTenants:
    def __init__(self, tenants):
        self._tenants = list(tenants)

    def all(self):
        return self._tenants


class OnboardingTests(IsolatedSchemaTestCase):
    WHAT = "品牌上線清單（品牌牆、壞了不等於空的、填了要翻綠、去填指得到能建的頁）"
    PREFIX = "onboard"
    # 依相依順序：035 抽獎引用 forms（027）；031 旅程引用 members（核心）。
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "025-short-links.sql", "027-forms.sql",
                        "030-broadcast-campaigns.sql", "031-journeys.sql",
                        "034-rich-menus.sql", "035-lottery.sql", "038-pickup-points.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        # slug 用兩個不同字首，不用同字首加尾碼：「theirs」是「mine」的子字串的話，
        # assertNotIn 會被自家的 slug 誤觸（沿用 gaps 品牌牆測試的做法）。
        self.my_slug = f"mineonly{stamp}"
        self.their_slug = f"nextdoor{stamp}"
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"onb-{stamp}", f"上線清單測試服務 {stamp}")
            self.my_tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                self.my_slug, "我家品牌", sid)
            self.their_tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                self.their_slug, "隔壁品牌", sid)
        self.actor = Actor(7, "amy", "小美", "agent", frozenset({self.my_tenant_id}))
        self._patches = [
            mock.patch.object(page, "_authed", lambda token: True),
            mock.patch.object(page, "actor_from_token", lambda token: self.actor)]
        for patch in self._patches:
            patch.start()
        app = FastAPI()
        app.include_router(page.router)
        app.state.pool = self.pool
        app.state.tenants = FakeTenants([
            FakeTenant(self.my_tenant_id, "我家品牌", self.my_slug),
            FakeTenant(self.their_tenant_id, "隔壁品牌", self.their_slug)])
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://onboarding.test", follow_redirects=False,
            cookies={"csbot_admin": "x"})

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._patches:
            patch.stop()
        await super().asyncTearDown()

    async def _page(self) -> str:
        response = await self.client.get("/admin/onboarding")
        self.assertEqual(response.status_code, 200, response.text[:300])
        return response.text

    # ------------------------------------------------------------- 品牌牆
    async def test_a_an_agent_sees_only_their_own_brand(self):
        """⚠️ deny 面：拿掉 _allowed() 過濾，隔壁品牌那一列就出現，這裡必須紅。"""
        text = await self._page()
        self.assertIn(self.my_slug, text)
        self.assertIn("我家品牌", text)
        self.assertNotIn(self.their_slug, text, "隔壁品牌的 slug 外洩到清單上")
        self.assertNotIn("隔壁品牌", text, "隔壁品牌的名字外洩到清單上")
        self.assertIn("1 個品牌", text)

    async def test_b_a_global_admin_sees_every_brand(self):
        self.actor = Actor(1, "root", "管理員", "admin", frozenset())
        text = await self._page()
        self.assertIn(self.my_slug, text)
        self.assertIn(self.their_slug, text)
        self.assertIn("2 個品牌", text)

    # ------------------------------------------------- 壞了不等於還沒填
    async def test_c_a_broken_table_says_broken_not_empty(self):
        """真的把一張表拆掉。那一格要說「查詢失敗」，其他格子照常。

        ⚠️ 突變要打的那條：把 _table_counts 的 except 改成回 ({}, None)，
        壞掉的表就會顯示成「還沒填」——那正是 2026-09-06 智慧學習審核台的形狀。
        """
        async with self.pool.acquire() as conn:
            await conn.execute("DROP TABLE lotteries CASCADE")
        text = await self._page()
        self.assertIn(page.QUERY_FAILED, text, "表壞了卻沒有說壞了")
        self.assertIn("UndefinedTableError", text, "失敗原因沒有印出來")
        # 其他格子不受影響：標籤那一格仍是正常的「還沒填」（頁面上至少還有一個去填連結）。
        self.assertIn("去填", text)
        self.assertIn("/admin/form-setup", text)
        # 壞掉的那一格不算「還沒填」——它的「去填」連結後面跟的是失敗標記，不是 idle 藥丸。
        broken_cells = text.count(page.QUERY_FAILED)
        self.assertEqual(broken_cells, 1 + 1, "應該只有抽獎那一格與頁首說明各出現一次")

    # ------------------------------------------------------- 填了要翻綠
    async def test_d_filling_a_cell_turns_it_green(self):
        before = await self._page()
        self.assertIn("已填 <b>0</b> 格", before)
        await member_tags.create_tag(self.pool, tenant_id=self.my_tenant_id, slug="vip", name="貴賓")
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE tenants SET settings = coalesce(settings,'{}'::jsonb) || $2::jsonb WHERE id = $1",
                self.my_tenant_id, '{"welcome_text": "您好，歡迎加入"}')
        after = await self._page()
        self.assertIn("已填 1", after, "建了一個標籤，標籤那一格沒有翻成已填")
        self.assertIn("已填 <b>2</b> 格", after)

    async def test_f_fill_link_opens_that_brands_card(self):
        """設定格的「去填」要帶 `?brand=<這一列的 slug>`：品牌設定頁一次列全部品牌、
        只展開一張，不帶的話去到那頁展開的是第一家，人得自己往下找自己那家。
        ⚠️ 突變要打的那條：把 here 改回不帶 open 的 href，這裡必須紅。"""
        self.actor = Actor(1, "root", "管理員", "admin", frozenset())
        text = await self._page()
        for slug in (self.my_slug, self.their_slug):
            self.assertIn(f"href='/admin/tenants?brand={slug}#{slug}'", text,
                          f"{slug} 那一列的去填沒有帶 ?brand={slug}")

    # ------------------------------------- 去填要指到真的能建東西的頁面
    def test_e_every_fill_link_lands_on_a_page_that_can_create(self):
        """「用程式建立」那句話的實質內容是「這一頁建不了」。這裡看的是路由，不是文案。

        把所有後台 router 掛進一個空 app，對每個「去填」連結：要有 GET 路由跟它同路徑，
        而且它的 prefix 底下要有至少一條 POST 路由。指到唯讀頁的連結會紅。
        """
        from app import (admin, admin_campaigns, admin_catalog, admin_forms, admin_journeys,
                         admin_lottery, admin_rich_menus)
        # 直接讀各 router 自己的 routes，不經過 app.include_router：這版 FastAPI 把
        # 掛進去的 router 包成 _IncludedRouter 延遲展開，app.routes 裡看不到它們的 path。
        # APIRouter 在加路由時就套了 prefix，所以這裡拿到的 path 已是完整的。
        routes = [r for module in (admin, admin_campaigns, admin_catalog, admin_forms,
                                   admin_journeys, admin_lottery, admin_rich_menus)
                  for r in module.router.routes]
        gets = {r.path for r in routes if "GET" in getattr(r, "methods", set())}
        posts = [r.path for r in routes if "POST" in getattr(r, "methods", set())]
        hrefs = {h for _k, _l, h, _w in page.SETTING_CELLS} | {h for _t, _l, h, _w, _x in page.TABLE_CELLS}
        for href in sorted(hrefs):
            with self.subTest(href=href):
                self.assertIn(href, gets, f"{href} 沒有 GET 路由，去填會 404")
                prefix = href.rsplit("/", 1)[0] if href.endswith("/new") else href
                self.assertTrue(any(p.startswith(prefix + "/") for p in posts),
                                f"{href} 底下沒有任何 POST：那是一頁只能看不能建的頁面")


class SettingCellsAreRealFieldsTests(unittest.TestCase):
    """每一格「品牌設定」都要真的寫得進 tenants.settings（2026-09-07，幽靈欄守衛）。

    test_e 問的是「去填的頁面底下有沒有 POST」——品牌管理頁有存檔，所以永遠綠。
    它抓不到 2026-09-07 拿掉的那一格「不打擾時段」：頁面打得開、存檔按得下去，
    但 `save_tenant` 根本不寫 `quiet_hours` 這個鍵，那一格永遠「還沒填」而且填不了。
    連結指到打得開、但那一格在那裡根本不存在的頁——這是假出口的下一層。

    判準走到底：不是「表單收得到同名參數」（收了可以不寫），是 **AST 找到
    `save_tenant` 裡真正寫進 settings 的那個 `json.dumps({...})`，比對它的鍵**。
    """

    def test_every_setting_cell_is_written_by_save_tenant(self):
        """⚠️ 突變要打的那條：把 ("quiet_hours", …) 加回 SETTING_CELLS，這裡必須紅。"""
        import ast
        src = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, ast.AsyncFunctionDef) and n.name == "save_tenant")
        written: set[str] = set()
        for node in ast.walk(fn):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "dumps" and node.args
                    and isinstance(node.args[0], ast.Dict)):
                written |= {k.value for k in node.args[0].keys
                            if isinstance(k, ast.Constant) and isinstance(k.value, str)}
        # 錨點：找對了那個 dict 才有資格說「這一格不在裡面」。
        self.assertIn("notify_email", written, "沒找到 save_tenant 寫 settings 的那個 dict，錨點過期了")
        ghosts = [key for key, _l, _h, _w in page.SETTING_CELLS if key not in written]
        self.assertEqual(ghosts, [], (
            f"這些格子 save_tenant 不會寫進 settings，會永遠顯示「還沒填」而且填不了：{ghosts}。"
            f"save_tenant 實際寫的鍵：{sorted(written)}"))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
