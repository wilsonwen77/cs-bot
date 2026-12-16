"""回答後那兩顆按鈕的規則。

這一組測試的重點不是「有沒有給按鈕」，是**什麼時候不給**。
按鈕給錯比不給更煩：顧客點下去得到不相關的東西，會覺得這個機器人在鬼扯，
而那個印象比沒有按鈕糟得多。所以不給的那幾種情況才是規格。
"""
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import quick_replies  # noqa: E402

LINE_SOURCE = (ROOT / "app" / "channels" / "line_channel.py").read_text(encoding="utf-8")


class WhenToStaySilentTests(unittest.TestCase):
    def test_a_customer_in_the_middle_of_leaving_details_gets_nothing(self):
        """他正在一步步留姓名電話，旁邊冒出「選單」只會讓他跳走，
        然後那份資料就永遠留不完。流程進行中不要插話。"""
        self.assertEqual(quick_replies.for_answer(top_score=0.9, in_flow=True), [])

    def test_a_handoff_offer_is_left_alone(self):
        """轉真人的提議訊息自己帶了選項，再疊一層等於問了兩次同樣的事。"""
        self.assertEqual(quick_replies.for_answer(top_score=0.1, handoff=True), [])

    def test_options_chosen_for_this_answer_win_over_the_general_rule(self):
        """選單類回答的選項是針對當下情境挑的，比這裡的通則準。
        這裡插手只會把準的換成通用的。"""
        picked = ["看方案", "門市位置"]
        self.assertEqual(quick_replies.for_answer(top_score=0.9, already_has=picked),
                         picked)


class WhatToOfferTests(unittest.TestCase):
    def test_a_weak_answer_puts_the_human_first(self):
        """答得心虛的時候，第一順位是讓他找得到人——
        在這之前顧客得自己知道要打「聯絡客服」四個字。"""
        buttons = quick_replies.for_answer(top_score=0.1)
        self.assertEqual(buttons[0], quick_replies.HUMAN)

    def test_a_good_answer_puts_the_menu_first_but_still_offers_a_human(self):
        buttons = quick_replies.for_answer(top_score=0.95)
        self.assertEqual(buttons[0], quick_replies.MENU)
        self.assertIn(quick_replies.HUMAN, buttons,
                      "答得好也可能不是他要的；真人入口永遠要在")

    def test_never_more_than_two(self):
        """LINE 允許 13 顆，但那是上限不是目標——
        超過三個選項就變成另一份要讀的清單，而顧客要的是少想一件事。"""
        for score in (0.0, 0.44, 0.45, 1.0):
            self.assertLessEqual(len(quick_replies.for_answer(top_score=score)), 2)

    def test_the_threshold_actually_changes_the_order(self):
        # 門檻若寫錯成永遠成立或永遠不成立，上面兩條會有一條變成空話。
        low = quick_replies.for_answer(top_score=quick_replies.LOW_CONFIDENCE - 0.01)
        high = quick_replies.for_answer(top_score=quick_replies.LOW_CONFIDENCE + 0.01)
        self.assertNotEqual(low, high, "信心門檻兩側給出一樣的按鈕，等於門檻沒作用")


class WiringTests(unittest.TestCase):
    """模組寫好而沒有呼叫端，跟不存在是一樣的——這一輪已經發生過三次。"""

    def test_the_line_answer_path_actually_asks_for_buttons(self):
        self.assertIn("quick_replies.for_answer", LINE_SOURCE,
                      "一般問答還是答完就沒了")
        self.assertIn("quick_replies", LINE_SOURCE.split("\n\n")[0] + LINE_SOURCE[:2000],
                      "沒有 import，接線不會生效")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
