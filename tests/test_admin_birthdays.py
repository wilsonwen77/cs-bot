"""生日後台：四個端點都真的被送進去跑過一次。

## 為什麼堅持「真的呼叫端點」

2026-09-05 的獨立審查抓到一個 Major：某個端點的解包參數個數寫錯，
按下去必定 500，而該檔所有測試都只在比對原始碼片段——沒有一條真的走過
那個端點，所以全綠。所以這裡的每一條斷言只有三種來源：真的送 HTTP 請求、
查資料庫、走 AST。**沒有一條靠比對原始碼字串。**

## 這一檔最重要的一條

**收集表單的兩題必須是選擇題，不能是 date 題。**

這不是風格問題。`sql/036-member-birthday.sql` 花了一整段解釋為什麼不存年份
（年份就是年齡、外洩時等於半組身分驗證答案、蒐集目的必要範圍），
而一題 `date` 會讓完整生日含年份原封不動留在 `form_responses.answers` 裡，
把那一整段論證作廢——而且作廢的地方在另一張表，沒有人會想到要去那裡找。

所以這裡去問資料庫「那兩題的 kind 是什麼」，而不是去看原始碼寫了什麼字。
把 `forms.SINGLE` 改成 `forms.DATE`，這一條必須立刻變紅。
"""
import ast
import datetime as _dt
import pathlib
import sys
import unittest
import uuid
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from fastapi import FastAPI  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import admin_birthdays, birthdays, forms, members  # noqa: E402
from app.admin_auth import Actor  # noqa: E402

