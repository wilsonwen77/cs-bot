"""LINE 原生多輪收答的狀態機（純函式，不碰資料庫）。

守的是「顧客在聊天室裡一題一題答，答案跟網頁送件過同一套驗證」：
  1. 答對才前進，答錯同一題重問、附理由，狀態不動。
  2. 取消在任何一題都有效，答案丟掉。
  3. 沒答完超過時限視為放棄（handoff_flow 沒有這個，這裡不重蹈）。
  4. 快速回覆放不下就印編號清單，編號與全文都收。
題目的形狀照 forms._load_questions 回的 dict（options 已解成 Python 物件）。
"""
import datetime as dt
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import form_flow, forms  # noqa: E402


def q(qid, kind, prompt, options=None, required=True, position=None):
    return {"id": qid, "position": position or qid, "kind": kind, "prompt": prompt,
            "options": options if options is not None else [], "required": required}


FORM = {"id": 7, "slug": "sep-signup", "title": "九月講座報名"}
QUESTIONS = [
    q(1, forms.SINGLE, "想聽哪一場？", ["上午場", "下午場"]),
    q(2, forms.MULTI, "有興趣的主題（可多選）", ["鞋墊保養", "App 教學", "補助申請"]),
    q(3, forms.RATING, "對上次活動的滿意度", {"min": 1, "max": 5}, required=False),
    q(4, forms.TEXT, "還有什麼想說的", required=False),
]
NOW = dt.datetime(2026, 9, 7, 10, 0, tzinfo=dt.timezone.utc)


class StartTests(unittest.TestCase):
    def test_start_asks_the_first_question_with_choices_as_quick_replies(self):
        result = form_flow.start(FORM, QUESTIONS, member_id=42, now=NOW)
        self.assertEqual(result.state["step"], "answering")
        self.assertEqual(result.state["idx"], 0)
        self.assertEqual(result.state["member_id"], 42, "member_id 一開始就要在狀態裡")
        self.assertEqual(result.state["answers"], {})
        self.assertIn("共 4 題", result.text)
        self.assertIn("想聽哪一場", result.text)
        self.assertEqual(result.options, ["上午場", "下午場", form_flow.CANCEL_LABEL])
        self.assertFalse(result.complete)

    def test_a_form_without_questions_does_not_start(self):
        result = form_flow.start(FORM, [], member_id=42, now=NOW)
        self.assertEqual(result.state, form_flow.IDLE)

    def test_lottery_id_rides_along_in_the_state(self):
        result = form_flow.start(FORM, QUESTIONS, member_id=42, now=NOW, lottery_id=3)
        self.assertEqual(result.state["lottery_id"], 3)


