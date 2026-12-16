import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.qwen_answer_quality import accept_qwen_answer, assess_qwen_answer


KNOWLEDGE = """
尋易是 AI智慧定位鞋墊，搭配 Ultra Tag App 與雲端照護系統。
可協助家屬或照護機構掌握位置、活動軌跡與設備狀態。
尺寸 S 22~24、M 24.5~26、L 26.5~28 cm，可自行剪裁。
日照/長照/代理/倉儲物流若想導入，請留下電話或 Email 與需求，轉專人服務。
醫療器材、診斷、療效問題轉專人確認。
"""


class QwenAnswerQualityTests(unittest.TestCase):
    def test_accepts_warm_grounded_traditional_answer(self):
        answer = (
            "您好，尋易是 AI 智慧定位鞋墊，搭配 Ultra Tag App 與雲端照護系統，"
            "可協助家屬或機構掌握位置、活動軌跡與設備狀態。"
        )
        result = assess_qwen_answer("請介紹一下你們的商品", answer, knowledge=KNOWLEDGE)

        self.assertTrue(result.accepted, result.reasons)
        self.assertEqual(accept_qwen_answer("請介紹一下你們的商品", answer, knowledge=KNOWLEDGE), answer)

    def test_rejects_simplified_chinese_seen_in_qwen4b_output(self):
        answer = "想導入請留下電話或 Email，我們會轉專人服務给您！"
        result = assess_qwen_answer("我們是日照中心，想了解方案", answer, knowledge=KNOWLEDGE)

        self.assertFalse(result.accepted)
        self.assertIn("simplified_chinese", result.reasons)

    def test_rejects_role_reversal_seen_in_qwen3b_output(self):
        answer = "您好，我們是日照中心，對尋易智慧定位鞋墊很感興趣，想了解如何導入方案。"
        result = assess_qwen_answer("我們是日照中心，想了解方案", answer, knowledge=KNOWLEDGE)

        self.assertFalse(result.accepted)
        self.assertIn("role_reversal", result.reasons)

    def test_customer_identity_in_question_is_not_itself_role_reversal(self):
        answer = "您好，尋易鞋墊適合日照中心導入，可協助掌握長者位置、活動軌跡與設備狀態；若您方便，可以留下電話或 Email 與需求，讓專人接續說明。"
        result = assess_qwen_answer("我們是日照中心，想了解方案", answer, knowledge=KNOWLEDGE)

        self.assertTrue(result.accepted, result.reasons)

    def test_rejects_internal_source_leaks(self):
        answer = "可以參考 qa://uttec-qa.xlsx 或 [chunk:123] 的內容。"
        result = assess_qwen_answer("請介紹產品", answer, knowledge=KNOWLEDGE)

        self.assertFalse(result.accepted)
        self.assertIn("internal_source_leak", result.reasons)

    def test_rejects_made_up_sales_price_or_medical_claims(self):
        cases = [
            ("你們賣得如何", "我們銷售很好，很多客戶都很喜歡。", "forbidden_fact_claim"),
            ("多少錢", "目前方案 NT$3999 起，保證很優惠。", "forbidden_fact_claim"),
            ("可以治療失智嗎", "可以治療失智，也能改善療效。", "forbidden_fact_claim"),
        ]
        for question, answer, reason in cases:
            result = assess_qwen_answer(question, answer, knowledge=KNOWLEDGE)
            self.assertFalse(result.accepted, answer)
            self.assertIn(reason, result.reasons)

    def test_rejects_service_answer_without_supplied_knowledge_anchor(self):
        result = assess_qwen_answer(
            "請介紹一下你們的商品",
            "這是一套很棒的智慧健康服務，可以協助您更安心。",
            knowledge="",
        )

        self.assertFalse(result.accepted)
        self.assertIn("ungrounded", result.reasons)

    def test_rejects_a_product_category_the_knowledge_never_mentions(self):
        """W6c：錨點接地擋不住「沾到邊又加料」。「照護系統」在知識裡、「療養設備」不在。"""
        answer = "尋易的雲端照護系統很受歡迎，也歡迎導入我們的療養設備。"
        result = assess_qwen_answer("請介紹一下你們的商品", answer, knowledge=KNOWLEDGE)

        self.assertFalse(result.accepted)
        self.assertIn("unbacked_claim:category:療養設備", result.reasons)
        self.assertNotIn("ungrounded", result.reasons)

    def test_rejects_a_promise_the_knowledge_does_not_back(self):
        answer = "尋易定位鞋墊有 S、M、L 三種尺寸，我可以幫您預留一組並寄到府上。"
        result = assess_qwen_answer("尺寸怎麼選", answer, knowledge=KNOWLEDGE)

        self.assertFalse(result.accepted)
        # 理由要逐字（Codex r1 Minor：只驗前綴的話，受詞抓過頭也會綠）。
        # 「並」是分句界，受詞到那裡為止（Codex r1 Major）。
        self.assertIn("unbacked_claim:promise:預留一組", result.reasons)

    def test_a_promise_the_knowledge_backs_is_accepted(self):
        """「轉專人服務」逐字在知識裡：承諾「幫您安排轉專人服務」有憑據。"""
        answer = "您好，日照機構若想導入，請留下電話或 Email 與需求，我們會幫您安排轉專人服務。"
        result = assess_qwen_answer("我們是日照中心，想了解方案", answer, knowledge=KNOWLEDGE)

        self.assertTrue(result.accepted, result.reasons)

    def test_an_action_verb_must_itself_appear_in_the_knowledge(self):
        """Codex r1 Major：只看受詞的話，「幫您預留定位鞋墊」會靠「定位鞋墊」通過。

        「預留」是宣告一個新動作，不是把知識裡已有的服務安排給顧客，所以動詞本身也要有出處。
        """
        answer = "沒問題，我可以幫您預留定位鞋墊。"
        result = assess_qwen_answer("可以先留一雙嗎", answer, knowledge=KNOWLEDGE)

        self.assertIn("unbacked_claim:promise:預留定位鞋墊", result.reasons)

    def test_a_later_clause_cannot_lend_evidence_to_the_promise(self):
        """Codex r1 Major：不切分句的話，「確認尺寸並可依鞋型裁剪」會用後半句借到憑據。

        用只講尺寸的知識片段（沒有「確認」這個動作），就是 2026-09-02 那一則的原場景。
        """
        size_only = "[2] 尋易定位鞋墊尺寸：提供 22.5 至 28 公分，可依鞋型裁剪。厚度約 3 公釐。"
        answer = "尋易定位鞋墊我可以幫您確認尺寸並可依鞋型裁剪。"
        result = assess_qwen_answer("尺寸怎麼選", answer, knowledge=size_only)

        self.assertIn("unbacked_claim:promise:確認尺寸", result.reasons)

    def test_a_connector_between_qualifier_and_category_does_not_disable_the_rule(self):
        """Codex r1 Major：「療養的設備」不能因為多一個「的」就整條規則失效。"""
        answer = "尋易的雲端照護系統很受歡迎，也歡迎導入我們的療養的設備。"
        result = assess_qwen_answer("請介紹一下你們的商品", answer, knowledge=KNOWLEDGE)

        self.assertIn("unbacked_claim:category:療養設備", result.reasons)

    def test_the_category_word_alone_in_the_knowledge_is_not_evidence(self):
        """Codex r1 Major：知識裡有「設備狀態」，不等於答案可以講「療養設備」。

        憑據要同時涵蓋限定詞與品類名詞，不是碰到品類名詞就算。
        """
        answer = "尋易可以協助您掌握療養設備狀態。"
        result = assess_qwen_answer("可以看到什麼", answer, knowledge=KNOWLEDGE)

        self.assertIn("unbacked_claim:category:療養設備", result.reasons)

    def test_a_neighbouring_category_cannot_lend_its_qualifier(self):
        """Codex r2 Major：知識裡有「長照服務」，不代表答案可以講「日照服務」。

        限定詞與品類名詞各自要有出處，不准用「照服務」這種跨詞界的三個字充數。
        """
        knowledge = "尋易提供長照服務導入評估。"
        result = assess_qwen_answer("你們有日照嗎", "尋易提供日照服務導入評估。", knowledge=knowledge)

        self.assertIn("unbacked_claim:category:日照服務", result.reasons)

    def test_an_action_and_its_object_must_appear_together(self):
        """Codex r2 Major：知識裡有「確認訂單」也有「鞋墊尺寸」，合起來不等於有「確認尺寸」這個服務。"""
        knowledge = "客服可確認訂單狀態。定位鞋墊尺寸提供 22.5 至 28 公分。"
        answer = "定位鞋墊尺寸我可以幫您確認尺寸是否合適。"
        result = assess_qwen_answer("尺寸怎麼選", answer, knowledge=knowledge)

        self.assertIn("unbacked_claim:promise:確認尺寸是否合適", result.reasons)

    def test_a_grammatical_verb_swallowed_into_the_qualifier_still_counts_as_grammatical(self):
        """Codex r2 Minor：限定詞貪婪抓四個字會把動詞吞進來（「將提供本」），不能因此誤擋。"""
        answer = "尋易定位鞋墊搭配 Ultra Tag App，我們將提供本服務的說明。"
        result = assess_qwen_answer("有什麼服務", answer, knowledge=KNOWLEDGE)

        self.assertTrue(result.accepted, result.reasons)

    def test_a_polite_closing_is_not_a_product_category(self):
        """Codex r1 Major：「很高興為您服務」是客套話，不是在宣告一個叫「您服務」的品類。"""
        answer = "尋易定位鞋墊尺寸 S 22~24、M 24.5~26、L 26.5~28 cm，很高興為您服務。"
        result = assess_qwen_answer("尺寸有哪些", answer, knowledge=KNOWLEDGE)

        self.assertTrue(result.accepted, result.reasons)

    def test_a_grammatical_qualifier_is_not_a_category_claim(self):
        """「包括裝置」「提供服務」是句子結構。真實案例 #13 就是被這種寫法誤擋過。"""
        answer = "日照機構可以先聯繫我們，我們會協助規劃所需的裝置數量並開通雲端照護系統。"
        knowledge = KNOWLEDGE + "\n導入包含裝置數量規劃與雲端後台開通。"
        result = assess_qwen_answer("機構要怎麼開始", answer, knowledge=knowledge)

        self.assertTrue(result.accepted, result.reasons)

    def test_the_claim_check_only_runs_behind_the_grounding_door(self):
        """require_grounding=False 或沒有知識時不查加料——那兩種情況本來就不是接地回答。"""
        answer = "我們的療養設備很受歡迎。"
        self.assertNotIn("unbacked_claim:category:療養設備",
                         assess_qwen_answer("哈囉", answer, knowledge=KNOWLEDGE, require_grounding=False).reasons)
        self.assertNotIn("unbacked_claim:category:療養設備",
                         assess_qwen_answer("請介紹商品", answer, knowledge="").reasons)

    def test_rejects_overlong_and_too_many_emoji_answers(self):
        long_answer = "您好" + "，這是一段很長的回答" * 40
        result = assess_qwen_answer("請介紹商品", long_answer, knowledge=KNOWLEDGE, max_chars=80)
        self.assertIn("too_long", result.reasons)

        emoji = assess_qwen_answer("哈囉", "我在喔 😊✨", require_grounding=False)
        self.assertIn("too_many_emojis", emoji.reasons)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
