# -*- coding: utf-8 -*-
"""醫材／法規問題的回答，責任界線不可以被改掉。

## 這個檔為什麼長這樣（2026-09-09 的一次錯誤歸因，留著當紀錄）

我原本要在這裡放一刀：把 `medical_device` 移出 `HANDOFF_MENU_KINDS`，
理由是「近 14 天 38 通（28.1%）走這條、全部停在 confirm ＝ 被卡住流失」。

**兩個前提都錯：**

1. 我說「顧客唯一的按鈕是聯絡客服人員」——那是 `line_menu.REPLIES` 的選項。
   實際流程走的是 `offer()`，選項是「繼續問智能客服／確認聯絡客服」。
   **出口一直都在，我看錯了選項來源。**

2. 我把「停在 confirm」當成流失。實際查那 38 通：

       整通對話只有 1 則顧客訊息   35 / 38  = 92.1%
       進入流程後還說過話            3 / 38  =  7.9%

   對照 `contact_start`（點選單進來的）：**76.5% 有繼續對話**。

   **92% 的人是打一句話進來、拿到答案、就走了。那不是被卡住，是一次性提問。**

「停在某一步」與「本來就只打算問一句」在狀態上完全同形，
而我用同一個數字（停在 confirm）去證明前者，沒有先排除後者。

所以那一刀回滾了。**留下來的是這份合規護欄**——它要擋的是另一件事：
有人為了讓文案更順、更短，把責任界線那幾句刪掉。那幾句不是行銷文案，是合規內容。
"""
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import line_menu  # noqa: E402


class MedicalDeviceAnswerTests(unittest.TestCase):
    def test_the_question_is_recognised(self):
        """母體先立起來：認不得這個問題的話，底下每一條都是空斷言。"""
        self.assertEqual("medical_device", line_menu.detect("這是醫療器材嗎"))

    def test_the_answer_states_what_the_product_is_not(self):
        """「不是醫療診斷或治療設備」——這句是合規內容，不是文案。"""
        text, _options = line_menu.response("medical_device")
        self.assertIn("不是醫療診斷或治療設備", text)

    def test_the_answer_defers_to_the_professionals(self):
        text, _options = line_menu.response("medical_device")
        self.assertIn("醫師", text)

    def test_the_answer_does_not_make_a_regulatory_ruling(self):
        """不可以自己下法規判定。

        知識庫那兩段的原話是「我先不替您下結論，避免說得太滿」；
        罐頭答案要維持同樣的立場，不能因為想給個乾脆的答案而改口。
        """
        text, _options = line_menu.response("medical_device")
        for claim in ("已通過", "已取得許可", "屬於醫療器材", "不屬於醫療器材",
                      "衛福部核准", "醫療器材許可證"):
            with self.subTest(claim=claim):
                self.assertNotIn(claim, text,
                                 f"回答裡出現了法規判定「{claim}」——那不是我們能下的結論")

    def test_a_human_channel_is_reachable_from_the_answer(self):
        """要專人確認的顧客要點得到，而且那顆按鈕要真的認得。

        假出口比沒出口更糟——這條同時驗按鈕存在與按鈕有效。
        """
        _text, options = line_menu.response("medical_device")
        self.assertIn("聯絡客服人員", options)
        self.assertEqual("contact_start", line_menu.detect("聯絡客服人員"))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
