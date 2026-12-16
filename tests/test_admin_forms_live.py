"""表單後台那幾句 SQL，拿真的 PostgreSQL 跑一次。

`tests/test_admin_forms.py` 用假 pool 測行為，測得很細，但那種測試對
**SQL 本身合不合法**完全沒有意見——字串送進假 pool 就是一個字串。
交付這一支的人自己標了這個紅字，說最可能出事的是 `_SET_STATUS` 的
`$2 <> 'open'`（asyncpg 的參數型別推導在同一個參數既比大小又當賦值時
會不會推不出來）。這個檔案就是去問資料庫那個問題。

所以這裡刻意只測「資料庫怎麼回應」，不重測畫面與權限——那些那邊已經有了，
重複一次只是讓兩個檔案一起壞。
"""
import pathlib
import sys
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import admin_forms, forms, member_tags, members  # noqa: E402


class FormsAdminSqlTests(IsolatedSchemaTestCase):
    WHAT = "表單後台 SQL 對真資料庫"
    PREFIX = "formsql"
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "027-forms.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"fs-{stamp}", f"表單 SQL 服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"fs-{stamp}", "表單 SQL 品牌", sid)
        self.form_id = await forms.create_form(
            self.pool, tenant_id=self.tenant_id, slug=f"signup-{stamp}",
            title="秋季體驗會", kind="signup")

    async def _status(self) -> str:
        async with self.pool.acquire() as conn:
            return await conn.fetchval("SELECT status FROM forms WHERE id=$1", self.form_id)

    async def _question_count(self) -> int:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT count(*) FROM form_questions WHERE form_id=$1", self.form_id)

    async def _add_question(self) -> int:
        return await forms.add_question(
            self.pool, form_id=self.form_id, prompt="要參加哪一場？",
            kind="single", options=["上午場", "下午場"])

    async def _open_and_answer(self) -> int:
        """開放收件、收一份回覆，回傳題目 id。

        要先開放才收得了回覆——這正是引擎該有的行為（草稿狀態的表單
        本來就不該收得到答案），所以測試遷就它，不是它遷就測試。
        """
        question_id = await self._add_question()
        async with self.pool.acquire() as conn:
            await conn.execute(admin_forms._SET_STATUS, self.form_id, "open")
        member_id = await members.ensure_member(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")
        await forms.submit(self.pool, form_id=self.form_id, member_id=member_id,
                           answers={str(question_id): "上午場"})
        return question_id

    # ---------------------------------------------------- $2 <> 'open'
    async def test_the_status_statement_runs_at_all(self):
        """這一條就是那個紅字：同一個參數既拿來比較又拿來賦值，
        asyncpg 推不出型別的話會直接拋錯，而假 pool 永遠不會告訴你。"""
        await self._add_question()
        async with self.pool.acquire() as conn:
            result = await conn.execute(admin_forms._SET_STATUS, self.form_id, "open")
        self.assertTrue(str(result).endswith(" 1"), f"更新沒有影響任何列：{result}")
        self.assertEqual(await self._status(), "open")

    async def test_an_empty_form_cannot_be_opened(self):
        """0 題的表單開放收件＝顧客點進去看到一片空白，然後就走了。"""
        async with self.pool.acquire() as conn:
            result = await conn.execute(admin_forms._SET_STATUS, self.form_id, "open")
        self.assertTrue(str(result).endswith(" 0"), "沒有題目卻開得起來")
        self.assertNotEqual(await self._status(), "open")

    async def test_closing_always_works_even_with_no_questions(self):
        """關閉是止血動作，任何狀態下都必須做得到——
        `$2 <> 'open'` 那半句就是為了這件事。"""
        async with self.pool.acquire() as conn:
            result = await conn.execute(admin_forms._SET_STATUS, self.form_id, "closed")
        self.assertTrue(str(result).endswith(" 1"), "關不掉的表單是止不了血的表單")
        self.assertEqual(await self._status(), "closed")

    # ------------------------------------------- NOT EXISTS 那兩句
    async def test_a_question_can_be_deleted_while_nobody_has_answered(self):
        question_id = await self._add_question()
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                admin_forms._DELETE_QUESTION, question_id, self.form_id)
        self.assertTrue(str(result).endswith(" 1"))
        self.assertEqual(await self._question_count(), 0)

    async def test_a_question_survives_once_someone_has_answered(self):
        """這是整個模組的保護：答案的題號永遠要指向當初問他的那一道題。

        刪掉題目不會讓誰看到錯誤——`forms.results` 對孤兒答案是靜靜跳過，
        所以統計只是「少一點」，沒有人會發現。安靜的錯比壞掉更危險。
        """
        question_id = await self._open_and_answer()

        async with self.pool.acquire() as conn:
            result = await conn.execute(
                admin_forms._DELETE_QUESTION, question_id, self.form_id)
        self.assertTrue(str(result).endswith(" 0"), "有人填過了，題目卻被刪掉")
        self.assertEqual(await self._question_count(), 1)

    async def test_a_form_with_answers_cannot_be_deleted(self):
        await self._open_and_answer()

        async with self.pool.acquire() as conn:
            result = await conn.execute(admin_forms._DELETE_FORM, self.form_id)
        self.assertTrue(str(result).endswith(" 0"), "有回覆的表單被整份刪掉了")

    async def test_an_untouched_form_can_be_deleted(self):
        # 反面也要測：如果 NOT EXISTS 寫錯成永遠成立，上面幾條會全綠而這條會紅。
        async with self.pool.acquire() as conn:
            result = await conn.execute(admin_forms._DELETE_FORM, self.form_id)
        self.assertTrue(str(result).endswith(" 1"), "沒人填過的表單也刪不掉")

    # ------------------------------------------------------- 品牌牆
    async def test_the_tenant_lookup_returns_the_owning_brand(self):
        async with self.pool.acquire() as conn:
            owner = await conn.fetchval(
                "SELECT tenant_id FROM forms WHERE id=$1", self.form_id)
        self.assertEqual(owner, self.tenant_id)

    async def test_creating_a_tag_through_the_shared_module_works_on_real_sql(self):
        """標籤是走 member_tags 的既有函式，這裡只確認它在真 SQL 下真的建得起來——
        後台建了標籤卻在分眾裡看不到，是最難查的那種壞法。"""
        slug = f"vip-{uuid.uuid4().hex[:6]}"
        tag_id = await member_tags.create_tag(
            self.pool, tenant_id=self.tenant_id, slug=slug, name="貴賓")
        self.assertIsNotNone(tag_id)
        async with self.pool.acquire() as conn:
            found = await conn.fetchval(
                "SELECT slug FROM member_tags WHERE tenant_id=$1 AND slug=$2",
                self.tenant_id, slug)
        self.assertEqual(found, slug)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
