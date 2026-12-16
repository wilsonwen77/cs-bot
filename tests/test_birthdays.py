"""生日祝福的測試：重點在「不多存」與「不亂送」。

這一刀真正的設計決定不是「怎麼找出今天生日的人」——那是一句 WHERE。
真正的決定有兩個，而這份測試主要在驗它們：

    1. 只存月日，不存年。年份會讓「年齡」變成我們持有的個資，
       而生日祝福不需要年齡。所以這裡有一條測試直接去問資料庫
       「members 有沒有任何一欄帶年份」——因為這種決定最容易在
       半年後被一次「順手加個 birth_year」推翻。

    2. 這個模組沒有送出訊息的能力。主動推播在這個專案裡只有一條路
       （broadcast_sender，帶人指定的 allow_list、預設 dry-run），
       多一條就是那三道鎖多一個沒有鎖的後門。

第 2 件事用 ast 驗而不是字串比對：app/birthdays.py 的開頭整段都在講
「為什麼不從這裡送」，字串比對會被那段話騙倒，而且兩個方向都騙——
沒有送出能力時它說有，真的接上送出時那段註解也還在。
ast 只看程式碼，看不到註解與 docstring。
"""
import ast
import datetime as dt
import pathlib
import sys
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import birthdays, forms, members  # noqa: E402

