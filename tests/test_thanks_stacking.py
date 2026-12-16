"""疊字道謝要算道謝，不是「低信心轉真人」。

2026-09-03 缺口解剖實抓：「感謝感謝」×4 落在 low_confidence 轉真人——
顧客道個謝，系統回「我幫您轉真人」。Codex 複查定位根因：_THANKS 只認
單次「謝謝／感謝」。這裡釘住疊字版，也釘住「道謝＋真問題」不能被吃掉。
"""
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import smalltalk


class StackedThanksTests(unittest.TestCase):
    def test_stacked_thanks_are_thanks(self):
        for text in ["感謝感謝", "謝謝謝謝", "感謝感謝！", "謝謝謝謝你", "感謝感謝您～"]:
            self.assertEqual(smalltalk.detect(text), "thanks", text)

    def test_single_thanks_still_work(self):
        for text in ["謝謝", "感謝", "謝謝你", "thanks"]:
            self.assertEqual(smalltalk.detect(text), "thanks", text)

    def test_thanks_followed_by_a_real_question_is_not_swallowed(self):
        # 帶實質問題的句子不准被當寒暄打發——那正是顧客要答案的時刻。
        for text in ["感謝，但發票怎麼開", "謝謝 請問配送多久", "感謝感謝 app哪裡下載"]:
            self.assertNotEqual(smalltalk.detect(text), "thanks", text)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
