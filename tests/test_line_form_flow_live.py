"""LINE 原生多輪收答，端到端：真 PostgreSQL、真 Store、真通道函式（2026-09-07）。

顧客端填表單在這之前沒有任何入口。這一檔守的是：按一顆按鈕開始 → 一題一題答 →
既有的 forms.submit 落地（名額、候補、一人一筆、完成貼標全部沿用）——而且
抽獎報名與生日收集這兩條線「顧客填得到就自動活」不是推論，各驗一條。

  1. 開始：回第一題、選項變快速回覆、還沒有任何回覆列。
  2. 答完：form_responses 一列 submitted、完成標籤貼上、狀態清掉。
  3. 名額 1 的第二個人：候補、不貼標（沿用 submit 的規則）。
  4. 中途取消：0 列、狀態清掉。
  5. 答錯：同一題重問、狀態不前進。
  6. 品牌牆：隔壁品牌的表單代號從這個帳號按進來＝「不開放」，跟不存在同一句。
  7. 客服留言進行中：不啟動表單。
  8. 到期：答到一半隔天回來，收到的不是第四題；清掉並記 form_abandon 事件。
  9. 抽獎：關閉的不收；開著的答完就在報名表上多一筆。
 10. 生日：月／日兩題答完，collect_from_form 收得到 (3, 5)。

跟既有的 line 測試一樣直接呼叫 _handle_event／_start_form_flow、把 reply 換成 AsyncMock；
但 store 是真的 Store（假 store 對「表單狀態存哪」沒有意見）。
"""
import datetime as dt
import pathlib
import sys
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import birthdays, form_flow, forms, lottery, member_tags  # noqa: E402
from app.channels import line_channel  # noqa: E402
from app.store import Store  # noqa: E402
from app.tenants import Tenant  # noqa: E402


