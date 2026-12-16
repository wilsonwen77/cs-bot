"""抽獎的測試：重點不是「抽得出人」，是「抽完之後說得清楚」。

抽獎有獎品，有獎品就會有人質疑，而質疑發生在開獎的幾天之後。
所以這份測試花最多力氣的三件事，都是事後才會被問到的：

    1. 隨機真的是不可預測的（不是 random 那種可預測的偽隨機）
    2. 同一場只能開一次（兩批中獎者是無法收拾的局面）
    3. 開獎結果留得住（誰參加、誰中、何時抽、怎麼抽）

第 1 件事最難測，因為「不可預測」不是一個可以用一次執行證明的性質。
這裡用兩條互補的測試逼近它，兩條都不做原始碼字串比對：

    * 行為面：把全域 random 的種子固定成同一個值，抽兩次。
      如果用的是 random，兩次結果會一字不差——那就是「有人算得出來」的證據。
    * 結構面：用 ast 走過原始碼，斷言 secrets.randbelow 有被呼叫、
      而 random 從頭到尾沒有被 import 或使用。

為什麼結構面用 ast 而不是 `assertNotIn("random", SOURCE)`：
本檔開頭與 app/lottery.py 的註解裡都寫著「為什麼不用 random」這句話，
字串比對會被那句註解騙過去——而且是兩個方向都騙：
沒用 random 時它說有，真的用了 random 時那句註解也還在。
ast 只看程式碼、看不到註解與 docstring，所以它問的是「有沒有呼叫」，
不是「有沒有出現這幾個字」。
"""
import ast
import datetime as dt
import pathlib
import random
import sys
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import forms, lottery, member_tags, members  # noqa: E402

SOURCE = (ROOT / "app" / "lottery.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def _imported_top_levels(tree) -> set[str]:
    """這個模組 import 了哪些頂層模組名（含 `from . import x` 的 x）。"""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                names.add(node.module.split(".")[0])
            if node.level:                      # from . import forms
                for alias in node.names:
                    names.add(alias.name.split(".")[0])
    return names


def _attribute_bases(tree) -> set[str]:
    """所有 `x.y` 形式裡的 x。用來問「有沒有碰過某個模組」。"""
    return {node.value.id for node in ast.walk(tree)
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)}


def _called_attributes(tree) -> set[str]:
    """所有 `x.y(...)` 形式的 "x.y"。用來問「有沒有真的呼叫某個函式」。"""
    out: set[str] = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)):
            out.add(f"{node.func.value.id}.{node.func.attr}")
    return out


def _entrant_pool(size: int) -> list[dict]:
    return [{"member_id": i, "external_user_id": f"U{i}"} for i in range(size)]


