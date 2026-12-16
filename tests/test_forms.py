"""表單引擎的真資料庫測試。

為什麼一定要真 DB：這一刀的價值有一半在 SQL 語義——
UNIQUE (form_id, member_id) 是不是真的讓重複提交變成改答案而不是再投一票、
品牌牆是不是真的寫在 JOIN 條件裡、名額判定在交易裡數到的是不是正確的數字。
這些用假物件測等於測我自己寫的假物件。

deny 面是本檔重點，理由跟 test_member_tags.py 不一樣：
標籤是我們自己貼的，表單答案是**顧客送上來的**。
answers 這個 dict 的每一個 key 與 value 都在對方手上，
所以「選項必須是這題給過的選項」這類驗證不是防呆，是防偽造。
"""
import datetime as dt
import pathlib
import sys
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import forms, member_tags, members  # noqa: E402


def _ago(hours: int) -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)


def _ahead(hours: int) -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=hours)


class FormEngineTests(IsolatedSchemaTestCase):
    WHAT = "表單引擎（forms／form_questions／form_responses）"
    PREFIX = "forms"
    # 024 是完成後自動貼標要用的，027 是本刀。兩個都不在核心清單裡，自己掛上來。
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "027-forms.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.brand_a = await self._brand("a")
        self.brand_b = await self._brand("b")

    async def _brand(self, tag: str) -> int:
        stamp = f"{tag}-{uuid.uuid4().hex[:8]}"
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"form-{stamp}", f"表單測試服務 {stamp}")
            return await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"form-{stamp}", f"表單測試品牌 {stamp}", sid)

    async def _member(self, tenant_id: int) -> int:
        member_id = await members.ensure_member(
            self.pool, tenant_id=tenant_id, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")
        self.assertIsNotNone(member_id, "建會員失敗，後面的斷言都不算數")
        return member_id

    async def _poll(self, *, tenant_id=None, slug="fav", status=forms.OPEN,
                    capacity=None, tag=None, required=True, **kw) -> tuple[int, int]:
        """最小可用表單：一題單選。回傳 (form_id, question_id)。"""
        form_id = await forms.create_form(
            self.pool, tenant_id=tenant_id or self.brand_a, slug=slug,
            title="最愛口味", kind=forms.POLL, status=status,
            capacity=capacity, completion_tag_slug=tag, **kw)
        question_id = await forms.add_question(
            self.pool, form_id=form_id, kind=forms.SINGLE,
            prompt="你最喜歡哪一種？", options=["珍奶", "紅茶"], required=required)
        return form_id, question_id

    # ------------------------------------------------------------- allow 面
    async def test_a_form_can_be_created_questioned_answered_and_counted(self):
        """一條龍：出題→收答→看統計。四種範本共用的就是這條路徑。"""
        form_id = await forms.create_form(
            self.pool, tenant_id=self.brand_a, slug="visit",
            title="預約客服拜訪", kind=forms.APPOINTMENT, status=forms.OPEN)
        day = await forms.add_question(
            self.pool, form_id=form_id, kind=forms.DATE,
            prompt="希望哪一天？", required=True)
        slot = await forms.add_question(
            self.pool, form_id=form_id, kind=forms.SINGLE,
            prompt="哪個時段？", options=["上午", "下午"], required=True)
        score = await forms.add_question(
            self.pool, form_id=form_id, kind=forms.RATING,
            prompt="急迫程度", options={"min": 1, "max": 5})
        note = await forms.add_question(
            self.pool, form_id=form_id, kind=forms.TEXT, prompt="想聊什麼？")

        member_id = await self._member(self.brand_a)
        got = await forms.submit(self.pool, form_id=form_id, member_id=member_id,
                                 answers={day: "2026-10-01", slot: "上午",
                                          score: 4, note: "  想談續約  "})
        self.assertEqual(got["status"], forms.SUBMITTED)
        self.assertFalse(got["waitlisted"])
        self.assertFalse(got["updated"])

        stats = await forms.results(self.pool, form_id)
        self.assertEqual(stats["responses"], 1)
        self.assertEqual(stats["submitted"], 1)
        self.assertIsNone(stats["seats_left"], "沒設名額時要是 None，不是一個很大的數字")
        by_id = {q["id"]: q for q in stats["questions"]}
        self.assertEqual(by_id[slot]["counts"], {"上午": 1, "下午": 0})
        self.assertEqual(by_id[score]["average"], 4.0)
        self.assertEqual(by_id[note]["answers"], ["想談續約"], "文字答案要去掉前後空白")
        self.assertEqual(by_id[day]["answers"], ["2026-10-01"])

    async def test_multi_choice_counts_every_pick(self):
        form_id = await forms.create_form(
            self.pool, tenant_id=self.brand_a, slug="interest",
            kind=forms.SURVEY, status=forms.OPEN)
        qid = await forms.add_question(
            self.pool, form_id=form_id, kind=forms.MULTI,
            prompt="有興趣的品項", options=["茶", "咖啡", "果汁"])
        member_id = await self._member(self.brand_a)
        await forms.submit(self.pool, form_id=form_id, member_id=member_id,
                           answers={qid: ["茶", "果汁"]})
        stats = await forms.results(self.pool, form_id)
        self.assertEqual(stats["questions"][0]["counts"],
                         {"茶": 1, "咖啡": 0, "果汁": 1})

    async def test_a_member_can_list_the_forms_they_filled(self):
        form_id, qid = await self._poll(slug="fav-1")
        other_id, other_q = await self._poll(slug="fav-2")
        member_id = await self._member(self.brand_a)
        await forms.submit(self.pool, form_id=form_id, member_id=member_id,
                           answers={qid: "珍奶"})
        await forms.submit(self.pool, form_id=other_id, member_id=member_id,
                           answers={other_q: "紅茶"})
        filled = await forms.responses_of(self.pool, member_id)
        self.assertEqual({r["slug"] for r in filled}, {"fav-1", "fav-2"})
        self.assertEqual(filled[0]["slug"], "fav-2", "最近填的要排前面")

    # -------------------------------------------------- deny 面（本檔重點）
    async def test_a_required_question_left_blank_is_refused(self):
        """必填漏答如果安靜通過，那份回覆之後永遠分不出是漏答還是當時沒那一題。"""
        form_id, qid = await self._poll(required=True)
        member_id = await self._member(self.brand_a)
        with self.assertRaises(forms.AnswerRejected):
            await forms.submit(self.pool, form_id=form_id, member_id=member_id,
                               answers={})
        # 空字串跟沒送是同一件事，只擋 None 的話空輸入框會通過必填。
        with self.assertRaises(forms.AnswerRejected):
            await forms.submit(self.pool, form_id=form_id, member_id=member_id,
                               answers={qid: "   "})
        self.assertEqual(await forms.responses_of(self.pool, member_id), [],
                         "被拒的提交不該留下半筆回覆")

    async def test_an_option_that_was_never_offered_is_refused(self):
        """答案是顧客可控的輸入：送一個我們沒給過的選項上來是偽造，不是手滑。"""
        form_id, qid = await self._poll()
        member_id = await self._member(self.brand_a)
        with self.assertRaises(forms.AnswerRejected):
            await forms.submit(self.pool, form_id=form_id, member_id=member_id,
                               answers={qid: "免費招待一年"})
        # 子字串不算選項——options 若以 JSON 字串形態參與比對，"珍" 會通過。
        with self.assertRaises(forms.AnswerRejected):
            await forms.submit(self.pool, form_id=form_id, member_id=member_id,
                               answers={qid: "珍"})
        self.assertEqual(await forms.responses_of(self.pool, member_id), [])

    async def test_a_question_number_that_does_not_belong_to_this_form_is_refused(self):
        """不存在的題號代表送件端跟表單版本不同步，或有人在偽造；
        收下來的話統計時只能丟掉，而丟掉時沒人記得它為什麼在那裡。"""
        form_id, qid = await self._poll(slug="mine", required=False)
        _, foreign_q = await self._poll(slug="theirs", required=False)
        member_id = await self._member(self.brand_a)
        with self.assertRaises(forms.AnswerRejected):
            await forms.submit(self.pool, form_id=form_id, member_id=member_id,
                               answers={qid: "珍奶", foreign_q: "紅茶"})

    async def test_a_rating_outside_the_range_is_refused(self):
        """超範圍的評分會把平均值拉成一個沒有人給過的數字，而那個數字會被拿去決策。"""
        form_id = await forms.create_form(
            self.pool, tenant_id=self.brand_a, slug="csat",
            kind=forms.SURVEY, status=forms.OPEN)
        qid = await forms.add_question(
            self.pool, form_id=form_id, kind=forms.RATING,
            prompt="滿意度", options={"min": 1, "max": 5})
        member_id = await self._member(self.brand_a)
        for bad in (0, 6, 99, "10"):
            with self.assertRaises(forms.AnswerRejected, msg=f"{bad} 不該通過"):
                await forms.submit(self.pool, form_id=form_id,
                                   member_id=member_id, answers={qid: bad})
        with self.assertRaises(forms.AnswerRejected):
            await forms.submit(self.pool, form_id=form_id, member_id=member_id,
                               answers={qid: "五分"})
        self.assertEqual(await forms.responses_of(self.pool, member_id), [])

    async def test_a_form_that_is_not_open_yet_is_refused_and_says_why(self):
        """四種收不了件的原因處理方式完全不同，合成一句話客服就只能去後台查。"""
        form_id, qid = await self._poll(status=forms.DRAFT)
        member_id = await self._member(self.brand_a)
        with self.assertRaises(forms.FormNotOpen) as caught:
            await forms.submit(self.pool, form_id=form_id, member_id=member_id,
                               answers={qid: "珍奶"})
        self.assertEqual(caught.exception.reason, "draft")

        later_id, later_q = await self._poll(
            slug="not-yet", opens_at=_ahead(2), closes_at=_ahead(48))
        with self.assertRaises(forms.FormNotOpen) as caught:
            await forms.submit(self.pool, form_id=later_id, member_id=member_id,
                               answers={later_q: "珍奶"})
        self.assertEqual(caught.exception.reason, "not_yet_open")

    async def test_a_form_past_its_deadline_is_refused_and_says_why(self):
        form_id, qid = await self._poll(slug="over", closes_at=_ago(1))
        member_id = await self._member(self.brand_a)
        with self.assertRaises(forms.FormNotOpen) as caught:
            await forms.submit(self.pool, form_id=form_id, member_id=member_id,
                               answers={qid: "珍奶"})
        self.assertEqual(caught.exception.reason, "expired")

        closed_id, closed_q = await self._poll(slug="shut", status=forms.CLOSED)
        with self.assertRaises(forms.FormNotOpen) as caught:
            await forms.submit(self.pool, form_id=closed_id, member_id=member_id,
                               answers={closed_q: "珍奶"})
        self.assertEqual(caught.exception.reason, "closed")

    async def test_a_member_of_another_brand_cannot_submit(self):
        """跨品牌提交若成立，A 家的活動名額會被 B 家的人吃掉，
        而統計數字會把別人家的顧客算進自己的報表。"""
        form_id, qid = await self._poll(tenant_id=self.brand_a)
        stranger = await self._member(self.brand_b)
        with self.assertRaises(forms.FormError):
            await forms.submit(self.pool, form_id=form_id, member_id=stranger,
                               answers={qid: "珍奶"})
        stats = await forms.results(self.pool, form_id)
        self.assertEqual(stats["responses"], 0)

    async def test_a_form_with_no_questions_cannot_take_answers(self):
        """一份沒有題目的表單收到的回覆是空的，而且永遠說不清當時問了什麼。"""
        form_id = await forms.create_form(
            self.pool, tenant_id=self.brand_a, slug="empty",
            kind=forms.SURVEY, status=forms.OPEN)
        member_id = await self._member(self.brand_a)
        with self.assertRaises(forms.FormError):
            await forms.submit(self.pool, form_id=form_id,
                               member_id=member_id, answers={})

    async def test_bad_form_and_question_definitions_are_refused_at_creation(self):
        """出題階段擋掉，否則要等第一位顧客看到一題沒有選項可以按、然後關掉。"""
        with self.assertRaises(forms.FormError):
            await forms.create_form(self.pool, tenant_id=0, slug="x")
        with self.assertRaises(forms.FormError):
            await forms.create_form(self.pool, tenant_id=self.brand_a, slug="  ")
        with self.assertRaises(forms.FormError):
            await forms.create_form(self.pool, tenant_id=self.brand_a,
                                    slug="x", kind="不存在的類型")
        with self.assertRaises(forms.FormError):
            await forms.create_form(self.pool, tenant_id=self.brand_a,
                                    slug="x", capacity=0)
        with self.assertRaises(forms.FormError):
            await forms.create_form(self.pool, tenant_id=self.brand_a, slug="x",
                                    opens_at=_ahead(5), closes_at=_ahead(1))
        form_id, _ = await self._poll(slug="defs")
        with self.assertRaises(forms.FormError):
            await forms.add_question(self.pool, form_id=form_id,
                                     kind=forms.SINGLE, prompt="只有一個選項",
                                     options=["唯一"])
        with self.assertRaises(forms.FormError):
            await forms.add_question(self.pool, form_id=form_id,
                                     kind=forms.SINGLE, prompt="重複選項",
                                     options=["A", "A"])
        with self.assertRaises(forms.FormError):
            await forms.add_question(self.pool, form_id=form_id,
                                     kind=forms.TEXT, prompt="文字題不吃選項",
                                     options=["A", "B"])
        with self.assertRaises(forms.FormError):
            await forms.add_question(self.pool, form_id=999_999_999,
                                     kind=forms.TEXT, prompt="表單不存在")

    # --------------------------------------------------------- 名額與候補
    async def test_the_third_person_for_two_seats_goes_on_the_waitlist(self):
        """規格 §10 明列候補名單：退件的人不會再回來填第二次，
        而報名的到場率從來不是 100%，主辦方要的正是一份可以往下叫的隊伍。"""
        form_id, qid = await self._poll(slug="event", capacity=2)
        first, second, third = [await self._member(self.brand_a) for _ in range(3)]

        got_first = await forms.submit(self.pool, form_id=form_id, member_id=first,
                                       answers={qid: "珍奶"})
        got_second = await forms.submit(self.pool, form_id=form_id, member_id=second,
                                        answers={qid: "紅茶"})
        got_third = await forms.submit(self.pool, form_id=form_id, member_id=third,
                                       answers={qid: "珍奶"})

        self.assertEqual(got_first["status"], forms.SUBMITTED)
        self.assertEqual(got_second["status"], forms.SUBMITTED)
        self.assertEqual(got_third["status"], forms.WAITLISTED)
        # 回傳值要說得出來，呼叫端不必再查一次——
        # 「不知道自己上了沒」是報名流程最糟的體驗。
        self.assertFalse(got_second["waitlisted"])
        self.assertTrue(got_third["waitlisted"])

        stats = await forms.results(self.pool, form_id)
        self.assertEqual((stats["submitted"], stats["waitlisted"]), (2, 1))
        self.assertEqual(stats["seats_left"], 0)
        self.assertEqual(stats["questions"][0]["counts"], {"珍奶": 2, "紅茶": 1},
                         "候補者的意見仍然是意見，統計要算進去")

    async def test_editing_an_answer_never_changes_who_got_a_seat(self):
        """正取改答案不該被別人擠成候補；候補改答案也不該插隊變正取——
        遞補順序是先來先排，不是誰最後動過。"""
        form_id, qid = await self._poll(slug="event", capacity=1)
        holder = await self._member(self.brand_a)
        latecomer = await self._member(self.brand_a)
        await forms.submit(self.pool, form_id=form_id, member_id=holder,
                           answers={qid: "珍奶"})
        await forms.submit(self.pool, form_id=form_id, member_id=latecomer,
                           answers={qid: "珍奶"})

        again = await forms.submit(self.pool, form_id=form_id, member_id=holder,
                                   answers={qid: "紅茶"})
        self.assertEqual(again["status"], forms.SUBMITTED, "正取改答案不該掉出名額")
        moved = await forms.submit(self.pool, form_id=form_id, member_id=latecomer,
                                   answers={qid: "紅茶"})
        self.assertEqual(moved["status"], forms.WAITLISTED, "候補改答案不該插隊")

    # --------------------------------------------------------------- 冪等
    async def test_submitting_twice_updates_the_answer_instead_of_adding_a_vote(self):
        """沒有 UNIQUE (form_id, member_id)，一場投票只要有人手滑點兩次就贏了。"""
        form_id, qid = await self._poll()
        member_id = await self._member(self.brand_a)
        first = await forms.submit(self.pool, form_id=form_id, member_id=member_id,
                                   answers={qid: "珍奶"})
        second = await forms.submit(self.pool, form_id=form_id, member_id=member_id,
                                    answers={qid: "紅茶"})
        self.assertEqual(first["response_id"], second["response_id"])
        self.assertFalse(first["updated"])
        self.assertTrue(second["updated"])

        stats = await forms.results(self.pool, form_id)
        self.assertEqual(stats["responses"], 1, "回覆數不變")
        self.assertEqual(stats["questions"][0]["counts"], {"珍奶": 0, "紅茶": 1},
                         "內容要是新的那一份")

    async def test_creating_the_same_form_twice_returns_the_same_form(self):
        first = await forms.create_form(
            self.pool, tenant_id=self.brand_a, slug="fav", title="中文標題",
            kind=forms.POLL, status=forms.OPEN)
        second = await forms.create_form(
            self.pool, tenant_id=self.brand_a, slug=" FAV ", title="英文預設名",
            kind=forms.POLL)
        self.assertEqual(first, second, "大小寫與空白不該生出第二份表單")
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT count(*) OVER () AS n, title, status FROM forms "
                "WHERE tenant_id=$1", self.brand_a)
        self.assertEqual(row["n"], 1)
        self.assertEqual(row["title"], "中文標題")
        self.assertEqual(row["status"], forms.OPEN,
                         "第二次初始化不該把正在收件的表單推回 draft")

    async def test_the_same_slug_in_two_brands_stays_two_separate_forms(self):
        a_form = await forms.create_form(
            self.pool, tenant_id=self.brand_a, slug="fav", kind=forms.POLL)
        b_form = await forms.create_form(
            self.pool, tenant_id=self.brand_b, slug="fav", kind=forms.POLL)
        self.assertNotEqual(a_form, b_form)

    # --------------------------------------------------- 完成後自動貼標
    async def test_finishing_the_form_attaches_the_tag(self):
        """規格 §10「完成後自動貼標」：這是表單接回分眾與群發的那一條線。"""
        await member_tags.create_tag(
            self.pool, tenant_id=self.brand_a, slug="joined-event",
            name="報名過活動", category=member_tags.CAMPAIGN)
        form_id, qid = await self._poll(slug="event", tag="joined-event")
        member_id = await self._member(self.brand_a)

        got = await forms.submit(self.pool, form_id=form_id, member_id=member_id,
                                 answers={qid: "珍奶"})
        self.assertTrue(got["tagged"])
        tags = await member_tags.tags_of(self.pool, member_id)
        self.assertEqual([t["slug"] for t in tags], ["joined-event"])
        self.assertEqual(tags[0]["source"], "form:event",
                         "要留得下線索，否則日後撤不掉這批標")

    async def test_a_waitlisted_person_is_not_tagged_as_signed_up(self):
        """標籤最常見的用途是「發訊息給這群人」。把候補者混進已報名名單，
        代價是活動當天多來一群沒有座位的人。"""
        await member_tags.create_tag(
            self.pool, tenant_id=self.brand_a, slug="joined-event")
        form_id, qid = await self._poll(slug="event", capacity=1, tag="joined-event")
        winner = await self._member(self.brand_a)
        waiter = await self._member(self.brand_a)
        await forms.submit(self.pool, form_id=form_id, member_id=winner,
                           answers={qid: "珍奶"})
        got = await forms.submit(self.pool, form_id=form_id, member_id=waiter,
                                 answers={qid: "珍奶"})
        self.assertTrue(got["waitlisted"])
        self.assertIsNone(got["tagged"], "沒有嘗試貼標時是 None，不是 False")
        self.assertEqual(await member_tags.tags_of(self.pool, waiter), [])

    async def test_a_tag_that_vanished_later_does_not_throw_away_the_answer(self):
        """回覆是顧客給的，標籤是我們自己的方便，不能拿前者去賠後者。
        但也不能安靜——結果要出現在回傳值裡，否則後台會以為標籤在長。

        2026-09-07 起 create_form 會擋掉「這個品牌沒有這個標籤」，所以這個
        壞掉的狀態不再能從建立端點做出來。但它仍然做得出來，而且是最實際的
        那一種：標籤在表單設定好**之後**才被刪掉或改名。所以這裡照著那條路
        重現——先用真的標籤建表單，再把標籤刪掉。
        （擋在設定當下的那道關卡自己有 deny 面測試，見下一條。）
        """
        await member_tags.create_tag(self.pool, tenant_id=self.brand_a,
                                     slug="joined-event", name="報名過活動")
        form_id, qid = await self._poll(slug="event", tag="joined-event")
        async with self.pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM member_tags WHERE tenant_id = $1 AND slug = $2",
                self.brand_a, "joined-event")
        member_id = await self._member(self.brand_a)
        got = await forms.submit(self.pool, form_id=form_id, member_id=member_id,
                                 answers={qid: "珍奶"})
        self.assertEqual(got["status"], forms.SUBMITTED)
        self.assertFalse(got["tagged"], "貼標失敗要看得見")
        stats = await forms.results(self.pool, form_id)
        self.assertEqual(stats["responses"], 1, "回覆不該被貼標失敗連坐")

    async def test_a_form_cannot_be_set_up_with_another_brands_tag(self):
        """完成標籤必須是這份表單自己品牌的標籤。

        為什麼要在設定的當下擋：貼標失敗是**每一份**回覆各失敗一次，
        而它留下的痕跡只有一行 warning——後台看到的是「這個活動的標籤
        一直是空的」，跟「還沒有人填」分不出來。等到有人察覺，活動已經辦完。

        b 品牌真的有這個標籤，a 品牌沒有：所以擋下來的理由必須是「跨品牌」，
        不是「打錯字」。用一個誰都沒有的 slug 測的話，把檢查寫成
        「slug 必須非空」也會過。
        """
        await member_tags.create_tag(self.pool, tenant_id=self.brand_b,
                                     slug="their-event", name="隔壁的報名")
        with self.assertRaises(forms.FormError) as caught:
            await self._poll(slug="cross", tenant_id=self.brand_a, tag="their-event")
        self.assertIn("their-event", str(caught.exception),
                      "擋下來卻不說是哪個標籤，使用者只會再選一次同一個")
        async with self.pool.acquire() as conn:
            self.assertIsNone(
                await conn.fetchval(
                    "SELECT id FROM forms WHERE tenant_id = $1 AND slug = $2",
                    self.brand_a, "cross"),
                "被擋下來了卻還是留了一份半成品表單")

    async def test_the_completion_tag_can_be_fixed_without_rebuilding_the_form(self):
        """選錯標籤的救法不該是「刪掉整份表單連題目重建」。

        改標籤只影響**下一個**填完的人，既有回覆一個欄位都不會動——
        這正是它跟題目不同、可以事後改的理由。
        """
        await member_tags.create_tag(self.pool, tenant_id=self.brand_a, slug="first")
        await member_tags.create_tag(self.pool, tenant_id=self.brand_a, slug="second")
        form_id, qid = await self._poll(slug="fixable", tag="first")
        member_id = await self._member(self.brand_a)
        await forms.submit(self.pool, form_id=form_id, member_id=member_id,
                           answers={qid: "珍奶"})

        await forms.set_completion_tag(self.pool, form_id=form_id,
                                       completion_tag_slug="second")
        later = await self._member(self.brand_a)
        got = await forms.submit(self.pool, form_id=form_id, member_id=later,
                                 answers={qid: "紅茶"})
        self.assertTrue(got["tagged"])
        self.assertEqual([t["slug"] for t in
                          await member_tags.tags_of(self.pool, later)], ["second"])
        self.assertEqual([t["slug"] for t in
                          await member_tags.tags_of(self.pool, member_id)], ["first"],
                         "改標籤把先前那個人身上的標籤也換掉了，那是改歷史")

        await forms.set_completion_tag(self.pool, form_id=form_id,
                                       completion_tag_slug=None)
        async with self.pool.acquire() as conn:
            self.assertIsNone(await conn.fetchval(
                "SELECT completion_tag_slug FROM forms WHERE id = $1", form_id))

    async def test_the_completion_tag_cannot_be_changed_to_another_brands_tag(self):
        """事後改標籤是同一個洞的另一個入口，所以走同一道關卡。"""
        await member_tags.create_tag(self.pool, tenant_id=self.brand_a, slug="ours")
        await member_tags.create_tag(self.pool, tenant_id=self.brand_b, slug="theirs")
        form_id, _qid = await self._poll(slug="guarded", tag="ours")
        with self.assertRaises(forms.FormError):
            await forms.set_completion_tag(self.pool, form_id=form_id,
                                           completion_tag_slug="theirs")
        async with self.pool.acquire() as conn:
            self.assertEqual(
                await conn.fetchval(
                    "SELECT completion_tag_slug FROM forms WHERE id = $1", form_id),
                "ours", "被擋下來了，但欄位已經被改掉了")

    # --------------------------------------------------------------- 投票
    async def test_a_poll_counts_three_for_a_and_one_for_b(self):
        form_id, qid = await self._poll(slug="vote")
        for _ in range(3):
            await forms.submit(self.pool, form_id=form_id,
                               member_id=await self._member(self.brand_a),
                               answers={qid: "珍奶"})
        await forms.submit(self.pool, form_id=form_id,
                           member_id=await self._member(self.brand_a),
                           answers={qid: "紅茶"})
        stats = await forms.results(self.pool, form_id)
        self.assertEqual(stats["responses"], 4)
        self.assertEqual(stats["questions"][0]["counts"], {"珍奶": 3, "紅茶": 1})
        self.assertEqual(stats["questions"][0]["answered"], 4)

    async def test_an_option_nobody_picked_still_shows_up_as_zero(self):
        """「這個選項零票」是有用的結論，「沒有這個選項」看起來像出題出漏了。"""
        form_id, qid = await self._poll(slug="vote")
        await forms.submit(self.pool, form_id=form_id,
                           member_id=await self._member(self.brand_a),
                           answers={qid: "珍奶"})
        stats = await forms.results(self.pool, form_id)
        self.assertEqual(stats["questions"][0]["counts"]["紅茶"], 0)

    async def test_an_unbounded_read_is_refused(self):
        form_id, _ = await self._poll()
        member_id = await self._member(self.brand_a)
        with self.assertRaises(forms.FormError):
            await forms.results(self.pool, form_id, limit=forms.MAX_PAGE + 1)
        with self.assertRaises(forms.FormError):
            await forms.responses_of(self.pool, member_id, limit=0)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