SOURCE = (ROOT / "app" / "admin_birthdays.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


class FakeTenant:
    def __init__(self, tenant_id: int, name: str, slug: str):
        self.id, self.name, self.slug = tenant_id, name, slug


class FakeTenants:
    def __init__(self, items):
        self._items = list(items)

    def all(self):
        return list(self._items)


class BirthdayAdminTests(IsolatedSchemaTestCase):
    WHAT = "生日後台（今天誰生日／填答率／一鍵建收集表單／祝福名單）"
    PREFIX = "adminbd"
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "027-forms.sql",
                        "036-member-birthday.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            service_id = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"bd-{stamp}", f"生日後台服務 {stamp}")
            self.mine = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"bd-mine-{stamp}", "我家品牌", service_id)
            self.other = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"bd-other-{stamp}", "別人家品牌", service_id)

        self.actor = Actor(7, "amy", "小美", "agent", frozenset({self.mine}))
        self.app = FastAPI()
        self.app.include_router(admin_birthdays.router)
        self.app.state.pool = self.pool
        self.app.state.tenants = FakeTenants([
            FakeTenant(self.mine, "我家品牌", f"bd-mine-{stamp}"),
            FakeTenant(self.other, "別人家品牌", f"bd-other-{stamp}"),
        ])
        self._patches = [
            mock.patch.object(admin_birthdays, "_authed", lambda token: bool(token)),
            mock.patch.object(admin_birthdays, "actor_from_token",
                              lambda token: self.actor if token else None),
        ]
        for patch in self._patches:
            patch.start()
        self.client = AsyncClient(
            transport=ASGITransport(app=self.app), base_url="http://admin",
            follow_redirects=False, cookies={"csbot_admin": "x"})
        self.stamp = stamp

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._patches:
            patch.stop()
        await super().asyncTearDown()

    # ------------------------------------------------------------ 造資料

    async def _member(self, tenant_id: int | None = None,
                      month: int | None = None, day: int | None = None,
                      blocked: bool = False) -> int:
        tenant_id = tenant_id or self.mine
        member_id = await members.ensure_member(
            self.pool, tenant_id=tenant_id, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")
        if month is not None:
            await birthdays.set_birthday(self.pool, tenant_id=tenant_id,
                                         member_id=member_id,
                                         month=month, day=day, source="test")
        if blocked:
            async with self.pool.acquire() as conn:
                await conn.execute("UPDATE members SET is_blocked=true WHERE id=$1",
                                   member_id)
        return member_id

    async def _collect_form_row(self, tenant_id: int | None = None):
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                admin_birthdays._COLLECT_FORM, tenant_id or self.mine,
                admin_birthdays.MONTH_PROMPT, admin_birthdays.DAY_PROMPT,
                admin_birthdays.COLLECT_SLUG)

    async def _questions(self, form_id: int):
        async with self.pool.acquire() as conn:
            return [dict(r) for r in await conn.fetch(
                "SELECT id, kind, prompt, options, required FROM form_questions"
                " WHERE form_id=$1 ORDER BY position, id", form_id)]

    # ---------------------------------------- 這一刀的靈魂：不能是 date 題

    async def test_the_shortcut_builds_two_choice_questions_never_a_date(self):
        """去問資料庫那兩題的 kind，不是去看原始碼寫了什麼字。

        改成 `forms.DATE` 的後果不會有任何錯誤訊息：表單照樣收得到生日、
        members 照樣只存月日，只有 form_responses.answers 裡多了年份——
        而 sql/036 那一整段「不存年」的論證就此作廢。
        """
        response = await self.client.post("/admin/birthdays/collect-form",
                                          data={"tenant_id": str(self.mine)})
        self.assertEqual(response.status_code, 303, response.text[:400])

        row = await self._collect_form_row()
        self.assertIsNotNone(row, "端點回了 303，但資料庫裡沒有這份表單")
        questions = await self._questions(row["id"])
        self.assertEqual(len(questions), 2, "生日收集表單不是剛好兩題")
        for question in questions:
            self.assertEqual(question["kind"], forms.SINGLE,
                             f"「{question['prompt']}」不是選擇題——"
                             "date 題會把年份原封不動存進表單回覆裡")
            self.assertNotEqual(question["kind"], forms.DATE)
        prompts = {q["prompt"] for q in questions}
        self.assertEqual(prompts, {admin_birthdays.MONTH_PROMPT,
                                   admin_birthdays.DAY_PROMPT})

    async def test_the_options_are_plain_numbers_so_the_answers_parse(self):
        """選項若寫成「3月」，`collect_from_form` 的 int() 會把它判成壞資料，
        而那個人會被靜靜放進 rejected 名單、永遠不會有生日。

        不看選項字串本身，而是真的走一次完整流程：填答 → 同步 → 查 members。
        """
        await self.client.post("/admin/birthdays/collect-form",
                               data={"tenant_id": str(self.mine)})
        row = await self._collect_form_row()
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE forms SET status='open' WHERE id=$1", row["id"])

        member_id = await self._member()
        await forms.submit(self.pool, form_id=row["id"], member_id=member_id,
                           answers={str(row["month_question_id"]): "3",
                                    str(row["day_question_id"]): "5"})
        synced = await self.client.post("/admin/birthdays/collect",
                                        data={"tenant_id": str(self.mine)})
        self.assertEqual(synced.status_code, 303, synced.text[:400])

        stored = await birthdays.birthday_of(self.pool, member_id, tenant_id=self.mine)
        self.assertIsNotNone(stored, "同步之後這個人還是沒有生日")
        self.assertEqual((stored["birth_month"], stored["birth_day"]), (3, 5))

    async def test_no_year_column_is_ever_written(self):
        """整條路徑走完之後，members 上不可以出現任何存得住年份的欄位。

        這條與 tests/test_birthdays.py 那條同名保護是互補的：那邊守的是模組，
        這邊守的是「後台這條路徑也沒有偷偷加一欄」。
        """
        async with self.pool.acquire() as conn:
            columns = {r["column_name"] for r in await conn.fetch(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_schema=current_schema() AND table_name='members'")}
        for suspect in ("birth_year", "birthday", "birth_date", "date_of_birth"):
            self.assertNotIn(suspect, columns,
                             f"members 長出了 {suspect}——只存月日那個決定被繞過了")

    async def test_pressing_the_shortcut_twice_does_not_double_the_questions(self):
        """`forms.create_form` 對同 slug 是冪等的，但 `add_question` 不是。
        不擋的話，按第二次顧客會看到「幾月」問兩次。"""
        for _ in range(2):
            await self.client.post("/admin/birthdays/collect-form",
                                   data={"tenant_id": str(self.mine)})
        row = await self._collect_form_row()
        self.assertEqual(len(await self._questions(row["id"])), 2,
                         "按第二次之後變成四題了")

    # -------------------------------------------------- 每個端點真的跑一次

    async def test_the_home_page_renders_with_real_people_on_it(self):
        """GET /admin/birthdays。這一條就是那個 Major 的護欄。"""
        today = _dt.date.today()
        await self._member(month=today.month, day=today.day)
        response = await self.client.get("/admin/birthdays")
        self.assertEqual(response.status_code, 200, response.text[:400])
        self.assertIn("今天生日", response.text)
        self.assertIn("填答率", response.text)

    async def test_the_fill_rate_counts_the_same_people_the_greeting_list_would(self):
        """填答率的分母與祝福名單是同一組人（LINE、沒封鎖過我們的）。

        分母不同的話，「1000 人裡 50 人填了」與「今天 3 個人生日」
        會各自都對，合起來卻推不出任何結論。斷言查資料庫，不看畫面。
        """
        await self._member(month=1, day=1)
        await self._member(month=2, day=2)
        await self._member()                       # 沒填生日
        await self._member(month=3, day=3, blocked=True)   # 封鎖過，不算
        await self._member(month=4, day=4, tenant_id=self.other)  # 別人家的，不算

        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(admin_birthdays._FILL_RATE, self.mine, "line")
        self.assertEqual(row["reachable"], 3, "分母把封鎖過或別家品牌的人算進來了")
        self.assertEqual(row["filled"], 2)

    async def test_the_greeting_page_produces_a_list_and_sends_nothing(self):
        """GET /admin/birthdays/greetings。天花板是名單。"""
        today = _dt.date.today()
        member_id = await self._member(month=today.month, day=today.day)
        response = await self.client.get(
            f"/admin/birthdays/greetings?tenant_id={self.mine}")
        self.assertEqual(response.status_code, 200, response.text[:400])
        self.assertIn("要祝賀 1 人", response.text)
        # 名單頁不可以留下任何送出的痕跡：主動推播會寫一筆 PUSH 事件。
        async with self.pool.acquire() as conn:
            pushes = await conn.fetchval(
                "SELECT count(*) FROM member_events"
                " WHERE member_id=$1 AND event_type=$2", member_id, members.PUSH)
        self.assertEqual(pushes, 0, "打開名單頁就把訊息送出去了")

    async def test_the_collect_endpoint_refuses_when_it_cannot_tell_month_from_day(self):
        """認不出哪一題是月時要 fail-closed。

        猜錯的後果是把「日」當成「月」寫進所有人的生日，
        而那要等到有人被祝賀了兩次錯誤的生日才會被發現。
        """
        await self.client.post("/admin/birthdays/collect-form",
                               data={"tenant_id": str(self.mine)})
        row = await self._collect_form_row()
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE forms SET status='open' WHERE id=$1", row["id"])
        member_id = await self._member()
        await forms.submit(self.pool, form_id=row["id"], member_id=member_id,
                           answers={str(row["month_question_id"]): "7",
                                    str(row["day_question_id"]): "8"})
        # 有人把題目文字改掉了，於是這一頁認不出月與日。
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE form_questions SET prompt='你幾月生的'"
                               " WHERE id=$1", row["month_question_id"])

        response = await self.client.post("/admin/birthdays/collect",
                                          data={"tenant_id": str(self.mine)})
        self.assertEqual(response.status_code, 303)
        self.assertIsNone(await birthdays.birthday_of(self.pool, member_id, tenant_id=self.mine),
                          "認不出月與日還是寫進去了")

    async def test_collecting_without_a_form_says_so_instead_of_exploding(self):
        response = await self.client.post("/admin/birthdays/collect",
                                          data={"tenant_id": str(self.mine)})
        self.assertEqual(response.status_code, 303, response.text[:400])
        self.assertIn("error", response.headers["location"])

    # ---------------------------------------------------------- 品牌牆

    async def test_every_tenant_addressed_endpoint_refuses_another_brand(self):
        """tenant_id 是使用者送上來的外部輸入，三支端點都要自己比對一次。"""
        for method, path, data in (
                ("POST", "/admin/birthdays/collect-form",
                 {"tenant_id": str(self.other)}),
                ("POST", "/admin/birthdays/collect",
                 {"tenant_id": str(self.other)}),
                ("GET", f"/admin/birthdays/greetings?tenant_id={self.other}", None)):
            with self.subTest(endpoint=path):
                response = await (self.client.get(path) if method == "GET"
                                  else self.client.post(path, data=data))
                self.assertEqual(response.status_code, 403, response.text[:200])
                self.assertIn("ROLE_FORBIDDEN", response.text)
        # 別人家的品牌完全沒有被動到。
        self.assertIsNone(await self._collect_form_row(self.other))

    async def test_a_missing_brand_looks_exactly_like_someone_elses(self):
        """沒帶、帶了非數字、帶了別人家的——三種要回一模一樣的結果，
        否則換個數字重試就能問出哪些品牌存在。"""
        theirs = await self.client.get(
            f"/admin/birthdays/greetings?tenant_id={self.other}")
        missing = await self.client.get(
            f"/admin/birthdays/greetings?tenant_id={self.other + 100000}")
        blank = await self.client.get("/admin/birthdays/greetings")
        rubbish = await self.client.get("/admin/birthdays/greetings?tenant_id=abc")
        for other in (missing, blank, rubbish):
            self.assertEqual(theirs.status_code, other.status_code)
            self.assertEqual(theirs.text, other.text)

    async def test_an_anonymous_visitor_never_reaches_any_endpoint(self):
        async with AsyncClient(transport=ASGITransport(app=self.app),
                               base_url="http://admin",
                               follow_redirects=False) as anonymous:
            for method, path in (
                    ("GET", "/admin/birthdays"),
                    ("POST", "/admin/birthdays/collect-form"),
                    ("POST", "/admin/birthdays/collect"),
                    ("GET", f"/admin/birthdays/greetings?tenant_id={self.mine}")):
                with self.subTest(endpoint=path):
                    response = await (anonymous.get(path) if method == "GET"
                                      else anonymous.post(path, data={
                                          "tenant_id": str(self.mine)}))
                    self.assertEqual(response.status_code, 200)
                    self.assertIn("password", response.text.lower())
        self.assertIsNone(await self._collect_form_row())


class NoSendButtonTests(unittest.TestCase):
    """這一頁送不出任何訊息。看 AST，不看字串——檔頭本來就在解釋
    「為什麼這裡不送」，用字串比對會被那句解釋騙成永遠綠或永遠紅。"""

    def _imported_modules(self) -> set[str]:
        names = set()
        for node in ast.walk(TREE):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    names.add(node.module.split(".")[0])
                names.update(alias.name for alias in node.names)
        return names

    def test_nothing_that_can_send_a_message_is_even_imported(self):
        # `line_messages` 與 `campaign_handoff` 不在禁區：前者只把文字組成
        # LINE 的訊息物件（組稿子跟寄出去是兩件事），後者建的是**草稿**，
        # 而草稿還要走完審核、明確的 allow_list 與狀態檢查才送得出去。
        # 禁區列得太寬的代價是下一個人為了加一顆合理的按鈕把整條護欄拆掉，
        # 那比放行一個無害的 import 危險得多。
        for forbidden in ("broadcast_sender", "notify", "journey_runner"):
            self.assertNotIn(forbidden, self._imported_modules(),
                             f"生日後台 import 了 {forbidden}——祝福名單旁邊遲早會長出送出鈕")

    def test_apply_is_never_passed_as_true(self):
        """`plan_greetings(apply=True)` 會被模組本身拒絕，但這一頁連傳都不該傳：
        傳了代表有人想過要在這裡送出去，而下一步就是有人把那道鎖拿掉。"""
        for node in ast.walk(TREE):
            if not isinstance(node, ast.Call):
                continue
            for keyword in node.keywords:
                if keyword.arg == "apply":
                    self.assertNotEqual(
                        getattr(keyword.value, "value", None), True,
                        f"第 {node.lineno} 行傳了 apply=True")

    def test_the_month_and_day_options_are_bare_numbers(self):
        """選項要 int() 得動。這一條是給沒有資料庫的環境用的快速護欄——
        完整證明在 test_the_options_are_plain_numbers_so_the_answers_parse。"""
        for option in admin_birthdays.MONTH_OPTIONS + admin_birthdays.DAY_OPTIONS:
            self.assertEqual(str(int(option)), option,
                             f"選項 {option!r} 不是純數字，int() 會把它判成壞資料")
        self.assertEqual(len(admin_birthdays.MONTH_OPTIONS), 12)
        self.assertEqual(len(admin_birthdays.DAY_OPTIONS), 31)

    def test_every_endpoint_is_actually_registered_on_the_router(self):
        registered = {(sorted(route.methods)[0], route.path)
                      for route in admin_birthdays.router.routes}
        self.assertEqual(registered, {
            ("GET", "/admin/birthdays"),
            ("POST", "/admin/birthdays/collect-form"),
            ("POST", "/admin/birthdays/collect"),
            ("GET", "/admin/birthdays/greetings"),
            # 建立祝福草稿。同抽獎那一支：只建草稿，不送訊息。
            ("POST", "/admin/birthdays/greeting-draft"),
        })


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
