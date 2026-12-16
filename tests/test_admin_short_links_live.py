"""短網址成效頁：真 PostgreSQL、真 HTTP 請求（2026-09-07）。

這一頁同時**讀顧客行為**（誰點了什麼、什麼時候）與**寫轉址**（建立一條掛在
我們網域底下的短網址），所以 deny 面不能只看狀態碼：看得到的那一面要證明
「隔壁品牌的字一個都沒印出來」，寫得到的那一面要證明「資料庫裡一列都沒多」。

五組，每一組都有正面與反面：

  1. 品牌牆。指定隔壁品牌看清單（GET）、看明細（GET）、建立（POST）都要 403，
     而且隔壁的連結數不能變。不存在的品牌與不存在的連結編號回同一種 403——
     分得出來的話，這一頁就是「用流水號掃出別家有哪些活動」的機器。
  2. 建立。建得成的那一條要真的在資料庫裡、屬於對的品牌、記得住是誰建的；
     建不成的（http、空的、標籤太長、沒帶品牌）一列都不准寫進去。
  3. 角色。agent 看得到數字、建不了，而且他的 POST 不只是 403，是沒有寫入。
  4. 三種零要長得不一樣：品牌沒有連結／連結沒有點擊／有點擊但認不出人。
     這一組是這一頁的主要價值：三種零的下一步完全不同，混成空表格就等於沒做。
  5. 空狀態的出口是看的人打得開的。建得了的人指向本頁那張表單（同一頁的錨點）；
     建不了的人一個連結都不給——指到他打不開的頁面比不給更糟。

點擊是走真的那條路造出來的：`personal_url()` 組個人化網址 →
`resolve_click()` 驗章 → `record_click()` 落地，跟 app/channels/link_channel.py
的轉址端點同一組呼叫。假造 INSERT 的話，驗到的就不是歸戶真的通不通。

走 httpx 的 ASGI transport（同 tests/test_admin_tag_rules_live.py）。
"""
import pathlib
import re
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
from app import admin_short_links as page, members, short_links  # noqa: E402
from app.admin_auth import Actor  # noqa: E402

BASE = "https://links.example"


class FakeTenant:
    def __init__(self, id_, name, slug):
        self.id, self.name, self.slug = id_, name, slug


class FakeTenants:
    def __init__(self, tenants):
        self._tenants = list(tenants)

    def all(self):
        return self._tenants