SOURCE = (ROOT / "app" / "birthdays.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def _imported_top_levels(tree) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                names.add(node.module.split(".")[0])
            if node.level:                      # from . import x
                for alias in node.names:
                    names.add(alias.name.split(".")[0])
    return names


class BirthdayRulesTests(unittest.IsolatedAsyncioTestCase):
    """不需要資料庫的部分：月日驗證、閏日規則、以及「送不出去」這件事。"""

    def test_a_day_that_does_not_exist_is_refused_with_a_useful_message(self):
        """錯誤訊息要說出那個月只有幾天。打錯的人多半以為 6/31 存在，
        而「日期不合法」這句話幫不了他找出哪裡錯。"""
        with self.assertRaises(birthdays.BirthdayError) as caught:
            birthdays._check_month_day(6, 31)
        self.assertIn("30", str(caught.exception))
        with self.assertRaises(birthdays.BirthdayError):
            birthdays._check_month_day(2, 30)
        with self.assertRaises(birthdays.BirthdayError):
            birthdays._check_month_day(13, 1)
        with self.assertRaises(birthdays.BirthdayError):
            birthdays._check_month_day("三月", 5)

    def test_the_leap_day_is_a_legal_birthday(self):
        """只存月日的世界裡 2/29 是合法的生日，它只是有些年份不出現。
        擋掉它的話，2/29 出生的人連填都填不進來。"""
        self.assertEqual(birthdays._check_month_day(2, 29), (2, 29))

    def test_leap_day_people_are_greeted_on_the_28th_in_a_common_year(self):
        """2/29 出生的人在平年沒有生日。不併過來的話他們四年才被祝賀一次，
        而那看起來就像我們把他們忘了。"""
        self.assertEqual(birthdays._match_pairs(dt.date(2027, 2, 28)),
                         ((2, 28), (2, 29)))
        # 閏年的 2/28 不該把 2/29 拉過來——他們隔天才生日。
        self.assertEqual(birthdays._match_pairs(dt.date(2028, 2, 28)), ((2, 28),))
        self.assertEqual(birthdays._match_pairs(dt.date(2028, 2, 29)), ((2, 29),))
        self.assertEqual(birthdays._match_pairs(dt.date(2026, 9, 4)), ((9, 4),))

    def test_this_module_has_no_way_to_send_a_message(self):
        """「不送」要是做不到，不是自律。"""
        forbidden = {"broadcast_sender", "broadcast", "journeys", "channels",
                     "http_client", "notify", "httpx", "requests", "urllib"}
        leaked = forbidden & _imported_top_levels(TREE)
        self.assertEqual(leaked, set(),
                         f"app/birthdays.py 匯入了送得出訊息的模組：{sorted(leaked)}")

    async def test_asking_this_module_to_actually_send_is_refused(self):
        """呼叫端遲早會照著群發那一支的形狀寫 apply=True。
        那時他該撞到一句講清楚下一步的話，而不是撞到 TypeError。

        （不需要資料庫：拒絕發生在碰到連線池之前，所以這裡傳 None 進去。）
        """
        with self.assertRaises(birthdays.BirthdayError) as caught:
            await birthdays.plan_greetings(None, tenant_id=1, apply=True)
        self.assertIn("broadcast_sender", str(caught.exception),
                      "拒絕了卻沒告訴人正確的下一步該走哪條路")


class BirthdayStorageTests(IsolatedSchemaTestCase):
    WHAT = "會員生日（只存月日、收集、今天誰生日）"
    PREFIX = "birthday"
    EXTRA_MIGRATIONS = ("027-forms.sql", "036-member-birthday.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.tenant_id = await self._brand("a")
        self.other_tenant_id = await self._brand("b")

    async def _brand(self, tag: str) -> int:
        stamp = f"{tag}-{uuid.uuid4().hex[:8]}"
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"bd-{stamp}", f"生日測試服務 {stamp}")
            return await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"bd-{stamp}", f"生日測試品牌 {stamp}", sid)

    async def _member(self, tenant_id=None, *, month=None, day=None,
                      blocked=False) -> int:
        member_id = await members.ensure_member(
            self.pool, tenant_id=tenant_id or self.tenant_id, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")
        self.assertIsNotNone(member_id, "建會員失敗，後面的斷言都不算數")
        if month is not None:
            await birthdays.set_birthday(self.pool,
                                         tenant_id=tenant_id or self.tenant_id,
                                         member_id=member_id,
                                         month=month, day=day, source="test")
        if blocked:
            async with self.pool.acquire() as conn:
                await conn.execute("UPDATE members SET is_blocked=TRUE WHERE id=$1",
                                   member_id)
        return member_id

    async def _birthday_form(self) -> tuple[int, int, int]:
        """月、日兩題的「完善資料」表單。回傳 (form_id, 月題號, 日題號)。

        為什麼不是一題 date 題：那會把完整生日（含年份）留在
        form_responses.answers 裡，而「members 只存月日」就白做了。
        """
        form_id = await forms.create_form(
            self.pool, tenant_id=self.tenant_id, slug=f"bd-{uuid.uuid4().hex[:6]}",
            title="完善資料", kind=forms.SURVEY, status=forms.OPEN)
        month_q = await forms.add_question(
            self.pool, form_id=form_id, kind=forms.SINGLE, prompt="生日月份",
            options=[str(m) for m in range(1, 13)])
        day_q = await forms.add_question(
            self.pool, form_id=form_id, kind=forms.SINGLE, prompt="生日日期",
            options=[str(d) for d in range(1, 32)])
        return form_id, month_q, day_q

    # ---------------------------------------------------- 只存月日這件事

    async def test_members_never_grows_a_column_that_holds_a_year(self):
        """這一條擋的是半年後那一次「順手加個 birth_year」。

        只存月日的四個理由寫在 sql/036 開頭，但寫在註解裡的決定守不住自己——
        加一欄的人不會先去讀那份註解，他只會看到這條測試紅掉，
        然後被迫回去讀那四個理由再決定。這正是我們要的。
        """
        async with self.pool.acquire() as conn:
            columns = {r["column_name"] for r in await conn.fetch(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_schema=$1 AND table_name='members'", self.schema)}
        with_year = sorted(c for c in columns if "year" in c or "birth_date" in c)
        self.assertEqual(with_year, [],
                         f"members 多了帶年份的生日欄位：{with_year}。"
                         "年份會讓年齡變成我們持有的個資，理由見 sql/036 開頭。")
        self.assertIn("birth_month", columns)
        self.assertIn("birth_day", columns)

    async def test_a_birthday_survives_a_round_trip_with_its_source(self):
        """「這個日期是誰填的」之後一定會被問，尤其在祝錯人之後。"""
        member_id = await self._member()
        self.assertTrue(await birthdays.set_birthday(
            self.pool, tenant_id=self.tenant_id, member_id=member_id,
            month=3, day=5, source="agent:wilson"))
        stored = await birthdays.birthday_of(self.pool, member_id,
                                             tenant_id=self.tenant_id)
        self.assertEqual((stored["birth_month"], stored["birth_day"]), (3, 5))
        self.assertEqual(stored["birthday_source"], "agent:wilson")
        self.assertIsNotNone(stored["birthday_updated_at"])

    async def test_clearing_a_birthday_clears_the_source_too(self):
        """顧客要求刪除時，留下一個「來源是表單」的孤兒欄位仍然是個資。"""
        member_id = await self._member(month=3, day=5)
        await birthdays.set_birthday(self.pool, tenant_id=self.tenant_id,
                                     member_id=member_id, month=None, day=None)
        self.assertIsNone(await birthdays.birthday_of(self.pool, member_id,
                                                      tenant_id=self.tenant_id))
        async with self.pool.acquire() as conn:
            source = await conn.fetchval(
                "SELECT birthday_source FROM members WHERE id=$1", member_id)
        self.assertIsNone(source)

    async def test_half_a_birthday_is_refused(self):
        """只有月沒有日的「生日」祝不了人，但存進去之後在報表上看起來像已收集。"""
        member_id = await self._member()
        with self.assertRaises(birthdays.BirthdayError):
            await birthdays.set_birthday(self.pool, tenant_id=self.tenant_id,
                                         member_id=member_id, month=3, day=None)

    # ------------------------------------------------------- 品牌牆（生日）

    async def test_another_brands_member_id_can_neither_be_read_nor_written(self):
        """拿別品牌的 member_id 進來，讀不到也改不動。

        這兩支原本的 SQL 只有 `WHERE id = $1`。當時沒有可以直接猜編號的入口，
        因為公開入口都會先用表單／會員的 join 把品牌限住——但那個安全來自
        呼叫端的形狀，而形狀會變。member_id 是全域流水號，猜得到。
        下一個 admin 頁或背景排程只要拿著網址列來的編號進來，
        就能讀到、也能改掉別家品牌的生日，而兩邊都不會報錯。

        斷言直接去問資料庫那一列，不看回傳值就算數：
        「回 False」與「真的沒改到」是兩件事，而我們要的是後者。
        """
        theirs = await self._member(self.other_tenant_id, month=3, day=5)

        self.assertIsNone(
            await birthdays.birthday_of(self.pool, theirs, tenant_id=self.tenant_id),
            "用我們的品牌讀到了隔壁品牌的生日")
        changed = await birthdays.set_birthday(
            self.pool, tenant_id=self.tenant_id, member_id=theirs,
            month=12, day=25, source="agent:intruder")
        self.assertFalse(changed, "用我們的品牌改動了隔壁品牌的那一列")

        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT birth_month, birth_day, birthday_source"
                " FROM members WHERE id = $1", theirs)
        self.assertEqual((row["birth_month"], row["birth_day"]), (3, 5),
                         "隔壁品牌的生日被改掉了")
        self.assertEqual(row["birthday_source"], "test")

        # 正主讀得到——證明上面那個 None 是品牌牆擋的，不是根本查無此人。
        stored = await birthdays.birthday_of(self.pool, theirs,
                                             tenant_id=self.other_tenant_id)
        self.assertEqual((stored["birth_month"], stored["birth_day"]), (3, 5))

    async def test_clearing_someone_elses_birthday_is_refused_too(self):
        """清除是最容易漏掉的那個方向：它不帶新資料進來，看起來人畜無害，
        但它會把別家品牌收了半年的生日一次抹掉，而且抹掉之後補不回來。"""
        theirs = await self._member(self.other_tenant_id, month=3, day=5)
        self.assertFalse(await birthdays.set_birthday(
            self.pool, tenant_id=self.tenant_id, member_id=theirs,
            month=None, day=None))
        self.assertIsNotNone(
            await birthdays.birthday_of(self.pool, theirs,
                                        tenant_id=self.other_tenant_id),
            "隔壁品牌的生日被清掉了")

    async def test_neither_function_works_without_a_brand(self):
        """品牌是必填參數，不是「有帶就檢查」——選填的品牌第一個接手的人就會漏掉，
        而漏掉之後這兩支就退回成「知道編號就能讀寫任何品牌」。"""
        member_id = await self._member(month=3, day=5)
        with self.assertRaises(birthdays.BirthdayError):
            await birthdays.set_birthday(self.pool, tenant_id=0,
                                         member_id=member_id, month=1, day=1)
        with self.assertRaises(birthdays.BirthdayError):
            await birthdays.birthday_of(self.pool, member_id, tenant_id=0)
        # 沒有品牌就拋，所以那一列還是原來的樣子。
        stored = await birthdays.birthday_of(self.pool, member_id,
                                             tenant_id=self.tenant_id)
        self.assertEqual((stored["birth_month"], stored["birth_day"]), (3, 5))

    async def test_the_database_itself_refuses_an_impossible_date(self):
        """程式那一層會被改、會被繞過（手動補資料、匯入腳本），
        而一筆 2/30 不會在寫入時出事，會在某年二月的名單裡安靜地少一個人。"""
        member_id = await self._member()
        async with self.pool.acquire() as conn:
            with self.assertRaises(Exception):
                await conn.execute(
                    "UPDATE members SET birth_month=2, birth_day=30 WHERE id=$1",
                    member_id)
            with self.assertRaises(Exception):
                # 只有月沒有日，資料庫這一層也要擋。
                await conn.execute(
                    "UPDATE members SET birth_month=3, birth_day=NULL WHERE id=$1",
                    member_id)

    # -------------------------------------------------------------- 收集

    async def test_collecting_from_a_form_fills_month_and_day_and_says_what_it_skipped(self):
        """安靜跳過的話，「500 人填了表單，只有 480 人有生日」這件事
        永遠查不出原因。所以沒收進來的每一筆都要說得出理由。"""
        form_id, month_q, day_q = await self._birthday_form()
        good = await self._member()
        impossible = await self._member()
        blank = await self._member()
        await forms.submit(self.pool, form_id=form_id, member_id=good,
                           answers={month_q: "3", day_q: "5"})
        # 兩題各自都合法（2 是合法的月、30 是合法的日），只有合起來不合法——
        # 所以這種錯只能在同步這一層擋。
        await forms.submit(self.pool, form_id=form_id, member_id=impossible,
                           answers={month_q: "2", day_q: "30"})
        await forms.submit(self.pool, form_id=form_id, member_id=blank, answers={})

        outcome = await birthdays.collect_from_form(
            self.pool, form_id=form_id, month_question_id=month_q,
            day_question_id=day_q, source="form:birthday")

        self.assertEqual(outcome["scanned"], 3)
        self.assertEqual(outcome["filled"], 1)
        self.assertEqual({r["member_id"] for r in outcome["rejected"]},
                         {impossible, blank})
        stored = await birthdays.birthday_of(self.pool, good,
                                             tenant_id=self.tenant_id)
        self.assertEqual((stored["birth_month"], stored["birth_day"]), (3, 5))
        self.assertEqual(stored["birthday_source"], "form:birthday")
        self.assertIsNone(await birthdays.birthday_of(self.pool, impossible,
                                                      tenant_id=self.tenant_id))

    async def test_a_wrong_question_number_fails_loudly_not_silently(self):
        """題號打錯時每一筆回覆都會「找不到答案」而被跳過，結果是一個
        完全正常的 0 筆——那是最難查的一種失敗，所以要 fail-closed。"""
        form_id, month_q, day_q = await self._birthday_form()
        with self.assertRaises(birthdays.BirthdayError):
            await birthdays.collect_from_form(
                self.pool, form_id=form_id, month_question_id=month_q,
                day_question_id=month_q + 99999)
        with self.assertRaises(birthdays.BirthdayError):
            # 同一題當成月又當成日，會把同一個數字存兩次。
            await birthdays.collect_from_form(
                self.pool, form_id=form_id, month_question_id=month_q,
                day_question_id=month_q)
        self.assertNotEqual(day_q, month_q)

    # ------------------------------------------------------------ 今天誰生日

    async def test_only_todays_birthdays_in_this_brand_are_listed(self):
        """名單最後會被交給群發，跨品牌一次就收不回來。"""
        today = dt.date(2026, 9, 4)
        mine = await self._member(month=9, day=4)
        await self._member(month=9, day=5)                      # 明天才生日
        theirs = await self._member(self.other_tenant_id, month=9, day=4)

        listed = await birthdays.birthdays_on(
            self.pool, tenant_id=self.tenant_id, on=today)
        ids = [r["member_id"] for r in listed]
        self.assertEqual(ids, [mine])
        self.assertNotIn(theirs, ids, "隔壁品牌的壽星出現在我們的名單裡")

    async def test_blocked_people_are_left_out_unless_asked_for(self):
        """封鎖過我們的人收不到訊息。把他們列進「今天要祝賀 12 人」，
        只會讓那個數字每年都偏高，而偏高的原因沒有人查得出來。"""
        today = dt.date(2026, 9, 4)
        blocked = await self._member(month=9, day=4, blocked=True)

        self.assertEqual(await birthdays.birthdays_on(
            self.pool, tenant_id=self.tenant_id, on=today), [])
        included = await birthdays.birthdays_on(
            self.pool, tenant_id=self.tenant_id, on=today, include_blocked=True)
        self.assertEqual([r["member_id"] for r in included], [blocked])

    async def test_leap_day_people_are_greeted_in_common_years_too(self):
        """2/29 出生的人在平年併到 2/28（無相當日者以該月末日為準），
        在閏年則是 2/29 當天——兩年都只被祝賀一次。"""
        leap_born = await self._member(month=2, day=29)
        feb28_born = await self._member(month=2, day=28)

        common_year = [r["member_id"] for r in await birthdays.birthdays_on(
            self.pool, tenant_id=self.tenant_id, on=dt.date(2027, 2, 28))]
        self.assertIn(leap_born, common_year, "平年的 2/28 沒有把 2/29 的壽星算進來")
        self.assertIn(feb28_born, common_year)

        leap_year_28 = [r["member_id"] for r in await birthdays.birthdays_on(
            self.pool, tenant_id=self.tenant_id, on=dt.date(2028, 2, 28))]
        self.assertNotIn(leap_born, leap_year_28, "閏年的 2/28 提早祝賀了 2/29 的壽星")

        leap_year_29 = [r["member_id"] for r in await birthdays.birthdays_on(
            self.pool, tenant_id=self.tenant_id, on=dt.date(2028, 2, 29))]
        self.assertEqual(leap_year_29, [leap_born])

    async def test_the_plan_is_a_list_and_never_a_send(self):
        """回傳的 applied 永遠是 False：呼叫端若照著群發那一支的形狀寫
        `if report.applied:`，在這裡永遠不會誤以為訊息已經送出去了。"""
        today = dt.date(2026, 9, 4)
        await self._member(month=9, day=4)
        await self._member(month=9, day=4)

        plan = await birthdays.plan_greetings(
            self.pool, tenant_id=self.tenant_id, on=today)

        self.assertFalse(plan.applied)
        self.assertEqual(plan.planned, 2)
        self.assertEqual(len(plan.recipients), 2)
        self.assertEqual(plan.as_dict()["on"], "2026-09-04")

    async def test_a_list_without_a_brand_or_over_the_cap_is_refused(self):
        """沒有品牌的名單會跨品牌發出去；沒有上限的名單等於允許一次
        把整個品牌撈進記憶體再打擾一遍。"""
        with self.assertRaises(birthdays.BirthdayError):
            await birthdays.birthdays_on(self.pool, tenant_id=0)
        with self.assertRaises(birthdays.BirthdayError):
            await birthdays.birthdays_on(self.pool, tenant_id=self.tenant_id,
                                         limit=birthdays.MAX_PAGE + 1)


class TodayIsAnchoredToTaipei(unittest.TestCase):
    """「今天」不能由這台機器設在哪一區決定。

    2026-09-07 盤點：這兩個模組原本有四處裸 `date.today()`。它們當時算得對，
    是因為這台 Windows 設在 +08:00——**對的理由是機器設定，不是程式**。
    同一份程式跑在 UTC 的容器上，台北 16:00–23:59 那段會算成前一天：
    生日名單整段時間少一天份的人，而名單非空、有人收到祝福，
    看起來與「那天生日的人比較少」完全一樣。
    """

    def test_a_moment_that_has_crossed_midnight_in_taipei_but_not_in_utc(self):
        # 台北 2026-09-08 00:30，UTC 還停在 09-07 16:30。
        moment = dt.datetime(2026, 9, 7, 16, 30, tzinfo=dt.timezone.utc)
        self.assertEqual(birthdays.today(moment), dt.date(2026, 9, 8),
                         "台北已經到 9/8 了，生日名單還在算 9/7")
        # 對照：同一刻的 UTC 日期是 9/7——那正是裸 date.today() 在 UTC 機器上會給的答案。
        self.assertEqual(moment.date(), dt.date(2026, 9, 7))

    def test_a_moment_where_taipei_and_utc_agree_still_gives_that_day(self):
        """正對照：它不是無條件加一天。

        少了這一條，一個 `return date.today() + timedelta(days=1)` 的實作
        也會通過上面那條——而那種實作會讓每個人都提早一天收到祝福。
        """
        moment = dt.datetime(2026, 9, 7, 4, 0, tzinfo=dt.timezone.utc)  # 台北 12:00
        self.assertEqual(birthdays.today(moment), dt.date(2026, 9, 7))

    def test_no_module_reads_the_clock_without_saying_which_zone(self):
        """母體是整個 app/，不是「我今天修過的那兩個檔」。

        第一版我寫成掃那兩個模組。今天它剛好等於全集（實測全 app/ 就是那四處），
        但第三個模組長出 `date.today()` 時它不會紅——**母體被「我修了哪裡」
        決定，而不是被「這個規則管什麼」決定**。日誌守衛寫死兩個檔就是這樣
        長出來的，差別只在那一條現在是滿的。

        例外清單現在是空的，而空的例外清單是最好的狀態：它逼下一個真的需要
        機器本地時間的人寫出理由，而不是讓這條規則在沒有人注意時悄悄縮水。
        """
        allowed: dict[str, str] = {}   # "app/x.py:12": "為什麼這裡真的要機器本地時間"

        app_dir = ROOT / "app"
        naive = []
        for path in sorted(app_dir.rglob("*.py")):
            if "__pycache__" in str(path):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "today"
                        and not node.args and not node.keywords):
                    continue
                base = node.func.value
                name = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "")
                if name not in ("date", "datetime"):
                    continue          # birthdays.today() 自己不算
                where = f"{path.relative_to(ROOT).as_posix()}:{node.lineno}"
                if where not in allowed:
                    naive.append(where)

        # 正對照：掃描器認得出這個形狀。少了它，一個 attr 名字打錯的掃描器
        # 會永遠回空清單，而空清單與「全部乾淨」在輸出上一模一樣。
        probe = ast.parse("import datetime as d\nd.date.today()\n")
        found = [n for n in ast.walk(probe)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr == "today" and not n.args]
        self.assertEqual(len(found), 1, "掃描器連寫給它看的違規都認不出來，它自己壞了")

        self.assertEqual(naive, [], (
            "這些地方問的是作業系統的今天，不是台北的今天："
            f"{naive}。改用 birthdays.today()，真的需要機器本地時間就"
            "加進這條測試的 allowed 並寫理由。"))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