class RandomnessTests(unittest.TestCase):
    """抽選的隨機性。純函式，不需要資料庫——這幾條在任何環境都跑得到，
    而它們正是最不該被跳過的幾條。"""

    def test_a_fixed_random_seed_cannot_reproduce_the_draw(self):
        """把全域 random 的種子固定成同一個值，再抽兩次同一個池子。

        用 random 抽的話，兩次結果會一字不差——那代表任何人只要猜得到種子
        （而種子的常見值就那幾個），就算得出誰會中獎。這不是理論風險：
        抽獎有獎品，而獎品足以讓人願意去算。

        用 secrets 抽的話兩次會不同。40 取 5 的排列有七千八百萬種，
        兩次剛好撞在一起的機率小到不必當成偶發紅燈處理。
        """
        pool = _entrant_pool(40)

        random.seed(20260904)
        first = lottery._pick(pool, 5)
        random.seed(20260904)
        second = lottery._pick(pool, 5)

        self.assertEqual(len(first), 5)
        self.assertNotEqual(
            [w["member_id"] for w in first], [w["member_id"] for w in second],
            "固定 random 種子之後兩次開獎抽出同一批人——"
            "這代表開獎用的是可預測的偽隨機，有人算得出誰會中獎")

    def test_the_source_calls_secrets_and_never_touches_random(self):
        """結構面：ast 只看程式碼，不看註解與 docstring。

        （這條測試存在的理由之一，就是本檔與 app/lottery.py 都寫了
        「為什麼不用 random」——字串比對會被那句話騙倒。）
        """
        imported = _imported_top_levels(TREE)
        self.assertIn("secrets", imported, "app/lottery.py 沒有 import secrets")
        self.assertNotIn("random", imported,
                         "app/lottery.py import 了 random——抽獎不能用可預測的亂數")
        self.assertNotIn("random", _attribute_bases(TREE),
                         "app/lottery.py 用到了 random 的東西")
        self.assertIn("secrets.randbelow", _called_attributes(TREE),
                      "找不到 secrets.randbelow 的呼叫——抽選沒有走加密級亂數")

    def test_every_entrant_can_win(self):
        """抽 200 次一位、池子只有 4 個人，四個人都該中過。

        這條擋的是「看起來隨機、其實永遠抽第一個」那一類錯誤——
        固定種子那條測試抓不到它（兩次都抽第一個也算「不同種子不同結果」的反例，
        但它本來就一直是同一個人）。四個人裡有人 200 次都沒中的機率是 4×(3/4)^200，
        小到可以忽略。
        """
        pool = _entrant_pool(4)
        winners = {lottery._pick(pool, 1)[0]["member_id"] for _ in range(200)}
        self.assertEqual(winners, {0, 1, 2, 3},
                         f"200 次抽選只抽到過 {sorted(winners)}——抽選不是均勻的")

    def test_nobody_is_drawn_twice_and_a_short_pool_all_wins(self):
        """不放回：同一個人不會在同一場中兩次。
        參加者比名額少時全部中獎，而不是報錯——獎品發不完是主辦方的問題。"""
        picked = lottery._pick(_entrant_pool(10), 10)
        self.assertEqual(len({w["member_id"] for w in picked}), 10)

        short = lottery._pick(_entrant_pool(2), 5)
        self.assertEqual(len(short), 2)

    def test_this_module_has_no_way_to_send_a_message(self):
        """通知中獎者不是這一刀的事，而「不送」要是**做不到**，不是自律。

        主動推播在這個專案裡只有一條路（broadcast_sender，帶人指定的
        allow_list、預設 dry-run）。這裡多一條送得出去的路徑，
        等於那三道鎖多一個沒有鎖的後門。
        """
        forbidden = {"broadcast_sender", "broadcast", "journeys", "channels",
                     "http_client", "notify", "httpx", "requests", "urllib"}
        leaked = forbidden & _imported_top_levels(TREE)
        self.assertEqual(leaked, set(),
                         f"app/lottery.py 匯入了送得出訊息的模組：{sorted(leaked)}")


