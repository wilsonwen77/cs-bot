"""會員標籤的真資料庫測試。

為什麼一定要真 DB：這一刀的價值幾乎全在 SQL 語義——品牌牆是不是真的寫在
JOIN 條件裡、UNIQUE 是不是真的讓重跑規則只補增量、回溯貼標那一句
INSERT ... SELECT 撈到的到底是誰。這些用假物件測等於測我自己寫的假物件。

deny 面是重點：標籤會決定誰收到群發訊息，貼錯品牌等於把 A 家的優惠發給 B 家的客人。
"""
import pathlib
import sys
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import member_tags, members  # noqa: E402


class MemberTagTests(IsolatedSchemaTestCase):
    WHAT = "會員標籤（member_tags／member_tag_links）"
    PREFIX = "member_tags"
    # 024 不在核心遷移清單裡（核心清單只放「大家都要」的表），所以自己掛上來。
    EXTRA_MIGRATIONS = ("024-member-tags.sql",)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.brand_a = await self._brand("a")
        self.brand_b = await self._brand("b")

    async def _brand(self, tag: str) -> int:
        stamp = f"{tag}-{uuid.uuid4().hex[:8]}"
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"tag-{stamp}", f"標籤測試服務 {stamp}")
            return await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"tag-{stamp}", f"標籤測試品牌 {stamp}", sid)

    async def _member(self, tenant_id: int) -> tuple[int, str]:
        uid = f"U{uuid.uuid4().hex}"
        member_id = await members.ensure_member(
            self.pool, tenant_id=tenant_id, channel="line", external_user_id=uid)
        self.assertIsNotNone(member_id, "建會員失敗，後面的斷言都不算數")
        return member_id, uid

    async def _said_something(self, tenant_id: int, uid: str) -> None:
        got = await members.record_event(
            self.pool, tenant_id=tenant_id, channel="line",
            external_user_id=uid, event_type=members.MESSAGE)
        self.assertIsNotNone(got, "事件沒記進去，回溯貼標就無從測起")

    async def _slugs_of(self, member_id: int) -> list[str]:
        return [t["slug"] for t in await member_tags.tags_of(self.pool, member_id)]

    # ------------------------------------------------------------- allow 面
    async def test_a_tag_can_be_created_attached_and_found_from_both_sides(self):
        await member_tags.create_tag(
            self.pool, tenant_id=self.brand_a, slug="vip", name="VIP 會員",
            category=member_tags.BASIC, color="#c8a55b")
        member_id, _ = await self._member(self.brand_a)
        self.assertTrue(await member_tags.attach(
            self.pool, member_id=member_id, tag_slug="vip", source="admin:1"))

        # 方向一：這個人有哪些標籤
        tags = await member_tags.tags_of(self.pool, member_id)
        self.assertEqual([t["slug"] for t in tags], ["vip"])
        self.assertEqual(tags[0]["name"], "VIP 會員")
        self.assertEqual(tags[0]["source"], "admin:1")

        # 方向二：這個標籤有哪些人
        people = await member_tags.members_with(
            self.pool, tenant_id=self.brand_a, tag_slug="vip")
        self.assertEqual([p["id"] for p in people], [member_id])

    # -------------------------------------------------- deny 面（本檔重點）
    async def test_a_tag_from_one_brand_cannot_be_attached_to_another_brands_member(self):
        """貼錯品牌等於把 A 家的優惠發給 B 家的客人，而群發送出去就收不回來。"""
        await member_tags.create_tag(self.pool, tenant_id=self.brand_a, slug="vip")
        stranger, _ = await self._member(self.brand_b)
        with self.assertRaises(ValueError):
            await member_tags.attach(
                self.pool, member_id=stranger, tag_slug="vip", source="admin:1")
        self.assertEqual(await self._slugs_of(stranger), [])

    async def test_the_same_slug_in_two_brands_stays_two_separate_tags(self):
        """slug 只在品牌內唯一；兩家都叫 vip 的標籤彼此不該看得到對方的人。"""
        await member_tags.create_tag(self.pool, tenant_id=self.brand_a, slug="vip")
        await member_tags.create_tag(self.pool, tenant_id=self.brand_b, slug="vip")
        a_member, _ = await self._member(self.brand_a)
        b_member, _ = await self._member(self.brand_b)
        await member_tags.attach(self.pool, member_id=a_member, tag_slug="vip")
        await member_tags.attach(self.pool, member_id=b_member, tag_slug="vip")
        self.assertEqual(
            [p["id"] for p in await member_tags.members_with(
                self.pool, tenant_id=self.brand_a, tag_slug="vip")],
            [a_member])
        self.assertEqual(
            [p["id"] for p in await member_tags.members_with(
                self.pool, tenant_id=self.brand_b, tag_slug="vip")],
            [b_member])

    async def test_an_empty_slug_is_refused_everywhere(self):
        """空 slug 若進得去，之後每次查詢都會安靜地對不到任何標籤。"""
        member_id, _ = await self._member(self.brand_a)
        with self.assertRaises(ValueError):
            await member_tags.create_tag(self.pool, tenant_id=self.brand_a, slug="   ")
        with self.assertRaises(ValueError):
            await member_tags.attach(self.pool, member_id=member_id, tag_slug="")
        with self.assertRaises(ValueError):
            await member_tags.members_with(
                self.pool, tenant_id=self.brand_a, tag_slug="")

    async def test_attaching_a_tag_that_does_not_exist_is_refused(self):
        member_id, _ = await self._member(self.brand_a)
        with self.assertRaises(ValueError):
            await member_tags.attach(
                self.pool, member_id=member_id, tag_slug="never-created")

    async def test_a_tag_without_a_brand_is_refused(self):
        with self.assertRaises(ValueError):
            await member_tags.create_tag(self.pool, tenant_id=0, slug="vip")

    async def test_an_unknown_category_is_refused(self):
        """分類寫錯的標籤不屬於任何後台分組，在畫面上等於消失。"""
        with self.assertRaises(ValueError):
            await member_tags.create_tag(
                self.pool, tenant_id=self.brand_a, slug="vip", category="不存在的分類")

    async def test_an_unbounded_list_is_refused(self):
        await member_tags.create_tag(self.pool, tenant_id=self.brand_a, slug="vip")
        with self.assertRaises(ValueError):
            await member_tags.members_with(
                self.pool, tenant_id=self.brand_a, tag_slug="vip",
                limit=member_tags.MAX_PAGE + 1)

    # --------------------------------------------------------------- 冪等
    async def test_creating_the_same_tag_twice_returns_the_same_tag(self):
        first = await member_tags.create_tag(
            self.pool, tenant_id=self.brand_a, slug="vip", name="VIP 會員")
        second = await member_tags.create_tag(
            self.pool, tenant_id=self.brand_a, slug="vip", name="英文預設名")
        self.assertEqual(first, second)
        async with self.pool.acquire() as conn:
            count = await conn.fetchval(
                "SELECT count(*) FROM member_tags WHERE tenant_id=$1", self.brand_a)
            name = await conn.fetchval(
                "SELECT name FROM member_tags WHERE id=$1", first)
        self.assertEqual(count, 1)
        self.assertEqual(name, "VIP 會員", "第二次初始化不該蓋掉後台改過的名字")

    async def test_the_same_slug_in_different_case_is_the_same_tag(self):
        """'VIP' 與 'vip' 若變成兩個標籤，後台會出現兩行一樣的字，分眾會漏一半的人。"""
        first = await member_tags.create_tag(
            self.pool, tenant_id=self.brand_a, slug="VIP")
        second = await member_tags.create_tag(
            self.pool, tenant_id=self.brand_a, slug=" vip ")
        self.assertEqual(first, second)

    async def test_attaching_the_same_tag_twice_leaves_exactly_one_link(self):
        await member_tags.create_tag(self.pool, tenant_id=self.brand_a, slug="vip")
        member_id, _ = await self._member(self.brand_a)
        self.assertTrue(await member_tags.attach(
            self.pool, member_id=member_id, tag_slug="vip"))
        self.assertTrue(await member_tags.attach(
            self.pool, member_id=member_id, tag_slug="vip"))
        self.assertEqual(await self._slugs_of(member_id), ["vip"])

    # --------------------------------------------------------------- 撕標
    async def test_detaching_then_attaching_again_works(self):
        await member_tags.create_tag(self.pool, tenant_id=self.brand_a, slug="vip")
        member_id, _ = await self._member(self.brand_a)
        await member_tags.attach(self.pool, member_id=member_id, tag_slug="vip")
        self.assertTrue(await member_tags.detach(
            self.pool, member_id=member_id, tag_slug="vip"))
        self.assertEqual(await self._slugs_of(member_id), [])
        self.assertTrue(await member_tags.attach(
            self.pool, member_id=member_id, tag_slug="vip"))
        self.assertEqual(await self._slugs_of(member_id), ["vip"])

    async def test_detaching_something_that_was_never_attached_is_not_an_error(self):
        """目標狀態已經達成——但 slug 打錯字仍要炸，否則標籤會一直留在人身上。"""
        await member_tags.create_tag(self.pool, tenant_id=self.brand_a, slug="vip")
        member_id, _ = await self._member(self.brand_a)
        self.assertFalse(await member_tags.detach(
            self.pool, member_id=member_id, tag_slug="vip"))
        with self.assertRaises(ValueError):
            await member_tags.detach(
                self.pool, member_id=member_id, tag_slug="typo-slug")

    # ------------------------------------------------- 回溯貼標（本檔重點）
    async def test_a_rule_tags_exactly_the_people_who_did_the_event(self):
        """規格 §4 的自動貼標條件全是事件，而事件已經在 member_events 裡了——
        所以規則可以事後補寫，並且回溯套用到過去的資料。"""
        await member_tags.create_tag(
            self.pool, tenant_id=self.brand_a, slug="talked",
            name="說過話", category=member_tags.AUTO)
        talker_one, uid_one = await self._member(self.brand_a)
        talker_two, uid_two = await self._member(self.brand_a)
        silent, _ = await self._member(self.brand_a)
        await self._said_something(self.brand_a, uid_one)
        await self._said_something(self.brand_a, uid_two)

        tagged = await member_tags.apply_rule(
            self.pool, tenant_id=self.brand_a, tag_slug="talked",
            event_type=members.MESSAGE)

        self.assertEqual(tagged, 2)
        self.assertEqual(await self._slugs_of(talker_one), ["talked"])
        self.assertEqual(await self._slugs_of(talker_two), ["talked"])
        self.assertEqual(await self._slugs_of(silent), [],
                         "沒做過這件事的人不該被貼上")
        self.assertEqual(
            {p["id"] for p in await member_tags.members_with(
                self.pool, tenant_id=self.brand_a, tag_slug="talked")},
            {talker_one, talker_two})

    async def test_a_rule_records_who_tagged_so_it_can_be_undone_later(self):
        """撤銷一條寫錯的規則，靠的就是 source 欄；留空等於砍掉回收路徑。"""
        await member_tags.create_tag(self.pool, tenant_id=self.brand_a, slug="talked")
        member_id, uid = await self._member(self.brand_a)
        await self._said_something(self.brand_a, uid)
        await member_tags.apply_rule(
            self.pool, tenant_id=self.brand_a, tag_slug="talked",
            event_type=members.MESSAGE)
        tags = await member_tags.tags_of(self.pool, member_id)
        self.assertEqual(tags[0]["source"], f"rule:{members.MESSAGE}")

    async def test_a_rule_can_be_rerun_and_only_picks_up_the_new_people(self):
        """規則是每天要重跑的——重跑一次就多貼一輪的話，人數會變成天數的倍數。"""
        await member_tags.create_tag(self.pool, tenant_id=self.brand_a, slug="talked")
        _, uid_one = await self._member(self.brand_a)
        await self._said_something(self.brand_a, uid_one)
        self.assertEqual(await member_tags.apply_rule(
            self.pool, tenant_id=self.brand_a, tag_slug="talked",
            event_type=members.MESSAGE), 1)
        # 完全相同的第二次：沒有新的人，所以是 0，而不是再貼一輪。
        self.assertEqual(await member_tags.apply_rule(
            self.pool, tenant_id=self.brand_a, tag_slug="talked",
            event_type=members.MESSAGE), 0)

        latecomer, uid_two = await self._member(self.brand_a)
        await self._said_something(self.brand_a, uid_two)
        self.assertEqual(await member_tags.apply_rule(
            self.pool, tenant_id=self.brand_a, tag_slug="talked",
            event_type=members.MESSAGE), 1)
        self.assertEqual(await self._slugs_of(latecomer), ["talked"])
        self.assertEqual(len(await member_tags.members_with(
            self.pool, tenant_id=self.brand_a, tag_slug="talked")), 2)

    async def test_a_rule_never_reaches_across_brands(self):
        """漏掉任何一個 tenant_id 等值，這一句就是一台跨品牌貼標機。"""
        await member_tags.create_tag(self.pool, tenant_id=self.brand_a, slug="talked")
        _, uid_a = await self._member(self.brand_a)
        outsider, uid_b = await self._member(self.brand_b)
        await self._said_something(self.brand_a, uid_a)
        await self._said_something(self.brand_b, uid_b)

        tagged = await member_tags.apply_rule(
            self.pool, tenant_id=self.brand_a, tag_slug="talked",
            event_type=members.MESSAGE)
        self.assertEqual(tagged, 1, "B 品牌也有人說過話，但不該被 A 的規則貼到")
        self.assertEqual(await self._slugs_of(outsider), [])

    async def _pressed(self, tenant_id: int, uid: str, button: str) -> None:
        got = await members.record_event(
            self.pool, tenant_id=tenant_id, channel="line",
            external_user_id=uid, event_type=members.MENU_CLICK, source=f"menu:{button}")
        self.assertIsNotNone(got)

    async def test_a_rule_with_event_source_tags_only_that_button(self):
        """三顆按鈕全是 menu_click、只差 source。沒有來源過濾，「按過媽媽鈕的人」跟
        「按過任何鈕的人」是同一群，分三組的劇本做不出來（2026-09-07）。
        ⚠️ 突變要打的那條：把 _APPLY_RULE 的 `($5 IS NULL OR e.source = $5)` 拿掉，這裡必須紅。"""
        await member_tags.create_tag(self.pool, tenant_id=self.brand_a, slug="mama")
        mama, uid_mama = await self._member(self.brand_a)
        student, uid_student = await self._member(self.brand_a)
        await self._pressed(self.brand_a, uid_mama, "mama")
        await self._pressed(self.brand_a, uid_student, "student")

        tagged = await member_tags.apply_rule(
            self.pool, tenant_id=self.brand_a, tag_slug="mama",
            event_type=members.MENU_CLICK, event_source="menu:mama")
        self.assertEqual(tagged, 1)
        self.assertEqual(await self._slugs_of(mama), ["mama"])
        self.assertEqual(await self._slugs_of(student), [],
                         "按學生鈕的人被貼成媽媽——來源沒有過濾")

    async def test_a_rule_without_event_source_keeps_tagging_everyone_with_that_event(self):
        """不帶 event_source＝舊行為：按過任何一顆的人都算。"""
        await member_tags.create_tag(self.pool, tenant_id=self.brand_a, slug="pressed")
        mama, uid_mama = await self._member(self.brand_a)
        student, uid_student = await self._member(self.brand_a)
        await self._pressed(self.brand_a, uid_mama, "mama")
        await self._pressed(self.brand_a, uid_student, "student")
        self.assertEqual(await member_tags.apply_rule(
            self.pool, tenant_id=self.brand_a, tag_slug="pressed",
            event_type=members.MENU_CLICK), 2)
        self.assertEqual(await self._slugs_of(mama), ["pressed"])
        self.assertEqual(await self._slugs_of(student), ["pressed"])

    async def test_a_rule_with_a_misspelled_tag_is_refused_not_silently_zero(self):
        """安靜地貼 0 個人看起來跟「沒有人符合條件」一模一樣，
        而 slug 打錯字要好幾週後看報表才會被發現。"""
        _, uid = await self._member(self.brand_a)
        await self._said_something(self.brand_a, uid)
        with self.assertRaises(ValueError):
            await member_tags.apply_rule(
                self.pool, tenant_id=self.brand_a, tag_slug="never-created",
                event_type=members.MESSAGE)

    async def test_a_rule_without_a_brand_or_event_is_refused(self):
        await member_tags.create_tag(self.pool, tenant_id=self.brand_a, slug="talked")
        with self.assertRaises(ValueError):
            await member_tags.apply_rule(
                self.pool, tenant_id=0, tag_slug="talked",
                event_type=members.MESSAGE)
        with self.assertRaises(ValueError):
            await member_tags.apply_rule(
                self.pool, tenant_id=self.brand_a, tag_slug="talked", event_type="  ")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
