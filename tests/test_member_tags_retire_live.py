"""標籤改名與停用，對真的 PostgreSQL 跑。

後台原本只能建立標籤，打錯字就只能再建一個。這一刀補上改名與停用，
而兩者各有一條不能破的規則：

    改名只能改 name，**改不到 slug**。自動貼標規則、分眾條件、活動標記
    寫的都是 slug；改了它那些規則會安靜失效——不報錯，只是從此挑不到人。

    停用不是刪除。`member_tag_links`（誰身上有這個標籤）要原封不動，
    因為那些連結是分眾的依據，刪掉的後果是一批人從此收不到該收的活動。

對真資料庫跑是因為兩件事都取決於資料庫行為：`ON DELETE CASCADE` 會不會
連帶清掉連結、以及 `NOT is_system OR $3` 這種條件在 UPDATE 裡是否如預期。
今天已經有三次「我對 SQL 的假設是錯的、假 pool 不會告訴我」。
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


class TagRetireTests(IsolatedSchemaTestCase):
    WHAT = "標籤改名與停用"
    PREFIX = "tagret"
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "039-tag-retire.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"tr-{stamp}", f"標籤測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"tr-{stamp}", "標籤測試品牌", sid)
        self.slug = f"vip-{stamp}"
        await member_tags.create_tag(
            self.pool, tenant_id=self.tenant_id, slug=self.slug, name="貴賓")
        self.member_id = await members.ensure_member(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")
        await member_tags.attach(
            self.pool, member_id=self.member_id, tag_slug=self.slug)

    async def _tag(self) -> dict:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT slug, name, is_active, is_system FROM member_tags"
                " WHERE tenant_id=$1 AND slug=$2", self.tenant_id, self.slug)
        return dict(row) if row else {}

    async def _link_count(self) -> int:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT count(*) FROM member_tag_links l"
                " JOIN member_tags t ON t.id = l.tag_id"
                " WHERE t.tenant_id=$1 AND t.slug=$2", self.tenant_id, self.slug)

    # ------------------------------------------------------------- 改名
    async def test_renaming_changes_the_display_name(self):
        self.assertTrue(await member_tags.rename_tag(
            self.pool, tenant_id=self.tenant_id, slug=self.slug, name="VIP 客戶"))
        self.assertEqual((await self._tag())["name"], "VIP 客戶")

    async def test_renaming_never_touches_the_slug(self):
        """slug 是自動貼標規則與分眾條件綁定的東西。改了它，那些規則不會報錯，
        只會從此挑不到人——而那要等到「這檔活動怎麼一個人都沒發」才有人發現。"""
        await member_tags.rename_tag(
            self.pool, tenant_id=self.tenant_id, slug=self.slug, name="VIP 客戶")
        self.assertEqual((await self._tag())["slug"], self.slug)

    async def test_renaming_keeps_everyone_who_already_has_the_tag(self):
        await member_tags.rename_tag(
            self.pool, tenant_id=self.tenant_id, slug=self.slug, name="VIP 客戶")
        self.assertEqual(await self._link_count(), 1)

    async def test_an_empty_name_is_refused(self):
        # 清單上認不出來的標籤等於不存在。
        with self.assertRaises(ValueError):
            await member_tags.rename_tag(
                self.pool, tenant_id=self.tenant_id, slug=self.slug, name="   ")

    async def test_renaming_another_brands_tag_does_nothing(self):
        """品牌牆寫在 SQL 裡。A 品牌的 vip 與 B 品牌的 vip 是兩個不相干的標籤。"""
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"tr2-{stamp}", f"隔壁服務 {stamp}")
            other = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"tr2-{stamp}", "隔壁品牌", sid)
        changed = await member_tags.rename_tag(
            self.pool, tenant_id=other, slug=self.slug, name="被改到了")
        self.assertFalse(changed, "用別的品牌 id 改到了我們的標籤")
        self.assertEqual((await self._tag())["name"], "貴賓")

    # ------------------------------------------------------------- 停用
    async def test_retiring_keeps_the_links_intact(self):
        """這是整個檔案最重要的一條。停用若真的刪掉連結，
        一批人會從此收不到他們該收的活動，而且沒有任何跡象。"""
        self.assertTrue(await member_tags.set_tag_active(
            self.pool, tenant_id=self.tenant_id, slug=self.slug, active=False))
        self.assertFalse((await self._tag())["is_active"])
        self.assertEqual(await self._link_count(), 1, "停用把「誰有這個標籤」刪掉了")

    async def test_a_retired_tag_can_be_brought_back(self):
        await member_tags.set_tag_active(
            self.pool, tenant_id=self.tenant_id, slug=self.slug, active=False)
        await member_tags.set_tag_active(
            self.pool, tenant_id=self.tenant_id, slug=self.slug, active=True)
        self.assertTrue((await self._tag())["is_active"])

    async def test_a_system_tag_cannot_be_retired(self):
        """`is_system` 講的正是「誰有權動它」（sql/024 的註解）。"""
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE member_tags SET is_system=TRUE WHERE tenant_id=$1 AND slug=$2",
                self.tenant_id, self.slug)
        changed = await member_tags.set_tag_active(
            self.pool, tenant_id=self.tenant_id, slug=self.slug, active=False)
        self.assertFalse(changed, "系統標籤被停用了")
        self.assertTrue((await self._tag())["is_active"])

    async def test_a_system_tag_can_still_be_restored(self):
        """恢復永遠允許：若哪天有人用別的方式把系統標籤停掉了，
        要有辦法救回來，而不是連救都救不了。"""
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE member_tags SET is_system=TRUE, is_active=FALSE"
                " WHERE tenant_id=$1 AND slug=$2", self.tenant_id, self.slug)
        self.assertTrue(await member_tags.set_tag_active(
            self.pool, tenant_id=self.tenant_id, slug=self.slug, active=True))
        self.assertTrue((await self._tag())["is_active"])

    async def test_retiring_another_brands_tag_does_nothing(self):
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"tr3-{stamp}", f"隔壁服務 {stamp}")
            other = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"tr3-{stamp}", "隔壁品牌", sid)
        changed = await member_tags.set_tag_active(
            self.pool, tenant_id=other, slug=self.slug, active=False)
        self.assertFalse(changed)
        self.assertTrue((await self._tag())["is_active"])

    # -------------------------------------------------- 停用之後仍然可用
    async def test_a_retired_tag_still_matches_in_segments(self):
        """停用只影響「後台挑得到它」，不影響既有分眾條件。

        如果停用讓分眾也失效，那它就不是停用而是半個刪除——
        一檔正在跑的活動會在有人按下停用的那一刻安靜地少掉一批收件人。
        """
        from app import segments
        rows = await segments.members_in(
            self.pool, segments.Criteria(tenant_id=self.tenant_id, has_tag=self.slug))
        before = {r["id"] for r in rows}
        await member_tags.set_tag_active(
            self.pool, tenant_id=self.tenant_id, slug=self.slug, active=False)
        rows = await segments.members_in(
            self.pool, segments.Criteria(tenant_id=self.tenant_id, has_tag=self.slug))
        self.assertEqual({r["id"] for r in rows}, before,
                         "停用之後，既有分眾條件挑到的人變了")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
