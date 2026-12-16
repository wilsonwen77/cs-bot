"""生日祝福：同一年只祝一次。

交付生日模組的人標了這個殘留：`plan_greetings` 每天叫都會回同一批人，
同一天重跑兩次就會產生兩份名單。排程接上去之前這是個真問題——
被祝兩次生日快樂比沒被祝更奇怪，它看起來就是系統壞了。

去重讀的是既有的事件流，不是一張新表。理由寫在 `app/birthdays.py` 的
`_GREETED_THIS_YEAR` 上面：送出那一刻群發本來就會寫一筆 push 事件，
多開一張表等於「有沒有祝過」變成兩個地方各說一次，而它們一定會分岔。

所以這個檔案要驗的是兩件事：
    祝過的人不會再出現在名單上。
    **而且那個判斷真的來自事件流**——不是因為別的條件恰好把他濾掉了。
"""
import pathlib
import sys
import unittest
import uuid
from datetime import date, datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import birthdays, members  # noqa: E402


class BirthdayDedupTests(IsolatedSchemaTestCase):
    WHAT = "生日祝福同年去重"
    PREFIX = "bday"
    EXTRA_MIGRATIONS = ("036-member-birthday.sql",)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"bd-{stamp}", f"生日測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"bd-{stamp}", "生日測試品牌", sid)

        self.today = date(2026, 3, 15)
        self.uids = [f"U{uuid.uuid4().hex}" for _ in range(2)]
        self.member_ids = []
        for uid in self.uids:
            member_id = await members.ensure_member(
                self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=uid)
            self.member_ids.append(member_id)
            async with self.pool.acquire() as conn:
                await conn.execute(
                    "UPDATE members SET birth_month=$2, birth_day=$3 WHERE id=$1",
                    member_id, self.today.month, self.today.day)

    async def _plan(self, on: date | None = None) -> birthdays.GreetingPlan:
        return await birthdays.plan_greetings(
            self.pool, tenant_id=self.tenant_id, on=on or self.today)

    async def _mark_greeted(self, member_id: int, *, year: int, when=None) -> None:
        """模擬群發送出：寫一筆帶生日來源的 push 事件。

        刻意走 members.record_event 而不是自己 INSERT——去重要抓得到的是
        「群發真的送出時寫下的那種事件」，自己拼一筆可能長得不一樣。
        """
        await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=self.uids[self.member_ids.index(member_id)],
            event_type=members.PUSH, source=birthdays.greeting_source(year),
            occurred_at=when or datetime(year, 3, 15, 10, 0, tzinfo=timezone.utc))

    # ------------------------------------------------------------ 基本
    async def test_everyone_shows_up_before_anyone_is_greeted(self):
        plan = await self._plan()
        self.assertEqual(plan.planned, 2)
        self.assertEqual(plan.already_greeted, 0)

    async def test_someone_greeted_this_year_drops_off_the_list(self):
        await self._mark_greeted(self.member_ids[0], year=2026)
        plan = await self._plan()
        self.assertEqual(plan.planned, 1)
        self.assertEqual(plan.already_greeted, 1)
        self.assertNotIn(self.member_ids[0],
                         [p["member_id"] for p in plan.recipients])

    async def test_running_the_planner_twice_does_not_change_anything(self):
        """產名單本身不該有副作用——只有真的送出去才算祝過。"""
        first = await self._plan()
        second = await self._plan()
        self.assertEqual(first.planned, second.planned)
        self.assertEqual(second.already_greeted, 0)

    # ------------------------------------------------- 年份是對的那一個
    async def test_last_years_greeting_does_not_block_this_year(self):
        """一個人一年有一次生日。去年祝過就不祝了的話，這個功能只會運作一次。"""
        await self._mark_greeted(self.member_ids[0], year=2025)
        plan = await self._plan()
        self.assertEqual(plan.planned, 2, "去年的祝福把今年擋掉了")

    async def test_an_ordinary_push_does_not_count_as_a_birthday_greeting(self):
        """群發活動也會寫 push 事件。那些不是生日祝福——
        少了來源比對，收過任何一則活動訊息的人就再也收不到生日祝福。"""
        await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=self.uids[0], event_type=members.PUSH,
            source="campaign:99",
            occurred_at=datetime(2026, 1, 5, tzinfo=timezone.utc))
        plan = await self._plan()
        self.assertEqual(plan.planned, 2, "一般群發被誤判成生日祝福")

    async def test_an_inbound_message_does_not_count_either(self):
        # 顧客自己講話是 MESSAGE 不是 PUSH。事件型別比對錯的話，
        # 愛聊天的顧客會永遠收不到生日祝福。
        await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=self.uids[0], event_type=members.MESSAGE,
            source=birthdays.greeting_source(2026),
            occurred_at=datetime(2026, 2, 1, tzinfo=timezone.utc))
        plan = await self._plan()
        self.assertEqual(plan.planned, 2)

    # ------------------------------------------------------------ 品牌牆
    async def test_another_brands_greeting_does_not_count(self):
        """同一個 LINE 使用者可能同時是兩個品牌的會員（sql/026）。
        A 品牌祝過，不代表 B 品牌祝過。"""
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"bd2-{stamp}", f"隔壁服務 {stamp}")
            other_tenant = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"bd2-{stamp}", "隔壁品牌", sid)
        other_member = await members.ensure_member(
            self.pool, tenant_id=other_tenant, channel="line",
            external_user_id=self.uids[0])
        await members.record_event(
            self.pool, tenant_id=other_tenant, channel="line",
            external_user_id=self.uids[0], event_type=members.PUSH,
            source=birthdays.greeting_source(2026),
            occurred_at=datetime(2026, 3, 15, tzinfo=timezone.utc))

        plan = await self._plan()
        self.assertEqual(plan.planned, 2, "隔壁品牌祝過就把我們這邊擋掉了")
        self.assertIsNotNone(other_member)

    # --------------------------------------------------- 2/29 那個邊界
    async def test_a_leap_day_person_is_greeted_once_in_a_common_year(self):
        """2/29 出生的人在平年被併到 2/28。少了去重，那一天跑兩次就是兩則——
        而這正是最容易重複的那一天。"""
        leap_uid = f"U{uuid.uuid4().hex}"
        leap_member = await members.ensure_member(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=leap_uid)
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE members SET birth_month=2, birth_day=29 WHERE id=$1", leap_member)

        feb28 = date(2026, 2, 28)
        first = await birthdays.plan_greetings(
            self.pool, tenant_id=self.tenant_id, on=feb28)
        self.assertIn(leap_member, [p["member_id"] for p in first.recipients])

        await members.record_event(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=leap_uid, event_type=members.PUSH,
            source=birthdays.greeting_source(2026),
            occurred_at=datetime(2026, 2, 28, 9, 0, tzinfo=timezone.utc))
        second = await birthdays.plan_greetings(
            self.pool, tenant_id=self.tenant_id, on=feb28)
        self.assertNotIn(leap_member, [p["member_id"] for p in second.recipients])


class SourceMarkerTests(unittest.TestCase):
    def test_the_marker_used_for_sending_is_the_one_dedup_looks_for(self):
        """送出時帶的字首與去重查的字首必須是同一個。

        兩處各寫一次字串的話，改了一邊就會變成「永遠祝不到」或「每天都祝」，
        而兩種都要等到明年才有人發現。
        """
        self.assertTrue(
            birthdays.greeting_source(2026).startswith(
                birthdays.GREETING_SOURCE_PREFIX))
        self.assertIn("2026", birthdays.greeting_source(2026))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
