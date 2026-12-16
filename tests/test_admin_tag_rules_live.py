"""貼標規則套用頁：真 PostgreSQL、真 HTTP（2026-09-07）。

這一頁會**寫入**會員標籤，所以 deny 面不能只看 403：要看資料庫裡隔壁品牌的人
有沒有被貼到。四個安靜失敗，各一條：

  1. **品牌牆。** 只被授權自家品牌的主管，指定隔壁品牌看（GET）或套（POST）都要 403，
     而且隔壁的人身上不能多出標籤。
  2. **下拉列的是真資料、分兩層。** 事件種類只列這個品牌實際發生過的（不只 menu_click：
     form_submit、message 都要在）、帶人數；來源跟著所選種類走，menu:xxx 與 form:xxx
     不混在一張清單裡。標籤只列這個品牌的。隔壁品牌的名字、標籤一個都不能出現。
     順帶一個補救場景：表單貼標壞掉那段期間填完沒被貼的人，選 form_submit＋那份表單補回。
  3. **按對按鈕的人才被貼。** 兩個人各按不同鈕，套「媽媽」那顆只貼按媽媽的那位——
     沒有來源過濾的話兩個人都會被貼成媽媽，這正是 團隊 分三組劇本會壞掉的地方。
  4. **0 要說是哪一種 0。** 再套一次是「本來就都有」；沒人按過的按鈕是「沒有人做過」。

走 httpx 的 ASGI transport（同 tests/test_admin_onboarding_live.py）。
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
from app import admin_tag_rules as page, member_activity, member_tags, members  # noqa: E402
from app.admin_auth import Actor  # noqa: E402


class FakeTenant:
    def __init__(self, id_, name, slug):
        self.id, self.name, self.slug = id_, name, slug


class FakeTenants:
    def __init__(self, tenants):
        self._tenants = list(tenants)

    def all(self):
        return self._tenants


class TagRulesPageTests(IsolatedSchemaTestCase):
    WHAT = "貼標規則套用頁（品牌牆會寫入、下拉來自真資料、按對鈕的人才被貼、0 分兩種）"
    PREFIX = "tagrule"
    # 039 加的 is_active：下拉只列還在用的標籤，退役的不該再被選到。
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "039-tag-retire.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        self.my_slug = f"mineonly{stamp}"
        self.their_slug = f"nextdoor{stamp}"
        self.their_name = f"隔壁品牌{stamp}"
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"tr-{stamp}", f"貼標規則測試服務 {stamp}")
            self.mine = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                self.my_slug, "我家品牌", sid)
            self.theirs = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                self.their_slug, self.their_name, sid)
        # 我家：兩個人各按一顆鈕、一個人只說過話；隔壁：一個人按了媽媽鈕。
        self.mama, _ = await self._clicked(self.mine, "action=mama")
        self.student, _ = await self._clicked(self.mine, "action=student")
        self.talker, uid = await self._member(self.mine)
        await members.record_event(self.pool, tenant_id=self.mine, channel="line",
                                   external_user_id=uid, event_type=members.MESSAGE)
        self.their_mama, _ = await self._clicked(self.theirs, "action=mama")
        # 填過表單的人：跟正式環境同一種寫法（event_type=form_submit、source='form:<slug>'）。
        # 這是「補救」用途的資料：表單貼標壞掉那段期間，填完卻沒被貼標的人。
        # 正取與候補記的是同一種事件、同一個 source，只差 payload.status（member_activity:219）。
        self.filler, uid = await self._member(self.mine)
        await members.record_event(self.pool, tenant_id=self.mine, channel="line",
                                   external_user_id=uid, event_type=members.FORM_SUBMIT,
                                   source=member_activity.FORM_PREFIX + "sep-signup",
                                   payload={"kind": "signup", "status": "submitted"})
        self.waitlister, uid = await self._member(self.mine)
        await members.record_event(self.pool, tenant_id=self.mine, channel="line",
                                   external_user_id=uid, event_type=members.FORM_SUBMIT,
                                   source=member_activity.FORM_PREFIX + "sep-signup",
                                   payload={"kind": "signup", "status": "waitlisted"})
        for slug in ("mama", "student", "signed"):
            await member_tags.create_tag(self.pool, tenant_id=self.mine, slug=slug)
        await member_tags.create_tag(self.pool, tenant_id=self.theirs, slug="mama")
        self.their_only_tag = f"theirsonly{stamp}"
        await member_tags.create_tag(self.pool, tenant_id=self.theirs, slug=self.their_only_tag)

        self.actor = Actor(7, "amy", "小美", "supervisor", frozenset({self.mine}))
        self._patches = [
            mock.patch.object(page, "_authed", lambda token: True),
            mock.patch.object(page, "actor_from_token", lambda token: self.actor)]
        for patch in self._patches:
            patch.start()
        app = FastAPI()
        app.include_router(page.router)
        app.state.pool = self.pool
        app.state.tenants = FakeTenants([
            FakeTenant(self.mine, "我家品牌", self.my_slug),
            FakeTenant(self.theirs, self.their_name, self.their_slug)])
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://tagrules.test", follow_redirects=False,
            cookies={"csbot_admin": "x"})

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._patches:
            patch.stop()
        await super().asyncTearDown()

    # ------------------------------------------------------------- 種資料
    async def _member(self, tenant_id: int) -> tuple[int, str]:
        uid = f"U{uuid.uuid4().hex}"
        member_id = await members.ensure_member(
            self.pool, tenant_id=tenant_id, channel="line", external_user_id=uid)
        self.assertIsNotNone(member_id)
        return member_id, uid

    async def _clicked(self, tenant_id: int, postback: str) -> tuple[int, str]:
        """走真的 record_menu_click：source 會是 'menu:<action>'，跟正式環境同一種寫法。"""
        member_id, uid = await self._member(tenant_id)
        got = await member_activity.record_menu_click(
            self.pool, tenant_id=tenant_id, channel="line",
            external_user_id=uid, postback_data=postback)
        self.assertIsNotNone(got, "選單點擊沒記進去，後面的斷言都不算數")
        return member_id, uid

    async def _slugs_of(self, member_id: int) -> list[str]:
        return sorted(t["slug"] for t in await member_tags.tags_of(self.pool, member_id))

    async def _apply(self, tenant_id, event: str, tag: str):
        return await self.client.post("/admin/tag-rules/apply", data={
            "tenant_id": str(tenant_id), "event": event, "tag_slug": tag})

    async def _page(self, tenant_id=None, event_type: str = "") -> str:
        url = "/admin/tag-rules?" + (f"tenant_id={tenant_id}&" if tenant_id else "") + \
            (f"event_type={event_type}" if event_type else "")
        response = await self.client.get(url)
        self.assertEqual(response.status_code, 200, response.text[:300])
        return response.text

    @staticmethod
    def _source_values(text: str) -> list[str]:
        """來源下拉裡的 value（不含標籤下拉：標籤的 option 沒有「（N 人）」）。"""
        return re.findall(r"<option value='([^']+)'>[^<]*（\d+ 人）</option>", text)

    # ------------------------------------------------------------- 1. 品牌牆
    async def test_a_a_supervisor_cannot_see_or_tag_the_brand_next_door(self):
        """⚠️ deny 面：拿掉 _allowed() 過濾，這裡必須紅——而且是資料庫裡多出標籤那一條先紅。"""
        looked = await self.client.get(f"/admin/tag-rules?tenant_id={self.theirs}")
        self.assertEqual(looked.status_code, 403)
        applied = await self._apply(self.theirs, "menu_click|menu:mama", "mama")
        self.assertEqual(applied.status_code, 403)
        self.assertEqual(await self._slugs_of(self.their_mama), [],
                         "隔壁品牌的人被貼上標籤了——品牌牆漏了，這是寫入不是外洩")
        ghost = await self.client.get("/admin/tag-rules?tenant_id=999999")
        self.assertEqual(ghost.status_code, 403, "不存在與沒權限要長得一樣")

    async def test_a_the_page_never_mentions_the_brand_next_door(self):
        text = await self._page()
        self.assertIn("我家品牌", text)
        self.assertNotIn(self.their_name, text)
        self.assertNotIn(self.their_slug, text)
        self.assertNotIn(self.their_only_tag, text, "隔壁品牌的標籤出現在下拉裡")

    # ------------------------------------------------------------- 2. 下拉來自真資料
    async def test_b_event_types_are_every_kind_that_really_happened(self):
        """第一層不只 menu_click：表單提交、純聊天都要列，各帶人數。"""
        text = await self._page()
        self.assertIn("form_submit（2 人）", text)
        self.assertIn("menu_click（2 人）", text)
        self.assertIn("message（1 人）", text)
        self.assertNotIn("link_click", text, "沒發生過的事件種類不該出現——那是打字用的清單，不是資料")

    async def test_b_sources_follow_the_chosen_event_type(self):
        """第二層跟著第一層走：選 menu_click 只看得到 menu:xxx，選 form_submit 只看得到 form:xxx。
        ⚠️ 突變要打的那條：來源查詢不再按事件種類過濾，menu 與 form 的來源混在同一張清單，這裡必須紅。"""
        menu = await self._page(event_type="menu_click")
        self.assertEqual(self._source_values(menu),
                         ["menu_click", "menu_click|menu:mama", "menu_click|menu:student"])
        self.assertIn(f"{page.ANY_SOURCE}（2 人）", menu)
        self.assertNotIn("form:sep-signup", menu, "表單的來源混進選單的來源清單")

        form = await self._page(event_type="form_submit")
        self.assertEqual(self._source_values(form), ["form_submit", "form_submit|form:sep-signup"])
        self.assertNotIn("menu:mama", form)

        chat = await self._page(event_type="message")
        self.assertEqual(self._source_values(chat), ["message"], "沒有來源的事件只有「全部來源」")

        unknown = await self._page(event_type="never-happened")
        self.assertEqual(self._source_values(unknown), self._source_values(await self._page()),
                         "打錯的事件種類退回第一種，不是空白頁")

    async def test_b_remediation_tags_the_people_who_filled_the_form(self):
        """補救用途：表單貼標壞掉那段期間填完沒被貼的人，選 form_submit＋那份表單一次補回。"""
        response = await self._apply(self.mine, "form_submit|form:sep-signup", "signed")
        self.assertEqual(response.status_code, 303, response.text[:300])
        self.assertEqual(await self._slugs_of(self.filler), ["signed"])
        for untouched in (self.mama, self.student, self.talker):
            self.assertEqual(await self._slugs_of(untouched), [], "沒填表單的人不該被貼")

    async def test_b_remediation_skips_the_waitlisted_like_submit_does(self):
        """同一份表單、一個正取一個候補：只有正取被貼。forms.submit 只給正取貼完成標籤，
        補救若把候補也補進「已報名」，活動當天會多來一群沒座位的人（Codex Major 2）。
        ⚠️ 突變要打的那條：套用時不帶 payload_status（或 _status_filter 恆回 None），這裡必須紅。"""
        response = await self._apply(self.mine, "form_submit|form:sep-signup", "signed")
        self.assertEqual(response.status_code, 303, response.text[:300])
        self.assertEqual(await self._slugs_of(self.waitlister), [],
                         "候補者被補進「已報名」了——跟表單完成貼標的規矩不一致")
        self.assertEqual(await self._slugs_of(self.filler), ["signed"])
        landed = await self.client.get(response.headers["location"])
        self.assertIn("符合 <b>1</b> 人，新貼上 <b>1</b> 人", landed.text,
                      "「符合」也要只算正取，不然減出來的「本來就有」是錯的")

    # ------------------------------------------------------------- 3. 按對鈕的人才被貼
    async def test_c_applying_the_mama_button_tags_only_the_person_who_pressed_it(self):
        """⚠️ 突變要打的那條：套用時不帶 event_source（不分來源），按學生鈕的人也會被貼成媽媽。"""
        response = await self._apply(self.mine, "menu_click|menu:mama", "mama")
        self.assertEqual(response.status_code, 303, response.text[:300])
        self.assertEqual(await self._slugs_of(self.mama), ["mama"])
        self.assertEqual(await self._slugs_of(self.student), [],
                         "按學生鈕的人被貼成媽媽——來源沒有過濾，分三組會全部變成一組")
        self.assertEqual(await self._slugs_of(self.talker), [])
        self.assertEqual(await self._slugs_of(self.their_mama), [], "隔壁按媽媽鈕的人不該被貼")
        landed = await self.client.get(response.headers["location"])
        self.assertIn("符合 <b>1</b> 人，新貼上 <b>1</b> 人", landed.text)
        tags = await member_tags.tags_of(self.pool, self.mama)
        self.assertEqual(tags[0]["source"], "rule:menu_click:menu:mama",
                         "誰貼的要記到按鈕那一層，日後才撤得掉這一條")

    async def test_c_any_source_tags_everyone_who_pressed_any_button(self):
        response = await self._apply(self.mine, "menu_click", "student")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(await self._slugs_of(self.mama), ["student"])
        self.assertEqual(await self._slugs_of(self.student), ["student"])
        self.assertEqual(await self._slugs_of(self.talker), [], "只說過話、沒按鈕的人不算")
        self.assertEqual(await self._slugs_of(self.filler), [], "只填過表單、沒按鈕的人不算")
        self.assertEqual(await self._slugs_of(self.waitlister), [])

    # ------------------------------------------------------------- 4. 兩種 0
    async def test_d_zero_says_which_kind_of_zero(self):
        """⚠️ 突變要打的那條：把「沒有人做過」與「本來就都有」兩句對調，這裡必須紅。"""
        first = await self._apply(self.mine, "menu_click|menu:mama", "mama")
        again = await self._apply(self.mine, "menu_click|menu:mama", "mama")
        landed = await self.client.get(again.headers["location"])
        self.assertIn("本來就都有", landed.text)
        self.assertNotIn("沒有人做過", landed.text)
        self.assertEqual(await self._slugs_of(self.mama), ["mama"], "重套不該重複貼")

        nobody = await self._apply(self.mine, "menu_click|menu:nobody", "mama")
        landed = await self.client.get(nobody.headers["location"])
        self.assertIn("沒有人做過這個事件", landed.text)
        self.assertNotIn("本來就都有", landed.text)
        self.assertEqual(first.status_code, 303)

    # ------------------------------------------------------------- 角色與壞輸入
    async def test_e_an_agent_can_look_but_not_apply(self):
        self.actor = Actor(8, "bob", "小明", "agent", frozenset({self.mine}))
        text = await self._page()
        self.assertIn("套不了", text)
        self.assertNotIn('action="/admin/tag-rules/apply"', text)
        response = await self._apply(self.mine, "menu_click|menu:mama", "mama")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(await self._slugs_of(self.mama), [])

    async def test_f_a_post_without_a_brand_writes_nothing(self):
        """POST 缺 tenant_id 不准落到「有權限的第一個品牌」。斷言的是資料庫沒人被貼——
        狀態碼對但還是寫進去了，正是最壞的形狀。
        ⚠️ 突變要打的那條：把 POST 的空字串前置判斷拿掉（退回 _pick_tenant 的預設），這裡必須紅。"""
        # 多品牌主管：兩個品牌都有權限，「第一個」才有東西可以猜。
        self.actor = Actor(9, "cat", "小貓", "supervisor", frozenset({self.mine, self.theirs}))
        statuses = []
        for payload in ({"event": "menu_click|menu:mama", "tag_slug": "mama"},
                        {"tenant_id": "", "event": "menu_click|menu:mama", "tag_slug": "mama"},
                        {"tenant_id": "  ", "event": "menu_click|menu:mama", "tag_slug": "mama"}):
            response = await self.client.post("/admin/tag-rules/apply", data=payload)
            statuses.append(response.status_code)
        # 先查資料庫、再看狀態碼：這條要證明的是「沒寫進去」，狀態碼只是附帶。
        for member in (self.mama, self.student, self.their_mama):
            self.assertEqual(await self._slugs_of(member), [],
                             "沒帶品牌的 POST 貼到人了——它猜了一個品牌而且回報成功")
        for status in statuses:
            self.assertIn(status, (400, 403))

    async def test_f_a_tag_from_another_brand_is_refused_not_silently_zero(self):
        response = await self._apply(self.mine, "menu_click|menu:mama", self.their_only_tag)
        self.assertEqual(response.status_code, 400, response.text[:300])
        self.assertEqual(await self._slugs_of(self.mama), [])
        missing = await self._apply(self.mine, "", "mama")
        self.assertEqual(missing.status_code, 400)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