class LineFormFlowTests(IsolatedSchemaTestCase):
    WHAT = "LINE 原生多輪收答（開始、答完落地貼標、候補、取消、答錯、品牌牆、留言優先、到期、抽獎、生日）"
    PREFIX = "lineform"
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "027-forms.sql", "035-lottery.sql",
                        "036-member-birthday.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"lf-{stamp}", f"表單流程測試服務 {stamp}")
            self.mine = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"mineonly{stamp}", "我家品牌", sid)
            self.theirs = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"nextdoor{stamp}", "隔壁品牌", sid)
        self.tenant = Tenant(id=self.mine, slug=f"mineonly{stamp}", name="我家品牌")
        self.store = Store(self.pool)
        self.app = SimpleNamespace(state=SimpleNamespace(
            store=self.store, pool=self.pool, core=None, media_tasks=set(), inflight={}))
        # 報名表：兩題（單選必填、文字選填），填完貼「signed」。標籤要先存在（表單建立時會驗）。
        await member_tags.create_tag(self.pool, tenant_id=self.mine, slug="signed", name="已報名")
        self.form_id = await self._signup_form("sep-signup")
        self.sent = AsyncMock(return_value=True)
        self._patch = patch.object(line_channel, "reply", new=self.sent)
        self._patch.start()

    async def asyncTearDown(self):
        self._patch.stop()
        await super().asyncTearDown()

    # ------------------------------------------------------------- 種資料
    async def _signup_form(self, slug: str, *, tenant_id=None, capacity=None,
                           status=forms.OPEN, tag="signed") -> int:
        form_id = await forms.create_form(
            self.pool, tenant_id=tenant_id or self.mine, slug=slug, title="九月講座報名",
            kind=forms.SIGNUP, status=status, capacity=capacity, completion_tag_slug=tag)
        await forms.add_question(self.pool, form_id=form_id, kind=forms.SINGLE,
                                 prompt="想聽哪一場？", options=["上午場", "下午場"], required=True)
        await forms.add_question(self.pool, form_id=form_id, kind=forms.TEXT,
                                 prompt="還有什麼想說的", required=False)
        return form_id

    # ------------------------------------------------------------- 驅動
    def _last_reply(self) -> tuple[str, list[str]]:
        args = self.sent.await_args.args
        return args[1], (args[3] if len(args) > 3 else [])

    async def _press(self, user: str, data: str) -> tuple[str, list[str]]:
        handled, reply = await self._press_raw(user, data)
        self.assertTrue(handled, "這顆按鈕該被當成表單入口")
        return reply

    async def _press_raw(self, user: str, data: str):
        """回 (有沒有被當成表單入口, 最後一則回覆)。負面案例要驗「沒被當成」。"""
        event = {"type": "postback", "source": {"userId": user},
                 "postback": {"data": data}, "replyToken": "R1"}
        handled = await line_channel._start_form_flow(self.app, self.tenant, event, "token", 0)
        return handled, (self._last_reply() if self.sent.await_args else ("", []))

    async def _say(self, user: str, text: str) -> tuple[str, list[str]]:
        event = {"type": "message", "source": {"userId": user},
                 "message": {"type": "text", "text": text}, "replyToken": "R2"}
        await line_channel._handle_event(self.app, event, self.tenant, "token")
        return self._last_reply()

    async def _member_id(self, user: str) -> int | None:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT id FROM members WHERE tenant_id=$1 AND external_user_id=$2", self.mine, user)

    async def _responses(self, form_id: int) -> list[dict]:
        async with self.pool.acquire() as conn:
            return [dict(r) for r in await conn.fetch(
                "SELECT member_id, status, answers FROM form_responses WHERE form_id=$1", form_id)]

    async def _flow(self, user: str):
        conv = await self.store.get_or_create_conversation(self.mine, "line", user)
        return await self.store.get_form_flow(conv["id"])

    async def _slugs(self, user: str) -> list[str]:
        member_id = await self._member_id(user)
        return sorted(t["slug"] for t in await member_tags.tags_of(self.pool, member_id)) if member_id else []

    # ------------------------------------------------------------- 1. 開始
    async def test_a_pressing_the_button_starts_with_the_first_question(self):
        text, options = await self._press("U1", "action=form&form=sep-signup")
        self.assertIn("共 2 題", text)
        self.assertIn("第 1／2 題：想聽哪一場", text)
        self.assertEqual(options, ["上午場", "下午場", form_flow.CANCEL_LABEL])
        state = await self._flow("U1")
        self.assertIsNotNone(state)
        self.assertEqual(state["member_id"], await self._member_id("U1"), "member_id 一開始就要拿到")
        self.assertEqual(await self._responses(self.form_id), [])

    # --------------------------------------------- 1b. 選單按鈕的簡寫入口
    async def test_a_a_dotted_action_code_is_a_form_entry(self):
        """圖文選單的按鈕只填得了一個動作代號，所以 `form.<表單代號>` 就是入口。
        ⚠️ 突變要打的那條：拿掉 `_form_entry` 的點號簡寫分支，這裡必須紅。"""
        text, options = await self._press("U1", "action=form.sep-signup&menu=m1&i=0")
        self.assertIn("第 1／2 題：想聽哪一場", text)
        self.assertEqual(options, ["上午場", "下午場", form_flow.CANCEL_LABEL])
        self.assertIsNotNone(await self._flow("U1"))

    async def test_a_a_dotted_lottery_code_works_the_same_way(self):
        entry_form = await self._signup_form("draw-entry2", tag=None)
        lottery_id = await lottery.create_lottery(
            self.pool, tenant_id=self.mine, slug="autumn-draw", name="秋日抽獎",
            prize="保養套組", winner_count=1, entry_form_id=entry_form, created_by="tester")
        await lottery.open_entries(self.pool, lottery_id)
        text, _ = await self._press("U1", "action=lottery.autumn-draw&menu=m1&i=1")
        self.assertIn("第 1／2 題", text)
        await self._say("U1", "上午場")
        text, _ = await self._say("U1", form_flow.SKIP_LABEL)
        self.assertIn("已送出", text)
        self.assertEqual([e["member_id"] for e in await lottery.entrants(self.pool, lottery_id)],
                         [await self._member_id("U1")])

    async def test_a_an_ordinary_menu_button_does_not_start_a_form(self):
        """⚠️ 突變要打的那條：簡寫分支不檢查點號前面是 form/lottery，這裡必須紅
        （任何 `x.y` 動作代號都會變成表單入口）。"""
        for data in ("action=coupon&menu=m1&i=2", "action=x.y&menu=m1&i=3",
                     "action=formfoo&menu=m1&i=4"):
            handled, _ = await self._press_raw("U1", data)
            self.assertFalse(handled, f"{data} 不是表單入口，不該被攔下來")
        self.assertIsNone(await self._flow("U1"), "一般選單按鈕不該留下表單流程狀態")

    async def test_a_both_kinds_of_wrong_slug_get_an_answer_not_silence(self):
        """空代號與打錯代號是同一種錯（表單代號沒填對），兩個都要有話說。
        沉默那一種看起來最像正常按鈕，而它其實什麼都不會發生。
        ⚠️ 突變要打的那條：空 slug 回 None（掉回一般按鈕那條路），這裡必須紅。"""
        empty_handled, (empty_text, _) = await self._press_raw("U1", "action=form.&menu=m1&i=0")
        typo_handled, (typo_text, _) = await self._press_raw("U1", "action=form.no-such-form&menu=m1&i=0")
        self.assertTrue(empty_handled and typo_handled)
        self.assertEqual(empty_text, line_channel._FORM_NOT_AVAILABLE)
        self.assertEqual(typo_text, line_channel._FORM_NOT_AVAILABLE)
        self.assertEqual(empty_text, typo_text, "兩種打錯要得到同一句話，不能一個沉默")
        self.assertIsNone(await self._flow("U1"))
        self.assertEqual(await self._responses(self.form_id), [])

    async def test_a_a_dotted_code_from_another_brand_is_not_available(self):
        """⚠️ deny 面：`_FORM_BY_SLUG` 的品牌牆拿掉，這裡必須紅。"""
        await member_tags.create_tag(self.pool, tenant_id=self.theirs, slug="signed")
        await self._signup_form("theirs-dotted", tenant_id=self.theirs)
        text, _ = await self._press("U1", "action=form.theirs-dotted&menu=m1&i=0")
        self.assertEqual(text, line_channel._FORM_NOT_AVAILABLE)
        self.assertIsNone(await self._flow("U1"))

    # ------------------------------------------------------------- 2. 答完落地
    async def test_b_answering_everything_lands_in_form_responses_and_tags(self):
        """⚠️ 突變要打的那條：complete 時不呼叫 submit（只回「已送出」），這裡必須紅。"""
        await self._press("U1", "action=form&form=sep-signup")
        text, options = await self._say("U1", "下午場")
        self.assertIn("第 2／2 題", text)
        self.assertIn(form_flow.SKIP_LABEL, options)
        text, options = await self._say("U1", "希望有停車位")
        self.assertIn("已送出", text)
        self.assertEqual(options, [])
        rows = await self._responses(self.form_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], forms.SUBMITTED)
        self.assertEqual(rows[0]["member_id"], await self._member_id("U1"))
        self.assertEqual(await self._slugs("U1"), ["signed"], "完成貼標要沿用 submit 的規則")
        self.assertIsNone(await self._flow("U1"), "答完狀態要清掉")

    # ------------------------------------------------------------- 3. 候補
    async def test_c_the_second_person_on_a_one_seat_form_is_waitlisted_without_a_tag(self):
        form_id = await self._signup_form("one-seat", capacity=1)
        for user in ("U1", "U2"):
            await self._press(user, "action=form&form=one-seat")
            await self._say(user, "上午場")
            text, _ = await self._say(user, form_flow.SKIP_LABEL)
        self.assertIn("候補", text)
        rows = {r["member_id"]: r["status"] for r in await self._responses(form_id)}
        self.assertEqual(rows[await self._member_id("U1")], forms.SUBMITTED)
        self.assertEqual(rows[await self._member_id("U2")], forms.WAITLISTED)
        self.assertEqual(await self._slugs("U1"), ["signed"])
        self.assertEqual(await self._slugs("U2"), [], "候補不貼標（活動當天多來一群沒座位的人）")

    # ------------------------------------------------------------- 4. 取消
    async def test_d_cancelling_midway_writes_nothing(self):
        """⚠️ 突變要打的那條：取消也送出，這裡必須紅。"""
        await self._press("U1", "action=form&form=sep-signup")
        await self._say("U1", "上午場")
        text, _ = await self._say("U1", form_flow.CANCEL_LABEL)
        self.assertIn("沒有送出", text)
        self.assertEqual(await self._responses(self.form_id), [])
        self.assertIsNone(await self._flow("U1"))
        self.assertEqual(await self._slugs("U1"), [])

    # ------------------------------------------------------------- 5. 答錯
    async def test_e_a_wrong_answer_reasks_and_does_not_advance(self):
        await self._press("U1", "action=form&form=sep-signup")
        text, options = await self._say("U1", "晚上場")
        self.assertIn("沒有 '晚上場' 這個選項", text)
        self.assertIn("第 1／2 題", text)
        self.assertEqual(options, ["上午場", "下午場", form_flow.CANCEL_LABEL])
        self.assertEqual((await self._flow("U1"))["idx"], 0)

    # ------------------------------------------------------------- 6. 品牌牆
    async def test_f_another_brands_form_is_not_available_from_here(self):
        """⚠️ deny 面：_FORM_BY_SLUG 的 tenant_id 條件拿掉，這裡必須紅（會開始問隔壁的題）。"""
        await member_tags.create_tag(self.pool, tenant_id=self.theirs, slug="signed")
        await self._signup_form("theirs-only", tenant_id=self.theirs)
        text, options = await self._press("U1", "action=form&form=theirs-only")
        self.assertEqual(text, line_channel._FORM_NOT_AVAILABLE)
        self.assertEqual(options, [])
        self.assertIsNone(await self._flow("U1"))
        # 不存在的表單：同一句話。
        text, _ = await self._press("U1", "action=form&form=no-such-form")
        self.assertEqual(text, line_channel._FORM_NOT_AVAILABLE)
        # 草稿：說「還沒開放」，也不開始。
        await self._signup_form("still-draft", status=forms.DRAFT)
        text, _ = await self._press("U1", "action=form&form=still-draft")
        self.assertIn("還沒開放", text)
        self.assertIsNone(await self._flow("U1"))

    # ------------------------------------------------------------- 7. 留言優先
    async def test_g_a_form_does_not_start_while_a_handoff_is_being_filled(self):
        conv = await self.store.get_or_create_conversation(self.mine, "line", "U1")
        await self.store.set_handoff_flow(conv["id"], {"step": "contact_bundle", "reason": "user_request"})
        text, _ = await self._press("U1", "action=form&form=sep-signup")
        self.assertIn("留言", text)
        self.assertIsNone(await self._flow("U1"))

    # ------------------------------------------------------------- 8. 到期
    async def test_h_an_abandoned_form_is_cleared_the_next_day_and_recorded(self):
        """⚠️ 突變要打的那條：通道層不看 is_expired，隔天傳「選單」會收到第二題，這裡必須紅。"""
        await self._press("U1", "action=form&form=sep-signup")
        await self._say("U1", "上午場")
        conv = await self.store.get_or_create_conversation(self.mine, "line", "U1")
        stale = dict(await self.store.get_form_flow(conv["id"]))
        stale["started_at"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=25)).isoformat()
        await self.store.set_form_flow(conv["id"], stale)
        text, _ = await self._say("U1", "選單")
        self.assertNotIn("第 2／2 題", text, "隔天回來不該收到第二題")
        self.assertIsNone(await self._flow("U1"))
        self.assertEqual(await self._responses(self.form_id), [])
        async with self.pool.acquire() as conn:
            abandoned = await conn.fetch(
                "SELECT source FROM member_events WHERE tenant_id=$1 AND event_type=$2",
                self.mine, line_channel.FORM_ABANDON_EVENT)
        self.assertEqual([r["source"] for r in abandoned], ["form:sep-signup"],
                         "放棄要留事件，不然跟從沒開始長得一樣")

    # ------------------------------------------------------------- 9. 抽獎
    async def test_i_lottery_entry_goes_through_the_same_flow(self):
        entry_form = await self._signup_form("draw-entry", tag=None)
        lottery_id = await lottery.create_lottery(
            self.pool, tenant_id=self.mine, slug="summer-draw", name="夏日抽獎",
            prize="保養套組一組", winner_count=1, entry_form_id=entry_form, created_by="tester")
        # 還沒開放報名：按了也不開始。
        text, _ = await self._press("U1", "action=lottery&lottery=summer-draw")
        self.assertIn("不收報名", text)
        self.assertIsNone(await self._flow("U1"))
        await lottery.open_entries(self.pool, lottery_id)
        text, options = await self._press("U1", "action=lottery&lottery=summer-draw")
        self.assertIn("第 1／2 題", text)
        await self._say("U1", "上午場")
        text, _ = await self._say("U1", form_flow.SKIP_LABEL)
        self.assertIn("已送出", text)
        rows = await self._responses(entry_form)
        self.assertEqual([r["status"] for r in rows], [forms.SUBMITTED])
        entrants = await lottery.entrants(self.pool, lottery_id)
        self.assertEqual([e["member_id"] for e in entrants], [await self._member_id("U1")],
                         "報名表上有一筆＝抽獎名單上有他")

    # ------------------------------------------------------------- 10. 生日
    async def test_j_birthday_collection_works_once_customers_can_fill_the_form(self):
        form_id = await forms.create_form(
            self.pool, tenant_id=self.mine, slug="birthday", title="完善資料",
            kind=forms.SURVEY, status=forms.OPEN)
        month_q = await forms.add_question(
            self.pool, form_id=form_id, kind=forms.SINGLE, prompt="生日月份",
            options=[str(m) for m in range(1, 13)], required=True)
        day_q = await forms.add_question(
            self.pool, form_id=form_id, kind=forms.SINGLE, prompt="生日日期",
            options=[str(d) for d in range(1, 32)], required=True)
        text, options = await self._press("U1", "action=form&form=birthday")
        self.assertEqual(len(options), 13, "12 個月＋取消剛好塞滿 13 顆快速回覆")
        text, options = await self._say("U1", "3")
        self.assertIn("31. 31", text, "31 天放不進快速回覆，改編號清單")
        self.assertEqual(options, [form_flow.CANCEL_LABEL])
        text, _ = await self._say("U1", "5")
        self.assertIn("已送出", text)
        outcome = await birthdays.collect_from_form(
            self.pool, form_id=form_id, month_question_id=month_q, day_question_id=day_q)
        self.assertEqual(outcome["filled"], 1)
        stored = await birthdays.birthday_of(self.pool, await self._member_id("U1"), tenant_id=self.mine)
        self.assertEqual((stored["birth_month"], stored["birth_day"]), (3, 5))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