class ShortLinkAdminTests(IsolatedSchemaTestCase):
    WHAT = "短網址成效頁（品牌牆含 GET、建立真的落地、壞輸入不落地、三種零分得開）"
    PREFIX = "shortlink"
    EXTRA_MIGRATIONS = ("025-short-links.sql", "032-click-attribution.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        self.their_name = f"隔壁品牌{stamp}"
        self.their_slug = f"nextdoor{stamp}"
        self.their_target = f"https://nextdoor-{stamp}.example/secret-sale"
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"sl-{stamp}", f"短網址測試服務 {stamp}")
            self.mine = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"mine{stamp}", "我家品牌", sid)
            self.theirs = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                self.their_slug, self.their_name, sid)
            self.fresh = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"fresh{stamp}", "全新品牌", sid)

        # 三條連結，各自代表一種狀態。全部走真的 create()。
        self.hot = await short_links.create(
            self.pool, self.mine, "https://example.com/autumn",
            campaign="秋季DM", created_by="amy")
        self.anon = await short_links.create(
            self.pool, self.mine, "https://example.com/poster",
            campaign="街頭海報", created_by="amy")
        self.quiet = await short_links.create(
            self.pool, self.mine, "https://example.com/not-sent-yet",
            campaign="還沒發", created_by="amy")
        self.their_code = await short_links.create(
            self.pool, self.theirs, self.their_target,
            campaign="隔壁的秋季", created_by="bob")

        self.amy_id = await self._member(self.mine, "阿美")
        self.nameless_id = await self._member(self.mine, None)
        self.their_member = await self._member(self.theirs, "隔壁的人")

        # 認得出人的點擊：阿美點兩次、沒暱稱的那位點一次 -> 3 次、2 人。
        await self._click(self.hot, self.amy_id)
        await self._click(self.hot, self.amy_id)
        await self._click(self.hot, self.nameless_id)
        # 認不出人的點擊：兩次，都沒有識別碼。UA 故意帶一段 HTML，
        # 因為 UA 是顧客那端完全控制得了的字串。
        await self._click(self.anon, None, agent="Mozilla/5.0 <script>alert(1)</script>")
        await self._click(self.anon, None)
        # 隔壁品牌自己的點擊：不准被算進我家的數字。
        await self._click(self.their_code, self.their_member)

        self.ids = await self._link_ids()
        self.actor = Actor(7, "amy", "小美", "supervisor", frozenset([self.mine, self.fresh]))
        self._patches = [
            mock.patch.object(page, "_authed", lambda token: True),
            mock.patch.object(page, "actor_from_token", lambda token: self.actor),
            mock.patch.object(page.settings, "public_base_url", BASE),
        ]
        for patch in self._patches:
            patch.start()
        app = FastAPI()
        app.include_router(page.router)
        app.state.pool = self.pool
        app.state.tenants = FakeTenants([
            FakeTenant(self.mine, "我家品牌", f"mine{stamp}"),
            FakeTenant(self.theirs, self.their_name, self.their_slug),
            FakeTenant(self.fresh, "全新品牌", f"fresh{stamp}")])
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://shortlinks.test", follow_redirects=False,
            cookies={"csbot_admin": "x"})

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._patches:
            patch.stop()
        await super().asyncTearDown()

    # ------------------------------------------------------------- 種資料
    async def _member(self, tenant_id: int, display_name):
        uid = f"U{uuid.uuid4().hex}"
        member_id = await members.ensure_member(
            self.pool, tenant_id=tenant_id, channel="line", external_user_id=uid)
        self.assertIsNotNone(member_id, "會員沒建起來，後面的歸戶斷言都不算數")
        if display_name:
            async with self.pool.acquire() as conn:
                await conn.execute("UPDATE members SET display_name=$2 WHERE id=$1",
                                   member_id, display_name)
        return member_id

    async def _click(self, code: str, member_id, agent: str = "Mozilla/5.0"):
        """走真的那條路：組個人化網址 -> 驗章 -> 落地，跟轉址端點同一組呼叫。"""
        url = await short_links.personal_url(self.pool, code, member_id, base_url=BASE)
        segment = url.rsplit("/r/", 1)[1]
        found = await short_links.resolve_click(self.pool, segment)
        self.assertIsNotNone(found.target, "短碼解不開，這次點擊沒有意義")
        if member_id:
            self.assertEqual(found.member_id, member_id,
                             "個人化網址驗不出人，歸戶那一段本來就是壞的")
        ok = await short_links.record_click(self.pool, found.code, found.member_id,
                                            user_agent=agent)
        self.assertTrue(ok, "點擊沒有記進去")

    async def _link_ids(self) -> dict:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT id, code FROM short_links")
        return {r["code"]: r["id"] for r in rows}

    async def _count(self, tenant_id: int) -> int:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT count(*)::int FROM short_links WHERE tenant_id=$1", tenant_id)

    async def _row(self, code: str) -> dict:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM short_links WHERE code=$1", code)
        return dict(row) if row else None

    # ------------------------------------------------------------- 取頁面
    async def _list(self, tenant_id=None, expect=200) -> str:
        url = "/admin/short-links"
        if tenant_id is not None:
            url += f"?tenant_id={tenant_id}"
        response = await self.client.get(url)
        self.assertEqual(response.status_code, expect, response.text[:300])
        return response.text

    async def _detail(self, code: str, expect=200) -> str:
        response = await self.client.get(f"/admin/short-links/{self.ids[code]}")
        self.assertEqual(response.status_code, expect, response.text[:300])
        return response.text

    async def _create(self, **fields):
        return await self.client.post("/admin/short-links/create", data=fields)

    @staticmethod
    def _empty_blocks(text: str):
        """空狀態區塊。兩種引號都要認——tests/test_empty_state_links.py 的掃描器
        就是這樣寫的，只認一種的話會漏掉一半的空狀態，而漏掉的那一半剛好
        是「你還沒有被授權任何品牌」那一塊。"""
        return re.findall(r"""class=['"]empty['"]>(.{0,600}?)</div>""", text, re.S)

    # ------------------------------------------------------- 1. 品牌牆
    async def test_a_a_supervisor_cannot_read_or_write_the_brand_next_door(self):
        """deny 面。拿掉 _pick_tenant 的權限過濾或 _ONE 的 tenant 條件，這裡必須紅。"""
        listed = await self.client.get(f"/admin/short-links?tenant_id={self.theirs}")
        self.assertEqual(listed.status_code, 403)
        detail = await self.client.get(f"/admin/short-links/{self.ids[self.their_code]}")
        self.assertEqual(detail.status_code, 403, "隔壁品牌的點擊明細被看到了")

        before = await self._count(self.theirs)
        created = await self._create(tenant_id=str(self.theirs),
                                     target_url="https://evil.example/x", campaign="偷建的")
        self.assertEqual(created.status_code, 403)
        self.assertEqual(await self._count(self.theirs), before,
                         "隔壁品牌底下多了一條短網址——品牌牆漏的是寫入不是讀取")

        ghost_brand = await self.client.get("/admin/short-links?tenant_id=999999")
        self.assertEqual(ghost_brand.status_code, 403, "不存在與沒權限要長得一樣")
        ghost_link = await self.client.get("/admin/short-links/99999999")
        self.assertEqual(ghost_link.status_code, 403, "不存在與沒權限要長得一樣")

    async def test_a_my_page_never_leaks_a_word_from_next_door(self):
        text = await self._list()
        self.assertIn("我家品牌", text)
        self.assertIn(self.hot, text, "自己的短碼要看得到，否則下面的 notIn 是空話")
        self.assertNotIn(self.their_code, text, "隔壁品牌的短碼出現在我家清單上")
        self.assertNotIn(self.their_target, text, "隔壁品牌的目標網址被印出來了")

    # ------------------------------------------------------- 2. 建立
    async def test_b_creating_a_link_really_writes_it_and_shows_the_full_url(self):
        response = await self._create(tenant_id=str(self.mine),
                                      target_url="https://example.com/winter",
                                      campaign="冬季DM")
        self.assertEqual(response.status_code, 303, response.text[:300])
        location = response.headers["location"]
        code = re.search(r"created=([0-9A-Za-z]+)", location).group(1)

        row = await self._row(code)
        self.assertIsNotNone(row, "畫面說建好了，資料庫裡卻沒有這一列")
        self.assertEqual(row["tenant_id"], self.mine)
        self.assertEqual(row["target_url"], "https://example.com/winter")
        self.assertEqual(row["campaign"], "冬季DM")
        self.assertEqual(row["created_by"], "amy", "誰建的沒記下來，出事查不到人")

        landed = await self.client.get(location)
        self.assertEqual(landed.status_code, 200)
        self.assertIn(f"{BASE}/r/{code}", landed.text,
                      "沒有給出可以直接複製的完整網址，人得自己拼一個出來")
        self.assertIn("冬季DM", landed.text)

    async def test_b_a_link_that_cannot_work_is_refused_and_nothing_is_written(self):
        """建不成的時候一列都不准寫進去，而且要說得出為什麼。"""
        before = await self._count(self.mine)
        cases = (
            ("http://example.com/insecure", "秋季", "https"),
            ("", "秋季", "一定要有目標網址"),
            ("https://example.com/x", "長" * (page._MAX_CAMPAIGN + 1), "用途標籤最多"),
        )
        for target, label, expected in cases:
            with self.subTest(target=target[:30], label=label[:10]):
                response = await self._create(tenant_id=str(self.mine),
                                              target_url=target, campaign=label)
                self.assertEqual(response.status_code, 303, response.text[:200])
                landed = await self.client.get(response.headers["location"])
                self.assertIn("沒有建立", landed.text)
                self.assertIn(expected, landed.text,
                              "退件了卻沒說是哪裡不對，人只會原封不動再按一次")
        self.assertEqual(await self._count(self.mine), before,
                         "被退件的連結還是寫進資料庫了")

    async def test_b_a_post_without_a_brand_writes_nothing_anywhere(self):
        """沒帶品牌不准落到「有權限的第一個品牌」。斷言的是兩個品牌都沒有多出連結。"""
        before_mine = await self._count(self.mine)
        before_fresh = await self._count(self.fresh)
        statuses = []
        for payload in (dict(target_url="https://example.com/a"),
                        dict(tenant_id="", target_url="https://example.com/b"),
                        dict(tenant_id="  ", target_url="https://example.com/c")):
            response = await self._create(**payload)
            statuses.append(response.status_code)
        self.assertEqual(await self._count(self.mine), before_mine,
                         "沒帶品牌的 POST 猜了一個品牌，而且回報成功")
        self.assertEqual(await self._count(self.fresh), before_fresh)
        for status in statuses:
            self.assertEqual(status, 403)

    # ------------------------------------------------------- 3. 角色
    async def test_c_an_agent_reads_the_numbers_but_cannot_create(self):
        self.actor = Actor(8, "bob", "小明", "agent", frozenset([self.mine]))
        text = await self._list()
        self.assertIn("建不了短網址", text)
        self.assertNotIn('action="/admin/short-links/create"', text,
                         "按了會 403 的表單還留在畫面上")
        self.assertIn("秋季DM", text, "看不到數字的話這條測的就不是角色而是牆")

        before = await self._count(self.mine)
        response = await self._create(tenant_id=str(self.mine),
                                      target_url="https://example.com/agent", campaign="偷建")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(await self._count(self.mine), before,
                         "agent 的 POST 被回 403，但東西還是寫進去了")

    # ------------------------------------------------------- 4. 三種零
    async def test_d_a_brand_with_no_links_is_not_a_link_with_no_clicks(self):
        """第一種零：整個品牌還沒開始。這一頁不准把它顯示成「沒有人點」。"""
        empty = await self._list(self.fresh)
        self.assertIn(page.NO_LINKS, empty)
        self.assertNotIn(page.NO_CLICKS, empty,
                         "「還沒有短網址」被講成「還沒有人點過」，兩者的下一步完全不同")

        busy = await self._list(self.mine)
        self.assertNotIn(page.NO_LINKS, busy, "有連結的品牌不該說自己沒有連結")

    async def test_d_a_link_nobody_clicked_says_so_on_both_pages(self):
        """第二種零：連結建好了，還沒有人點。"""
        listed = await self._list(self.mine)
        self.assertIn(page.NO_CLICKS, listed)

        detail = await self._detail(self.quiet)
        self.assertIn(page.NO_CLICKS, detail)
        self.assertNotIn(page.ANON_ONLY, detail,
                         "「沒有人點」被講成「有人點但認不出」——那是兩種完全不同的處境")
        self.assertIn("最後一次點擊：—", detail)

    async def test_d_clicks_that_belong_to_nobody_say_which_kind_of_zero(self):
        """第三種零：有人點了，只是都認不出是誰。突變要打的那條：
        把 _verdict 裡「沒有人點」與「認不出是誰」兩句對調，這裡必須紅。"""
        detail = await self._detail(self.anon)
        self.assertIn("被點了 2 次", detail)
        self.assertIn(page.ANON_ONLY, detail)
        self.assertNotIn("這條短網址" + page.NO_CLICKS, detail,
                         "有兩次點擊卻說沒有人點過")
        self.assertEqual(detail.count("認不出是誰"), 3,
                         "兩列明細各要說一次認不出，加上上面那句總結")
        # UA 是顧客那端控制得了的字串，一定要 escape。
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", detail)
        self.assertNotIn("<script>alert(1)</script>", detail, "UA 沒有 escape，這是儲存型 XSS")

        listed = await self._list(self.mine)
        self.assertIn("2 次", listed)
        self.assertIn(page.ANON_ONLY, listed)

    async def test_d_identified_clicks_are_counted_by_person_not_by_hit(self):
        """三次點擊、兩個人。突變要打的那條：把 stats 的 tenant_id 拿掉或把
        不重複人數換成總點擊數，這裡必須紅。"""
        detail = await self._detail(self.hot)
        self.assertIn("被點了 3 次，其中認得出 2 位", detail,
                      "同一個人點兩次被算成兩個人，後台會拿它去算轉換率")
        self.assertIn("阿美", detail)
        self.assertIn(f"會員 #{self.nameless_id}", detail, "沒有暱稱的人也要指得出是誰")
        self.assertNotIn("隔壁的人", detail, "隔壁品牌的點擊被算進我家這條連結")

        listed = await self._list(self.mine)
        self.assertIn("3 次", listed)
        self.assertIn("2 人", listed)

    # ------------------------------------------------------- 5. 空狀態的出口
    async def test_e_the_empty_state_points_at_something_this_role_can_open(self):
        """建得了的人：指向本頁那張表單，而那張表單真的在這一頁上。"""
        text = await self._list(self.fresh)
        blocks = self._empty_blocks(text)
        self.assertTrue(blocks, "抓不到空狀態區塊，下面的斷言會變成空話")
        self.assertTrue(any("#new" in block for block in blocks),
                        "空狀態沒有指出下一步")
        self.assertIn('id="new"', text, "空狀態指向的錨點在這一頁上不存在")
        self.assertIn('action="/admin/short-links/create"', text)

    async def test_e_an_agent_gets_no_link_he_cannot_open(self):
        """建不了的人：一個連結都不給。指到他打不開的頁面比不給更糟。"""
        self.actor = Actor(8, "bob", "小明", "agent", frozenset([self.fresh]))
        text = await self._list(self.fresh)
        blocks = self._empty_blocks(text)
        self.assertTrue(blocks)
        for block in blocks:
            self.assertNotIn("href=", block,
                             "給了 agent 一個連結——他不是打不開就是按了會 403")
        self.assertIn("要等管理員或主管建立第一條", text,
                      "沒有連結就更要說清楚下一步是什麼，否則畫面等於壞掉")

    async def test_e_an_account_with_no_brand_is_told_why_without_a_dead_link(self):
        self.actor = Actor(9, "cat", "小貓", "agent", frozenset())
        response = await self.client.get("/admin/short-links")
        self.assertEqual(response.status_code, 200)
        blocks = self._empty_blocks(response.text)
        self.assertTrue(blocks)
        for block in blocks:
            self.assertNotIn("href=", block)
        # 2026-09-09：文案改走共用的 `no_brand_empty_state`，「管理」兩個字沒了。
        # 斷言改成兩者都含的那一段——**這一條要守的是「有沒有講清楚原因」，
        # 不是某一版的措辭**；措辭還會再改，原因不會。
        self.assertIn("被授權任何品牌", response.text)

    async def test_e2_an_admin_is_not_told_to_ask_an_admin(self):
        """反面，也是 2026-09-09 才補上的那一半。

        同一頁、同樣沒有品牌，但看的人是管理員時，「請管理員為你授權」是
        循環指路——他照做也走不出去。admin 的空白代表「一個啟用中的品牌都沒有」。
        原本這一頁不分角色只有一種說法，所以這個情況從來沒有被驗過。
        """
        self.actor = Actor(1, "boss", "老闆", "admin", frozenset())
        # 前提要自己造出來：admin 看得到全部品牌，而這個測試環境有三個，
        # 所以他**根本走不到空狀態**。不先把品牌清空的話，下面三條斷言
        # 驗的是一頁正常的清單，跟空狀態一點關係都沒有——
        # 那正是「沒有先證明要驗的路徑被走到」的形狀。
        original = self.client._transport.app.state.tenants
        self.client._transport.app.state.tenants = type(original)([])
        try:
            response = await self.client.get("/admin/short-links")
        finally:
            self.client._transport.app.state.tenants = original
        self.assertEqual(response.status_code, 200)
        self.assertIn("沒有啟用中的品牌", response.text)
        self.assertNotIn("被授權任何品牌", response.text,
                         "又把「沒有品牌」說成「你沒被授權」了")
        self.assertIn("/admin/tenants", response.text, "管理員要有一條走得出去的路")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
