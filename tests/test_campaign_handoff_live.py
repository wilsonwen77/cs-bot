"""把中獎名單與生日名單交到發送路徑上，對真的 PostgreSQL 跑。

在這之前，通知中獎者唯一的辦法是人工把名單抄過去——而抄錯一個人是不可逆的。

這個檔案要驗的核心是**兩份名單需要兩個不同的正解**，理由不同：

    中獎者是隨機抽出來的特定幾個人，沒有任何條件能重現他們，所以走貼標，
    讓名單變成一個條件。
    生日是最適合用條件表達的東西（「今天生日的人」每年都成立），
    用標籤的話一年會長出 365 個垃圾標籤，而且明年全錯。

第二個核心是**這裡不送任何訊息**：兩支都只建草稿，三道鎖原封不動。
"""
import datetime as _dt
import pathlib
import sys
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import (broadcast, campaign_handoff, forms, line_messages,  # noqa: E402
                 lottery, member_tags, members, segments)

MESSAGES = line_messages.as_request(line_messages.text_message("恭喜中獎"))


class HandoffTests(IsolatedSchemaTestCase):
    WHAT = "中獎與生日名單交給群發"
    PREFIX = "handoff"
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "027-forms.sql",
                        "030-broadcast-campaigns.sql", "035-lottery.sql",
                        "036-member-birthday.sql", "039-tag-retire.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"ho-{self.stamp}", f"交接測試服務 {self.stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"ho-{self.stamp}", "交接測試品牌", sid)

        self.uids = [f"U{uuid.uuid4().hex}" for _ in range(4)]
        self.member_ids = []
        for uid in self.uids:
            self.member_ids.append(await members.ensure_member(
                self.pool, tenant_id=self.tenant_id, channel="line",
                external_user_id=uid))

    # ------------------------------------------------------ 抽獎那一半
    async def _drawn_lottery(self, winner_count=2) -> int:
        form_id = await forms.create_form(
            self.pool, tenant_id=self.tenant_id, slug=f"entry-{self.stamp}",
            title="抽獎報名", kind="signup")
        question_id = await forms.add_question(
            self.pool, form_id=form_id, kind="text", prompt="想要什麼獎品")
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE forms SET status='open' WHERE id=$1", form_id)

        lottery_id = await lottery.create_lottery(
            self.pool, tenant_id=self.tenant_id, slug=f"autumn-{self.stamp}",
            name="秋季抽獎", prize="保養組", winner_count=winner_count,
            entry_form_id=form_id, created_by="tester")
        # 報名走 lottery.enter 而不是直接 forms.submit：抽獎本身的期間
        # 要獨立檢查一次（同一份報名表可以是兩場抽獎的來源），所以
        # 繞過它去寫表單，測到的就不是顧客真正走的那條路。
        await lottery.open_entries(self.pool, lottery_id)
        for member_id in self.member_ids:
            await lottery.enter(self.pool, lottery_id=lottery_id,
                                member_id=member_id,
                                answers={str(question_id): "都好"})
        await lottery.close_entries(self.pool, lottery_id)
        await lottery.draw(self.pool, lottery_id, apply=True, drawn_by="tester")
        return lottery_id

    async def test_winners_get_a_tag_naming_their_own_lottery(self):
        """一場抽獎一個標籤。共用一個「中獎者」標籤的話，第二場會把第一場的
        中獎者一起撈進來——而那正是「只發給這次中獎的人」最需要避免的事。"""
        lottery_id = await self._drawn_lottery()
        result = await campaign_handoff.tag_winners(self.pool, lottery_id)
        self.assertIn(self.stamp, result["tag_slug"])
        self.assertEqual(result["tagged"], 2)

        tagged = await segments.members_in(
            self.pool, segments.Criteria(tenant_id=self.tenant_id,
                                         has_tag=result["tag_slug"]))
        self.assertEqual(len(tagged), 2)

    async def test_tagging_twice_does_not_double_anything(self):
        """「我剛剛是不是已經按過了」一定會發生。"""
        lottery_id = await self._drawn_lottery()
        first = await campaign_handoff.tag_winners(self.pool, lottery_id)
        await campaign_handoff.tag_winners(self.pool, lottery_id)
        tagged = await segments.members_in(
            self.pool, segments.Criteria(tenant_id=self.tenant_id,
                                         has_tag=first["tag_slug"]))
        self.assertEqual(len(tagged), 2)

    async def test_a_blocked_winner_is_not_put_on_the_notify_list(self):
        """他收不到訊息，貼了只會讓「這場有幾個人要通知」永遠偏高，
        而偏高的數字沒有人查得出原因。中獎紀錄仍然留著——中獎是事實。"""
        lottery_id = await self._drawn_lottery(winner_count=4)
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE members SET is_blocked=TRUE WHERE id=$1", self.member_ids[0])
        result = await campaign_handoff.tag_winners(self.pool, lottery_id)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(result["tagged"], 3)

        outcome = await lottery.result(self.pool, lottery_id)
        self.assertEqual(len(outcome["winners"]), 4, "封鎖讓中獎紀錄消失了")

    async def test_an_undrawn_lottery_is_refused_with_a_reason(self):
        form_id = await forms.create_form(
            self.pool, tenant_id=self.tenant_id, slug=f"e2-{self.stamp}",
            title="報名", kind="signup")
        lottery_id = await lottery.create_lottery(
            self.pool, tenant_id=self.tenant_id, slug=f"later-{self.stamp}",
            name="還沒抽", prize="獎品", winner_count=1,
            entry_form_id=form_id, created_by="tester")
        with self.assertRaises(lottery.LotteryError) as caught:
            await campaign_handoff.tag_winners(self.pool, lottery_id)
        self.assertIn("還沒有開獎", str(caught.exception))

    async def test_the_winner_campaign_resolves_to_exactly_the_winners(self):
        """這一條證明整條路是通的：貼標 → 條件 → 分眾算出的人 ＝ 中獎者。"""
        lottery_id = await self._drawn_lottery()
        handoff = await campaign_handoff.campaign_for_winners(
            self.pool, lottery_id, messages=MESSAGES, created_by="tester")

        recipients = await broadcast.recipients_for(self.pool, handoff["campaign_id"])
        outcome = await lottery.result(self.pool, lottery_id)
        self.assertEqual({r["id"] for r in recipients},
                         {w["member_id"] for w in outcome["winners"]})

    async def test_the_campaign_is_only_a_draft(self):
        """這裡不送訊息。草稿要走完既有的三道鎖才送得出去，
        而 團隊 保留了第一則真實推播的收件人指定權。"""
        lottery_id = await self._drawn_lottery()
        handoff = await campaign_handoff.campaign_for_winners(
            self.pool, lottery_id, messages=MESSAGES, created_by="tester")
        preview = await broadcast.preview_campaign(self.pool, handoff["campaign_id"])
        self.assertEqual(preview["status"], broadcast.DRAFT)

    async def test_two_lotteries_do_not_contaminate_each_other(self):
        first = await self._drawn_lottery()
        self.stamp = uuid.uuid4().hex[:8]          # 第二場用不同的 slug
        second = await self._drawn_lottery()
        a = await campaign_handoff.campaign_for_winners(
            self.pool, first, messages=MESSAGES, created_by="tester")
        b = await campaign_handoff.campaign_for_winners(
            self.pool, second, messages=MESSAGES, created_by="tester")
        self.assertNotEqual(a["tag_slug"], b["tag_slug"])

    # ------------------------------------------------------ 生日那一半
    async def test_a_birthday_campaign_finds_people_by_date_not_by_tag(self):
        """生日走條件，所以不會在資料庫裡留下任何標籤。"""
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE members SET birth_month=3, birth_day=15 WHERE id = ANY($1::bigint[])",
                self.member_ids[:2])
            before = await conn.fetchval("SELECT count(*) FROM member_tags")

        campaign_id = await campaign_handoff.campaign_for_birthdays(
            self.pool, tenant_id=self.tenant_id, on=_dt.date(2026, 3, 15),
            messages=MESSAGES, created_by="tester")

        recipients = await broadcast.recipients_for(self.pool, campaign_id)
        self.assertEqual({r["id"] for r in recipients}, set(self.member_ids[:2]))
        async with self.pool.acquire() as conn:
            after = await conn.fetchval("SELECT count(*) FROM member_tags")
        self.assertEqual(before, after, "生日走條件卻長出了標籤")

    async def test_the_birthday_criteria_survives_into_next_year(self):
        """條件存的是月與日，所以同一份活動明年挑到的仍然是那一天生日的人。

        用標籤做的話，明年那批標籤全錯——這就是兩份名單走不同路的理由。
        """
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE members SET birth_month=3, birth_day=15 WHERE id=$1",
                self.member_ids[0])
        campaign_id = await campaign_handoff.campaign_for_birthdays(
            self.pool, tenant_id=self.tenant_id, on=_dt.date(2026, 3, 15),
            messages=MESSAGES, created_by="tester")

        # 換一個人生日在同一天——活動的條件沒有改，但他也應該進得來。
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE members SET birth_month=3, birth_day=15 WHERE id=$1",
                self.member_ids[1])
        recipients = await broadcast.recipients_for(self.pool, campaign_id)
        self.assertEqual(len(recipients), 2,
                         "條件是死的名單而不是活的條件——後來符合的人進不來")

    async def test_someone_born_on_another_day_is_not_included(self):
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE members SET birth_month=3, birth_day=15 WHERE id=$1",
                self.member_ids[0])
            await conn.execute(
                "UPDATE members SET birth_month=3, birth_day=16 WHERE id=$1",
                self.member_ids[1])
        campaign_id = await campaign_handoff.campaign_for_birthdays(
            self.pool, tenant_id=self.tenant_id, on=_dt.date(2026, 3, 15),
            messages=MESSAGES, created_by="tester")
        recipients = await broadcast.recipients_for(self.pool, campaign_id)
        self.assertEqual({r["id"] for r in recipients}, {self.member_ids[0]})

    async def test_a_birthday_campaign_is_also_only_a_draft(self):
        campaign_id = await campaign_handoff.campaign_for_birthdays(
            self.pool, tenant_id=self.tenant_id, on=_dt.date(2026, 3, 15),
            messages=MESSAGES, created_by="tester")
        preview = await broadcast.preview_campaign(self.pool, campaign_id)
        self.assertEqual(preview["status"], broadcast.DRAFT)

    async def test_another_brands_birthday_people_are_not_included(self):
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"ho2-{stamp}", f"隔壁服務 {stamp}")
            other = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"ho2-{stamp}", "隔壁品牌", sid)
        stranger = await members.ensure_member(
            self.pool, tenant_id=other, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE members SET birth_month=3, birth_day=15 WHERE id = ANY($1::bigint[])",
                [self.member_ids[0], stranger])

        campaign_id = await campaign_handoff.campaign_for_birthdays(
            self.pool, tenant_id=self.tenant_id, on=_dt.date(2026, 3, 15),
            messages=MESSAGES, created_by="tester")
        recipients = await broadcast.recipients_for(self.pool, campaign_id)
        self.assertEqual({r["id"] for r in recipients}, {self.member_ids[0]})


class BirthdayCriteriaTests(unittest.TestCase):
    """半個生日是最容易寫出來、也最不會報錯的那種錯。"""

    def test_month_without_day_is_refused(self):
        with self.assertRaises(segments.SegmentError) as caught:
            segments.Criteria(tenant_id=1, birth_month=3).validate()
        self.assertIn("一起給", str(caught.exception))

    def test_day_without_month_is_refused(self):
        with self.assertRaises(segments.SegmentError):
            segments.Criteria(tenant_id=1, birth_day=15).validate()

    def test_an_impossible_month_is_refused(self):
        with self.assertRaises(segments.SegmentError):
            segments.Criteria(tenant_id=1, birth_month=13, birth_day=1).validate()

    def test_neither_is_fine(self):
        segments.Criteria(tenant_id=1).validate()


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
