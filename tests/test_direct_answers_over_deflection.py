"""顧客已經講明主題時，就直接回答，不要再反問一次。

2026-09-01 回答品質稽核（docs/BOT-ANSWER-QUALITY-AUDIT-20260901.md）實測：
2,503 個實質問句回合裡，**29.3% 是純反問零事實**。兩個最刺眼的樣本：

- 「可以退貨嗎」**22/22 全部**回「請問您是想問付款、發票、到貨，還是退貨？」
  ——顧客明明已經說了是退貨。系統本來就有 return_policy 的實質答案，只是沒被叫到。
- 「你們是不是詐騙」**14/14 全部**掉進閒聊池，回出「這題像一扇剛打開的門」這種話。
  被懷疑時給俏皮回答，只會讓對方更確信是詐騙。
"""
from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.line_menu import detect, response


class ReturnPolicyTests(unittest.TestCase):
    def test_asking_about_returns_gets_the_return_policy(self):
        for question in ("可以退貨嗎", "能退貨嗎", "想退貨", "要退貨",
                         "怎麼退貨", "退貨流程"):
            self.assertEqual(detect(question), "return_policy", question)

    def test_the_answer_carries_actual_conditions_not_another_question(self):
        text, _options = response("return_policy")
        # 實質內容：講得出條件與該做什麼
        self.assertIn("退貨條件", text)
        self.assertIn("保留商品", text)
        # 不可以只是把問題丟回去
        self.assertNotIn("請問現在比較像", text)
        self.assertLessEqual(text.count("請問"), 1, text)

    def test_a_vague_after_sales_question_may_still_be_triaged(self):
        # 顧客沒講明主題時，分流才是對的——這條防止我修過頭。
        text, options = response("commerce")
        self.assertIn("請問", text)
        self.assertIn("退貨", options)


class TrustCheckTests(unittest.TestCase):
    def test_doubting_the_company_is_not_treated_as_small_talk(self):
        for question in ("你們是不是詐騙", "這是騙人的嗎", "你們是真的假的",
                         "你們可信嗎", "這公司合法嗎", "有沒有登記"):
            self.assertEqual(detect(question), "trust_check", question)

    def test_the_answer_gives_something_verifiable_rather_than_reassurance(self):
        text, _options = response("trust_check")
        # 給對方能自己查證的東西，而不是叫他相信我們
        self.assertIn("ultra-tag.com", text)
        self.assertIn("商業登記", text)

    def test_the_answer_warns_about_what_a_real_scam_would_ask_for(self):
        # 被懷疑時最有用的一句話：講清楚我們絕不會跟你要什麼。
        text, _options = response("trust_check")
        for item in ("銀行帳號", "信用卡", "身分證", "驗證碼"):
            self.assertIn(item, text, item)

    def test_the_answer_is_not_playful(self):
        # 「這題像一扇剛打開的門」那類閒聊語氣在這個情境是災難。
        text, _options = response("trust_check")
        for playful in ("😊", "🙌", "哈", "呢～", "喔！"):
            self.assertNotIn(playful, text)

    def test_trust_questions_win_over_privacy_routing(self):
        # 兩者都可能提到「安全」，順序錯了就會答錯題。
        self.assertEqual(detect("你們是不是詐騙"), "trust_check")
        self.assertEqual(detect("定位會侵犯隱私嗎"), "privacy_consent")


class CanIUseItTests(unittest.TestCase):
    """顧客問「可以用嗎」時，第一句就要回答可不可以。

    2026-09-01 掃描 2,504 個問句發現：「倉儲物流可以用嗎」13 次全部得到
    「倉儲／物流定位要先確認追蹤物件、數量…」——那是在問規格，不是在回答
    可行性。顧客要的是先聽到「可以」或「不行」，細節可以後面再問。

    註：不是所有反問都該修。「哪邊安裝」問的是鞋墊、定位器還是 App，
    真的有歧義，反問才是對的；那類已由 test_a_vague_after_sales_question 守住。
    """

    def _first_sentence(self, kind: str) -> str:
        text, _options = response(kind)
        return text.split("\n")[0]

    def test_logistics_answer_leads_with_yes_it_works(self):
        first = self._first_sentence("logistics_detail")
        self.assertTrue(first.startswith("可以"), f"第一句沒回答可行性：{first}")
        self.assertIn("倉儲", first)

    def test_logistics_answer_still_asks_for_the_detail_it_needs(self):
        # 先回答不代表不能問；只是順序要對。
        text, _options = response("logistics_detail")
        self.assertIn("請問", text)
        self.assertIn("追蹤", text)

    def test_reseller_answer_says_we_do_partner(self):
        first = self._first_sentence("partner")
        self.assertTrue(first.startswith("可以"), f"第一句沒回答可行性：{first}")

    def test_reseller_answer_does_not_promise_terms(self):
        # 回答可行性不等於承諾條件——價格與區域仍由業務談。
        text, _options = response("partner")
        self.assertIn("業務", text)
        self.assertIn("不先亂猜", text)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
