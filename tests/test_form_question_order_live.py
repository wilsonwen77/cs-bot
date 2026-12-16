"""調整題目順序，對真的 PostgreSQL 跑。

題目順序會影響回答品質：先問「你最在意什麼」再問「要不要留電話」，
跟反過來問，留資率差很多。但加題只能往後接，所以「我漏問了一題、
它應該在第二題」以前只能整份重建，而重建會失去已經收到的回覆。

這個檔案要對真資料庫跑，理由只有一個：**交換兩個位置靠的是資料庫的行為，
不是我們的程式。** `form_questions` 有 `UNIQUE (form_id, position)`，
把 A 改成 B 的位置那一瞬間就撞上了。

第一版寫成一句 `UPDATE ... SET position = CASE id WHEN ... END`，理由是
「PostgreSQL 對單一 UPDATE 語句內的唯一約束在語句結束後才檢查」。
**這個檔案存在的價值就是它當場否證了那句話**——跑起來直接拿到
`duplicate key value violates unique constraint`。非 deferrable 的唯一約束
是逐列即時檢查的，同一句 UPDATE 也不例外。

所以現在是三步 ＋ 交易：自己先挪到負數（位置都是正的，不可能撞）讓出格子，
鄰居搬進來，自己再搬到鄰居的格子。

留下這段記錄是因為那個錯誤假設寫得很有自信，而假 pool 會讓它一路過關到
正式環境——那時候壞的是「客服調一次題目順序，表單就存不動了」。
"""
import pathlib
import sys
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import admin_forms, forms, members  # noqa: E402


class QuestionOrderTests(IsolatedSchemaTestCase):
    WHAT = "表單題目換位置"
    PREFIX = "qorder"
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "027-forms.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"qo-{stamp}", f"順序測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"qo-{stamp}", "順序測試品牌", sid)
        self.form_id = await forms.create_form(
            self.pool, tenant_id=self.tenant_id, slug=f"survey-{stamp}",
            title="使用感受", kind="survey")
        self.q1 = await forms.add_question(
            self.pool, form_id=self.form_id, kind="text", prompt="第一題")
        self.q2 = await forms.add_question(
            self.pool, form_id=self.form_id, kind="text", prompt="第二題")
        self.q3 = await forms.add_question(
            self.pool, form_id=self.form_id, kind="text", prompt="第三題")

    async def _order(self) -> list[str]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT prompt FROM form_questions WHERE form_id=$1 ORDER BY position",
                self.form_id)
        return [r["prompt"] for r in rows]

    async def _swap_with_neighbour(self, question_id: int, up: bool) -> bool:
        """跑一次後台那組 SQL。回傳有沒有鄰居可以換。"""
        async with self.pool.acquire() as conn:
            mine = await conn.fetchrow(
                admin_forms._ONE_QUESTION, question_id, self.form_id)
            neighbour = await conn.fetchrow(
                admin_forms._NEIGHBOUR, self.form_id, mine["position"], up)
            if neighbour is None:
                return False
            async with conn.transaction():
                await conn.execute(admin_forms._LIFT_ASIDE, question_id, self.form_id)
                await conn.execute(admin_forms._PLACE_AT, neighbour["id"],
                                   self.form_id, mine["position"])
                await conn.execute(admin_forms._PLACE_AT, question_id,
                                   self.form_id, neighbour["position"])
        return True

    # ------------------------------------------- 這一條是整個檔案的理由
    async def test_swapping_two_positions_does_not_hit_the_unique_index(self):
        """`UNIQUE (form_id, position)` 在交換的中途一定會被違反一次。

        第一版用一句 CASE 交換，理由是「PostgreSQL 對單一 UPDATE 語句內的
        唯一約束在語句結束後才檢查」——**這條測試證明那句話是錯的**，
        當場拿到 duplicate key。非 deferrable 的唯一約束是逐列即時檢查的。
        現在改成三步（先挪到負數讓出格子）並包在交易裡。

        這就是這個檔案非得對真資料庫跑的理由：它驗的是資料庫的行為，
        而我對那個行為的假設是錯的，假 pool 會讓我一路錯到正式環境。
        """
        self.assertTrue(await self._swap_with_neighbour(self.q2, up=True))
        self.assertEqual(await self._order(), ["第二題", "第一題", "第三題"])

    async def test_moving_down_works_too(self):
        self.assertTrue(await self._swap_with_neighbour(self.q1, up=False))
        self.assertEqual(await self._order(), ["第二題", "第一題", "第三題"])

    async def test_nothing_happens_at_the_top(self):
        self.assertFalse(await self._swap_with_neighbour(self.q1, up=True))
        self.assertEqual(await self._order(), ["第一題", "第二題", "第三題"])

    async def test_nothing_happens_at_the_bottom(self):
        self.assertFalse(await self._swap_with_neighbour(self.q3, up=False))
        self.assertEqual(await self._order(), ["第一題", "第二題", "第三題"])

    async def test_moving_up_twice_walks_a_question_to_the_front(self):
        # 只做「換一格」而不做拖曳，是靠重複點擊達成長距離移動的。
        # 走不到頭的話，這個功能就只是看起來能用。
        await self._swap_with_neighbour(self.q3, up=True)
        await self._swap_with_neighbour(self.q3, up=True)
        self.assertEqual(await self._order(), ["第三題", "第一題", "第二題"])

    async def test_positions_stay_unique_and_gapless_after_moving(self):
        """換完之後位置還是 1..N 且不重複——否則下一次加題會撞上唯一鍵，
        而那時候沒有人會聯想到是換位置造成的。"""
        await self._swap_with_neighbour(self.q2, up=True)
        async with self.pool.acquire() as conn:
            positions = [r["position"] for r in await conn.fetch(
                "SELECT position FROM form_questions WHERE form_id=$1 ORDER BY position",
                self.form_id)]
        self.assertEqual(positions, sorted(set(positions)))
        self.assertEqual(positions, list(range(min(positions), min(positions) + 3)))

    # --------------------------------------------------------- 已收到回覆
    async def test_a_form_with_answers_can_still_be_reordered(self):
        """刻意與「不准改題目」不同：順序不影響答案對得上哪一題（那是靠 id），
        只影響下一個人看到的排列。改內容會讓舊答案安靜地變成在回答別的問題，
        換位置不會。"""
        async with self.pool.acquire() as conn:
            await conn.execute(admin_forms._SET_STATUS, self.form_id, "open")
        member_id = await members.ensure_member(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")
        await forms.submit(self.pool, form_id=self.form_id, member_id=member_id,
                           answers={str(self.q1): "我的答案"})

        self.assertTrue(await self._swap_with_neighbour(self.q2, up=True))
        async with self.pool.acquire() as conn:
            answers = await conn.fetchval(
                "SELECT answers FROM form_responses WHERE form_id=$1", self.form_id)
        self.assertIn(str(self.q1), str(answers),
                      "換位置之後，答案對到的題目變了")

    # ------------------------------------------------------------- 品牌牆
    async def test_a_question_from_another_form_is_not_found(self):
        """兩句 SQL 都硬含 form_id。少了它，猜編號就能改到別家品牌的表單。"""
        other = await forms.create_form(
            self.pool, tenant_id=self.tenant_id, slug=f"other-{uuid.uuid4().hex[:6]}",
            title="別份表單", kind="survey")
        stranger = await forms.add_question(
            self.pool, form_id=other, kind="text", prompt="別人的題")
        async with self.pool.acquire() as conn:
            found = await conn.fetchrow(
                admin_forms._ONE_QUESTION, stranger, self.form_id)
        self.assertIsNone(found, "用別份表單的題目編號查得到東西")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
