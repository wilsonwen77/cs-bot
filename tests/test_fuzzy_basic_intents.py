import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.basic_intents import fuzzy_basic_intent
from app.line_menu import detect, response


class FuzzyBasicIntentTests(unittest.TestCase):
    def test_misspelled_basic_intents(self):
        cases = {
            "我想知到你們的商品": "product",
            "可以介紹介紹你們產品嗎": "product",
            "你們公私是做什麼的": "company",
            "想了節你們有哪些方案": "plan_discovery",
            "app要去哪理下載": "app_download",
            "這個要怎麼按裝": "install_clarify",
            "這東西要怎麼始用": "usage",
        }
        for text, expected in cases.items():
            self.assertEqual(detect(text), expected, text)

    def test_vague_questions_clarify_instead_of_handoff(self):
        for text in ("想了解一下", "我想了解一下", "可以說明一下嗎", "這個怎麼弄", "這要怎麼辦", "有什麼"):
            self.assertEqual(detect(text), "vague_clarify", text)
        reply, options = response("vague_clarify")
        self.assertEqual(options, ["定位鞋墊", "APP 功能", "了解方案", "安裝方式"])
        self.assertNotIn("客服", reply)

    def test_protected_specific_intents_are_never_fuzzy_guessed(self):
        for text in (
            "方案多少錢", "我要查訂單", "商品可以退貨嗎", "補助資格怎麼看",
            "你們怎麼保護個資", "app故障不能用", "我要找真人", "產品保固多久",
        ):
            self.assertIsNone(fuzzy_basic_intent(text), text)

    def test_ambiguous_or_distant_text_has_no_guess(self):
        for text in ("你們做什麼", "我不知道", "幫我看看", "今天有空嗎"):
            self.assertIsNone(fuzzy_basic_intent(text), text)

    def test_short_customer_wording_routes_locally(self):
        cases = {
            "app載點咧": "app_download",
            "我要安著版": "app_download",
            "要裝哪": "install_clarify",
            "買來然後勒": "usage",
            "你家賣啥": "product",
            "我家阿嬤能用哪個": "care_fit",
            "公司要導入怎算": "plan_discovery",
        }
        for text, expected in cases.items():
            self.assertEqual(detect(text), expected, text)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