class LotteryTests(IsolatedSchemaTestCase):
    WHAT = "抽獎（報名 → 截止 → 只能開一次的開獎 → 留得住的證據）"
    PREFIX = "lottery"
    # 024 是資格標籤要用的，027 是報名表單，035 是本刀。三個都不在核心清單裡。
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "027-forms.sql", "035-lottery.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.tenant_id = await self._brand("a")
        # 品牌牆要驗，就一定要有第二個品牌可以被跨過去。
        self.other_tenant_id = await self._brand("b")
        self.form_id, self.question_id = await self._entry_form()

    async def _brand(self, tag: str) -> int:
        stamp = f"{tag}-{uuid.uuid4().hex[:8]}"
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"lot-{stamp}", f"抽獎測試服務 {stamp}")
            return await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"lot-{stamp}", f"抽獎測試品牌 {stamp}", sid)

    async def _entry_form(self, *, tenant_id=None, capacity=None) -> tuple[int, int]:
        """報名表單：一題非必填的文字題。

        為什麼要有題目：forms.submit 拒收「還沒有任何題目」的表單，
        理由是那種回覆永遠說不清當時問了什麼。所以「一鍵參加」在這個設計裡
        仍然是一份（只有一題、可以不填的）表單回覆——而那筆回覆正是
        事後證明他有參加的東西。
        """
        form_id = await forms.create_form(
            self.pool, tenant_id=tenant_id or self.tenant_id,
            slug=f"join-{uuid.uuid4().hex[:6]}", title="活動報名",
            kind=forms.SIGNUP, status=forms.OPEN, capacity=capacity)
        question_id = await forms.add_question(
            self.pool, form_id=form_id, kind=forms.TEXT,
            prompt="想對我們說的話（可不填）", required=False)
        return form_id, question_id

    async def _member(self, tenant_id=None) -> int:
        member_id = await members.ensure_member(
            self.pool, tenant_id=tenant_id or self.tenant_id, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")
        self.assertIsNotNone(member_id, "建會員失敗，後面的斷言都不算數")
        return member_id

    async def _lottery(self, *, winner_count=2, form_id=None, opened=True, **kw) -> int:
        lottery_id = await lottery.create_lottery(
            self.pool, tenant_id=kw.pop("tenant_id", self.tenant_id),
            slug=f"draw-{uuid.uuid4().hex[:6]}", name="夏日抽獎",
            prize="保養套組一組", winner_count=winner_count,
            entry_form_id=form_id or self.form_id, created_by="tester", **kw)
        if opened:
            await lottery.open_entries(self.pool, lottery_id)
        return lottery_id

    async def _entrants(self, lottery_id: int, count: int) -> list[int]:
        ids = []
        for _ in range(count):
            member_id = await self._member()
            await lottery.enter(self.pool, lottery_id=lottery_id, member_id=member_id)
            ids.append(member_id)
        return ids

    async def _draw_rows(self, lottery_id: int) -> list[dict]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, entrant_count, winner_count, method FROM lottery_draws"
                " WHERE lottery_id=$1", lottery_id)
        return [dict(r) for r in rows]

    # ---------------------------------------------------------------- allow

    async def test_a_lottery_runs_from_entry_to_a_recorded_result(self):
        """一條完整的路：報名 → 截止 → 開獎 → 結果查得到。"""
        lottery_id = await self._lottery(winner_count=2)
        entered = await self._entrants(lottery_id, 5)
        await lottery.close_entries(self.pool, lottery_id)

        report = await lottery.draw(self.pool, lottery_id, drawn_by="tester", apply=True)

        self.assertTrue(report.applied)
        self.assertEqual(report.entrants, 5)
        self.assertEqual(report.winner_count, 2)
        winners = [w["member_id"] for w in report.winners]
        self.assertEqual(len(set(winners)), 2, "同一個人被抽中兩次")
        for member_id in winners:
            self.assertIn(member_id, entered, "中獎者不在參加者名單裡")
        self.assertEqual([w["rank"] for w in report.winners], [1, 2])

    async def test_more_seats_than_entrants_means_everyone_wins(self):
        """名額比參加者多時全中，而不是把一場已經截止的抽獎卡在開不了。"""
        lottery_id = await self._lottery(winner_count=10)
        await self._entrants(lottery_id, 3)
        await lottery.close_entries(self.pool, lottery_id)

        report = await lottery.draw(self.pool, lottery_id, apply=True)
        self.assertEqual(report.winner_count, 3)

    # ------------------------------------------------- 只能開一次（兩道鎖）

    async def test_the_same_lottery_cannot_be_drawn_twice(self):
        """整份測試最重要的一條。開兩次等於有兩批中獎者，
        而第一批已經被通知了——那時撤回哪一批都會得罪人。"""
        lottery_id = await self._lottery(winner_count=2)
        await self._entrants(lottery_id, 5)
        await lottery.close_entries(self.pool, lottery_id)

        first = await lottery.draw(self.pool, lottery_id, apply=True)
        with self.assertRaises(lottery.LotteryAlreadyDrawn):
            await lottery.draw(self.pool, lottery_id, apply=True)

        # 第二次不只要被拒絕，還要一列都沒動——否則「拒絕」只是回傳值上的拒絕。
        self.assertEqual(len(await self._draw_rows(lottery_id)), 1,
                         "同一場抽獎留下了第二筆開獎紀錄")
        after = await lottery.result(self.pool, lottery_id)
        self.assertEqual([w["member_id"] for w in after["winners"]],
                         [w["member_id"] for w in first.winners],
                         "第二次開獎把中獎者換掉了")

    async def test_the_database_refuses_a_second_draw_outright(self):
        """程式那一層會被改，唯一鍵不會。這一條驗的是資料庫自己擋得住——
        繞過 draw() 直接寫入第二筆開獎紀錄，也要被拒絕。"""
        lottery_id = await self._lottery(winner_count=1)
        await self._entrants(lottery_id, 3)
        await lottery.close_entries(self.pool, lottery_id)
        await lottery.draw(self.pool, lottery_id, apply=True)

        async with self.pool.acquire() as conn:
            with self.assertRaises(Exception):
                await conn.execute(
                    "INSERT INTO lottery_draws"
                    " (lottery_id, method, entrants, entrant_count, winner_count)"
                    " VALUES ($1, 'manual', '[]'::jsonb, 0, 0)", lottery_id)

    async def test_a_lottery_that_is_still_open_cannot_be_drawn(self):
        """報名與開獎若能同時進行，「抽選當下的名單」就不是一個確定的東西：
        有人會在快照拍完之後才擠進來，然後永遠不知道自己算不算參加過。"""
        lottery_id = await self._lottery()
        await self._entrants(lottery_id, 3)

        with self.assertRaises(lottery.LotteryError):
            await lottery.draw(self.pool, lottery_id, apply=True)
        self.assertEqual(await self._draw_rows(lottery_id), [])

    async def test_drawing_with_nobody_eligible_leaves_the_lottery_redrawable(self):
        """0 個參加者時拒絕開獎並回滾：唯一那一次開獎機會不該用在
        一個誰都沒中的結果上。修好條件之後還開得了。"""
        lottery_id = await self._lottery()
        await lottery.close_entries(self.pool, lottery_id)

        with self.assertRaises(lottery.LotteryError):
            await lottery.draw(self.pool, lottery_id, apply=True)

        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT status, drawn_at FROM lotteries WHERE id=$1", lottery_id)
        self.assertEqual(row["status"], lottery.CLOSED,
                         "抽了 0 個人卻把抽獎標成已開獎，這場再也開不了了")
        self.assertIsNone(row["drawn_at"])

    # ----------------------------------------------------- dry-run 預設

    async def test_the_default_draw_writes_absolutely_nothing(self):
        """沿用群發與旅程的第一道鎖：不帶 apply 就只回計畫。
        開獎只能一次，所以「不小心真的抽了」的代價跟送錯訊息一樣不可逆。"""
        lottery_id = await self._lottery(winner_count=2)
        await self._entrants(lottery_id, 4)
        await lottery.close_entries(self.pool, lottery_id)

        report = await lottery.draw(self.pool, lottery_id)

        self.assertFalse(report.applied)
        self.assertEqual(report.entrants, 4)
        self.assertEqual(report.winner_count, 2)
        self.assertEqual(report.winners, [],
                         "預演竟然先抽出了中獎者——那份名單之後一定會被拿來問")
        self.assertEqual(await self._draw_rows(lottery_id), [], "預演寫進了開獎紀錄")
        async with self.pool.acquire() as conn:
            status = await conn.fetchval("SELECT status FROM lotteries WHERE id=$1",
                                         lottery_id)
        self.assertEqual(status, lottery.CLOSED, "預演把抽獎狀態改掉了")

    # ------------------------------------------------------------ 留得住

    async def test_the_result_answers_why_this_person_won(self):
        """事後一定會有人問「為什麼是他中」。這一條驗的是那時答得出來：
        誰參加、誰中獎、什麼時候抽的、怎麼抽的。"""
        lottery_id = await self._lottery(winner_count=1, require_tag_slug=None)
        entered = await self._entrants(lottery_id, 4)
        await lottery.close_entries(self.pool, lottery_id)
        await lottery.draw(self.pool, lottery_id, drawn_by="wilson", apply=True)

        result = await lottery.result(self.pool, lottery_id)
        draw_row = result["draw"]
        self.assertIsNotNone(draw_row, "開完獎卻沒有開獎紀錄")
        self.assertEqual(draw_row["entrant_count"], 4)
        self.assertEqual(draw_row["drawn_by"], "wilson")
        self.assertEqual(draw_row["method"], lottery.METHOD)
        self.assertIsNotNone(draw_row["drawn_at"])
        snapshot = [e["member_id"] for e in draw_row["entrants"]]
        self.assertEqual(sorted(snapshot), sorted(entered),
                         "快照裡的參加者跟實際報名的人對不起來")
        self.assertEqual(len(result["winners"]), 1)
        self.assertIn(result["winners"][0]["member_id"], entered)

    async def test_the_snapshot_survives_later_entries(self):
        """快照要證明的是「抽選當下的池子」，不是「現在誰報名了」。
        報名資料事後會被補、被改，而爭議時我們需要的是當時那一份。"""
        lottery_id = await self._lottery(winner_count=1)
        await self._entrants(lottery_id, 3)
        await lottery.close_entries(self.pool, lottery_id)
        await lottery.draw(self.pool, lottery_id, apply=True)

        # 開獎之後才補進來的一筆報名（例如手動補資料）。
        late = await self._member()
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO form_responses (form_id, member_id, answers, status)"
                " VALUES ($1,$2,'{}'::jsonb,'submitted')", self.form_id, late)

        result = await lottery.result(self.pool, lottery_id)
        self.assertEqual(result["draw"]["entrant_count"], 3,
                         "開獎後補進來的報名，竟然改變了當時的參加者快照")

    async def test_a_result_before_the_draw_is_a_normal_empty_answer(self):
        """「還沒開獎」是一個正常的答案，不是錯誤——後台要顯示得出這個狀態。"""
        lottery_id = await self._lottery()
        result = await lottery.result(self.pool, lottery_id)
        self.assertIsNone(result["draw"])
        self.assertEqual(result["winners"], [])

    # ------------------------------------------------------------ 誰算參加

    async def test_a_waitlisted_entry_is_not_a_ticket(self):
        """報名表額滿之後的候補不佔名額，也不算抽獎券——
        與 forms 的名額語義一致，不然「候補」在兩個模組裡是兩個意思。"""
        form_id, _ = await self._entry_form(capacity=1)
        lottery_id = await self._lottery(form_id=form_id, winner_count=1)
        await self._entrants(lottery_id, 2)

        pool_now = await lottery.entrants(self.pool, lottery_id)
        self.assertEqual(len(pool_now), 1, "候補者也被算成抽獎券了")

    async def test_entries_outside_the_activity_window_are_not_tickets(self):
        """一份報名表可以同時是兩場抽獎的來源（早鳥一場、全期一場），
        所以「算不算數」問的是**抽獎**的期間，不是表單的期間。

        這裡直接用 forms.submit 造報名，因為 lottery.enter 會先擋掉期間外的
        報名（那是另一條測試）——這一條要驗的是「表單裡已經有這些回覆時，
        另一場期間不同的抽獎不會把它們當成自己的抽獎券」。
        """
        early_bird = await self._lottery(
            winner_count=1,
            opens_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1))
        for _ in range(3):
            await forms.submit(self.pool, form_id=self.form_id,
                               member_id=await self._member(), answers={})

        self.assertEqual(await lottery.entrants(self.pool, early_bird), [],
                         "活動還沒開始，現在的報名卻被算成抽獎券")

    async def test_entering_before_the_activity_starts_is_refused_on_the_spot(self):
        """期間外的報名要當場拒絕，不能安靜收下。安靜收下的話顧客會拿到
        「報名成功」，然後在開獎名單裡找不到自己——而他做的每件事都是對的。"""
        lottery_id = await self._lottery(
            winner_count=1,
            opens_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1))
        member_id = await self._member()
        with self.assertRaises(lottery.LotteryError):
            await lottery.enter(self.pool, lottery_id=lottery_id, member_id=member_id)

    async def test_a_required_tag_really_limits_who_can_win(self):
        """參加資格要真的擋得住——不然「只有 VIP 抽得到」就只是文案。"""
        await member_tags.create_tag(self.pool, tenant_id=self.tenant_id,
                                     slug="vip", name="VIP")
        lottery_id = await self._lottery(winner_count=1, require_tag_slug="vip")
        entered = await self._entrants(lottery_id, 3)
        await member_tags.attach(self.pool, member_id=entered[0], tag_slug="vip",
                                 source="test")

        pool_now = await lottery.entrants(self.pool, lottery_id)
        self.assertEqual([e["member_id"] for e in pool_now], [entered[0]])

    async def test_entering_a_lottery_that_is_not_open_is_refused(self):
        """草稿與已截止的抽獎收不了報名。安靜收下的話，顧客會拿到
        「報名成功」，然後在開獎名單裡找不到自己——而他做的每件事都是對的。"""
        lottery_id = await self._lottery(opened=False)
        member_id = await self._member()
        with self.assertRaises(lottery.LotteryError):
            await lottery.enter(self.pool, lottery_id=lottery_id, member_id=member_id)

    # ------------------------------------------------------------- 品牌牆

    async def test_a_lottery_cannot_use_another_brands_entry_form(self):
        """跨品牌的報名表單等於一場誰都抽得到的抽獎。"""
        other_form_id, _ = await self._entry_form(tenant_id=self.other_tenant_id)
        with self.assertRaises(lottery.LotteryError):
            await self._lottery(form_id=other_form_id)

    async def test_a_duplicate_slug_in_the_same_brand_is_refused_in_plain_words(self):
        """同品牌同代號的第二場抽獎會讓短網址指向哪一場說不清楚。
        錯誤訊息要是人話，因為後台會直接把它顯示出來。"""
        slug = f"dup-{uuid.uuid4().hex[:6]}"
        kwargs = dict(tenant_id=self.tenant_id, slug=slug, name="重複代號",
                      prize="獎品", winner_count=1, entry_form_id=self.form_id)
        await lottery.create_lottery(self.pool, **kwargs)
        with self.assertRaises(lottery.LotteryError) as caught:
            await lottery.create_lottery(self.pool, **kwargs)
        self.assertIn(slug, str(caught.exception))

    async def test_a_lottery_without_a_prize_or_seats_is_refused_on_the_spot(self):
        """沒有獎品的抽獎不是抽獎；0 名額的抽獎永遠開不出結果。
        兩種都要當場擋，不然要等到開獎那天才發現。"""
        base = dict(tenant_id=self.tenant_id, name="壞設定",
                    entry_form_id=self.form_id)
        with self.assertRaises(lottery.LotteryError):
            await lottery.create_lottery(self.pool, slug="no-prize", prize="  ",
                                         winner_count=1, **base)
        with self.assertRaises(lottery.LotteryError):
            await lottery.create_lottery(self.pool, slug="no-seat", prize="獎品",
                                         winner_count=0, **base)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