class AdvanceTests(unittest.TestCase):
    def setUp(self):
        self.state = form_flow.start(FORM, QUESTIONS, member_id=42, now=NOW).state

    def test_a_valid_single_choice_moves_to_the_next_question(self):
        result = form_flow.advance(QUESTIONS, self.state, "下午場")
        self.assertEqual(result.state["idx"], 1)
        self.assertEqual(result.state["answers"], {"1": "下午場"}, "key 要是字串題號（JSONB）")
        self.assertIn("有興趣的主題", result.text)
        self.assertIn(form_flow.DONE_LABEL, result.options)

    def test_a_wrong_single_choice_reasks_the_same_question(self):
        """⚠️ 突變要打的那條：略過 _check_one 直接存，這裡必須紅。"""
        result = form_flow.advance(QUESTIONS, self.state, "晚上場")
        self.assertEqual(result.state["idx"], 0, "答錯不能前進")
        self.assertEqual(result.state["answers"], {})
        self.assertIn("沒有 '晚上場' 這個選項", result.text)
        self.assertIn("想聽哪一場", result.text, "要重問同一題")

    def test_b_multi_accumulates_toggles_and_finishes(self):
        s1 = form_flow.advance(QUESTIONS, self.state, "上午場").state
        s2 = form_flow.advance(QUESTIONS, s1, "鞋墊保養")
        self.assertEqual(s2.state["idx"], 1, "複選按一項不前進")
        self.assertEqual(s2.state["picks"], ["鞋墊保養"])
        self.assertIn("目前已選：鞋墊保養", s2.text)
        s3 = form_flow.advance(QUESTIONS, s2.state, "補助申請")
        s4 = form_flow.advance(QUESTIONS, s3.state, "鞋墊保養")   # 再按一次＝取消勾選
        self.assertEqual(s4.state["picks"], ["補助申請"])
        done = form_flow.advance(QUESTIONS, s4.state, form_flow.DONE_LABEL)
        self.assertEqual(done.state["idx"], 2)
        self.assertEqual(done.state["answers"]["2"], ["補助申請"])
        self.assertEqual(done.state["picks"], [], "進下一題要清掉暫存的勾選")

    def test_b_multi_required_refuses_to_finish_empty(self):
        s1 = form_flow.advance(QUESTIONS, self.state, "上午場").state
        result = form_flow.advance(QUESTIONS, s1, form_flow.DONE_LABEL)
        self.assertEqual(result.state["idx"], 1)
        self.assertIn("還沒選任何一項", result.text)

    def test_c_rating_out_of_range_reasks_and_valid_is_stored_as_int(self):
        state = self._answer_first_two()
        bad = form_flow.advance(QUESTIONS, state, "9")
        self.assertEqual(bad.state["idx"], 2)
        self.assertIn("1 到 5 之間", bad.text)
        good = form_flow.advance(QUESTIONS, state, "4")
        self.assertEqual(good.state["answers"]["3"], 4)
        self.assertIsInstance(good.state["answers"]["3"], int)

    def test_c_optional_question_can_be_skipped_required_cannot(self):
        state = self._answer_first_two()
        skipped = form_flow.advance(QUESTIONS, state, form_flow.SKIP_LABEL)
        self.assertEqual(skipped.state["idx"], 3)
        self.assertNotIn("3", skipped.state["answers"], "略過的題不存 key（同 validate_answers）")
        refused = form_flow.advance(QUESTIONS, self.state, form_flow.SKIP_LABEL)
        self.assertEqual(refused.state["idx"], 0)
        self.assertIn("必填", refused.text)

    def test_d_last_answer_completes_with_all_answers(self):
        """⚠️ 突變要打的那條：idx 不前進（永遠重問第一題），這裡必須紅。"""
        state = self._answer_first_two()
        state = form_flow.advance(QUESTIONS, state, "5").state
        result = form_flow.advance(QUESTIONS, state, "謝謝")
        self.assertTrue(result.complete)
        self.assertEqual(result.state["step"], "complete")
        self.assertEqual(result.state["answers"],
                         {"1": "上午場", "2": ["鞋墊保養"], "3": 5, "4": "謝謝"})
        self.assertEqual(forms.validate_answers(QUESTIONS, result.state["answers"]),
                         result.state["answers"], "答案要能原樣過 forms.validate_answers")

    def test_e_cancel_at_any_step_drops_everything(self):
        """⚠️ 突變要打的那條：取消還是 complete=True，這裡必須紅。"""
        state = self._answer_first_two()
        result = form_flow.advance(QUESTIONS, state, "不填了")
        self.assertTrue(result.cancelled)
        self.assertFalse(result.complete)
        self.assertEqual(result.state, form_flow.IDLE)
        self.assertIn("沒有送出", result.text)

    def test_f_date_and_time_are_normalised_like_the_web_path(self):
        questions = [q(1, forms.DATE, "哪一天"), q(2, forms.TIME, "幾點")]
        state = form_flow.start(FORM, questions, member_id=1, now=NOW).state
        bad = form_flow.advance(questions, state, "10/1")
        self.assertEqual(bad.state["idx"], 0)
        self.assertIn("YYYY-MM-DD", bad.text)
        s1 = form_flow.advance(questions, state, "2026-10-01").state
        done = form_flow.advance(questions, s1, "14:30")
        self.assertTrue(done.complete)
        self.assertEqual(done.state["answers"], {"1": "2026-10-01", "2": "14:30:00"})

    def test_g_too_many_choices_fall_back_to_a_numbered_list(self):
        labels = [f"門市{i}" for i in range(1, 16)]
        questions = [q(1, forms.SINGLE, "哪一家門市", labels)]
        started = form_flow.start(FORM, questions, member_id=1, now=NOW)
        self.assertEqual(started.options, [form_flow.CANCEL_LABEL], "15 個選項放不進 13 顆快速回覆")
        self.assertIn("3. 門市3", started.text)
        by_number = form_flow.advance(questions, started.state, "3")
        self.assertEqual(by_number.state["answers"], {"1": "門市3"})
        by_text = form_flow.advance(questions, started.state, "門市12")
        self.assertEqual(by_text.state["answers"], {"1": "門市12"})

    def test_h_idle_state_has_nothing_to_advance(self):
        result = form_flow.advance(QUESTIONS, dict(form_flow.IDLE), "上午場")
        self.assertEqual(result.state, form_flow.IDLE)
        self.assertFalse(result.complete)

    def _answer_first_two(self) -> dict:
        s1 = form_flow.advance(QUESTIONS, self.state, "上午場").state
        s2 = form_flow.advance(QUESTIONS, s1, "鞋墊保養").state
        return form_flow.advance(QUESTIONS, s2, form_flow.DONE_LABEL).state


class ExpiryTests(unittest.TestCase):
    def test_an_unfinished_form_expires_after_the_ttl(self):
        """⚠️ 突變要打的那條：把時限比較反過來或拿掉，這裡必須紅。"""
        state = form_flow.start(FORM, QUESTIONS, member_id=1, now=NOW).state
        self.assertFalse(form_flow.is_expired(state, NOW + dt.timedelta(hours=1)))
        self.assertTrue(form_flow.is_expired(state, NOW + dt.timedelta(hours=25)))

    def test_a_broken_started_at_counts_as_expired(self):
        state = {**form_flow.start(FORM, QUESTIONS, member_id=1, now=NOW).state, "started_at": "??"}
        self.assertTrue(form_flow.is_expired(state, NOW))

    def test_idle_and_none_never_expire(self):
        self.assertFalse(form_flow.is_expired(None, NOW))
        self.assertFalse(form_flow.is_expired(dict(form_flow.IDLE), NOW))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
