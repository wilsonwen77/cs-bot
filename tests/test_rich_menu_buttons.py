# -*- coding: utf-8 -*-
"""圖文選單上印著的每一顆按鈕，按下去都要有答案。

2026-09-09 團隊 在 LINE 上按「核心特色」，兩次都被回「請留下電話或 Email」。
用正式庫 conv 226 的真實對話重現之後發現兩件事，第二件比第一件嚴重：

  D2  「核心特色」「適用對象」「產品規格」三顆按鈕的字**不在 `detect()` 的表裡**。
      選單是在 LINE 後台換的圖，我們的 `rich_menus` 資料表是空的，
      所以沒有任何東西會發現「印出來的字程式不認得」。

  D1  `detect_contextual(...) or detect(...)` 讓情境推測排在關鍵字表**前面**，
      而 `_suggested_route()` 的判斷用的是**歷史**推出來的 intent，不看顧客
      這一句在問什麼。於是只要對話曾經聊過機構＋外出／報價，
      **選單六顆按鈕全部**都會拿到同一句「留個電話吧」——
      連「產品介紹」「APP 功能」這種關鍵字表明明認得的也一樣。
      而那句回答本身又讓 context 更肯定，它會自己把自己餵大。

這一份的母體是 `line_menu.RICH_MENU_BUTTONS`。換選單圖時要一起改那份清單，
沒改的話這裡會紅，而不是等顧客按下去才發現。
"""
from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import line_menu  # noqa: E402
from app.line_menu import (HANDOFF_MENU_KINDS, REPLIES, RICH_MENU_BUTTONS,  # noqa: E402
                           detect, detect_contextual)

# 顧客按到「核心特色」之前的真實對話（取自正式庫 conv 226，2026-09-09 09:59）。
# 內容照抄，因為**正是這段歷史**讓 role_guess=institution、readiness>=4。
# 自己編一段「看起來像機構」的假歷史，很可能編不到那個門檻，
# 於是測試在沒有修好的程式上也會綠。
INSTITUTION_HISTORY = [
    {"role": "user", "content": "我們是日照中心，想了解外出安全跟設備管理"},
    {"role": "assistant", "content":
        "日照方向我先幫您抓重點：通常會看多人照護、外出安全與設備管理。"
        "若您已經在評估導入或報價，留下電話或 Email 加一句需求就好。"},
    {"role": "user", "content": "先留下資料"},
    {"role": "assistant", "content":
        "目前狀態：人工客服留言流程\n\n好，我陪您留一張客服小紙條。① 聯絡方式"},
    {"role": "user", "content": "APP"},
    {"role": "assistant", "content":
        "目前狀態：智能客服\n\nUltra Tag（尋易）App 是照護端的小幫手，"
        "可查看定位資訊、活動軌跡、設備狀態，也能搭配雲端系統管理照護情境。"},
]

# 這句話在推測面前不該讓步的原因，就是它自己有意思。
# 「聯絡客服」是唯一一顆本來就該把人交出去的按鈕。
HANDOFF_BUTTON = "聯絡客服"


class PopulationTests(unittest.TestCase):
    def test_the_button_list_is_not_empty(self):
        """母體先立起來。清空清單會讓底下每一條都變成空斷言而全綠。"""
        self.assertEqual(6, len(RICH_MENU_BUTTONS),
                         f"選單目前是 6 顆按鈕，清單裡卻有 {len(RICH_MENU_BUTTONS)} 個")
        self.assertEqual(len(set(RICH_MENU_BUTTONS)), len(RICH_MENU_BUTTONS), "有重複的按鈕")

    def test_the_history_really_triggers_the_funnel(self):
        """前提先驗：這段歷史必須真的會讓推測開火。

        不驗這一條的話，底下「六顆都走對」可能只是因為推測根本沒有啟動——
        那是最典型的假綠：修好與沒修好長得一模一樣。
        """
        from app.conversation_state import derive_conversation_state
        state = derive_conversation_state("都要", INSTITUTION_HISTORY)
        self.assertEqual("institution_service_ready", state.suggested_route,
                         "這段歷史沒有觸發推測，底下的測試證明不了任何事")


class EveryButtonHasAnAnswerTests(unittest.TestCase):
    def test_every_button_is_recognised(self):
        """選單上印著的字，關鍵字表要認得。"""
        unknown = [b for b in RICH_MENU_BUTTONS if detect(b) is None]
        self.assertEqual([], unknown,
                         f"選單有按鈕的字程式不認得：{unknown}——顧客按下去只能靠猜")

    def test_every_button_has_a_real_reply(self):
        for button in RICH_MENU_BUTTONS:
            with self.subTest(button=button):
                kind = detect(button)
                self.assertIn(kind, REPLIES, f"{button} 對到 {kind}，但沒有這則回覆")
                text, _quick = REPLIES[kind]
                self.assertGreater(len(text), 40, f"{button} 的答案短到不像在回答")

    def test_only_the_contact_button_hands_the_customer_over(self):
        """反面：五顆資訊按鈕不可以把人推去留聯絡方式。

        團隊 的原話是「我要看商品有什麼特色可是竟然是很敷衍的叫我轉客服」。
        """
        for button in RICH_MENU_BUTTONS:
            kind = detect(button)
            if button == HANDOFF_BUTTON:
                self.assertIn(kind, HANDOFF_MENU_KINDS, "聯絡客服本來就該轉人工")
                continue
            with self.subTest(button=button):
                self.assertNotIn(kind, HANDOFF_MENU_KINDS,
                                 f"{button} 被當成轉人工")
                self.assertNotEqual("institution_service_ready", kind,
                                    f"{button} 直接被送去留電話")


class EveryQuickReplyIsRecognisedTests(unittest.TestCase):
    """機器人自己印出來的每一顆快捷按鈕，它自己要認得。

    圖文選單是在 LINE 後台做的圖，我們沒有辦法自動知道上面印什麼——那道
    只能靠 `RICH_MENU_BUTTONS` 手寫清單。但**快捷按鈕是我們自己在 `REPLIES`
    裡寫的**，一顆都跑不掉，所以這個母體可以框滿。

    2026-09-09 實測：57 顆去重按鈕，`detect()` 全部認得，0 個落空。
    也就是說這一條現在是綠的——它的價值不在今天，在於**下一次有人加一顆
    新按鈕卻忘了在關鍵字表補上那個字**。那正是「核心特色」的形狀：
    畫面上印著一個字，程式沒有那個字，顧客按下去只能靠猜。
    """

    def _buttons(self):
        return {opt for _text, options in REPLIES.values() for opt in (options or [])}

    def test_population_is_not_empty(self):
        """母體先立起來。REPLIES 被清空的話，底下那條會變成空斷言而全綠。"""
        self.assertGreaterEqual(len(self._buttons()), 40,
                                f"只抓到 {len(self._buttons())} 顆快捷按鈕，量錯對象了")

    def test_every_quick_reply_maps_to_something(self):
        unknown = sorted(b for b in self._buttons() if detect(b) is None)
        self.assertEqual([], unknown,
                         "機器人給了這些按鈕，但自己不認得它們的字：\n  "
                         + "\n  ".join(unknown))

    def test_no_quick_reply_lands_on_i_do_not_understand(self):
        """反面：按了之後拿到「請縮小範圍」＝這顆按鈕等於沒有作用。

        `vague_clarify` 是「我聽不懂你在問什麼」。一顆**我們自己給的**按鈕
        走到那裡，比認不得更糟——顧客照著我們的指示按，卻被反問。
        """
        vague = sorted(b for b in self._buttons() if detect(b) == "vague_clarify")
        self.assertEqual([], vague,
                         "這些按鈕按下去會被反問一次：\n  " + "\n  ".join(vague))


class ContextMustNotHijackAnExplicitTapTests(unittest.TestCase):
    """團隊 撞到的那一條：情境推測壓過明確的指令。"""

    def _route(self, text):
        return detect_contextual(text, INSTITUTION_HISTORY) or detect(text)

    def test_every_button_still_works_deep_in_an_institution_conversation(self):
        for button in RICH_MENU_BUTTONS:
            with self.subTest(button=button):
                kind = self._route(button)
                self.assertEqual(detect(button), kind,
                                 f"聊到一半按「{button}」，拿到的是 {kind} 而不是它自己的答案")

    def test_the_features_button_answers_with_features(self):
        """最小的重現：這一條紅，就是 團隊 看到的那個畫面。"""
        kind = self._route("核心特色")
        self.assertEqual("product_features", kind)
        text, _ = REPLIES[kind]
        self.assertNotIn("留下電話", text)
        self.assertIn("鞋墊", text, "回答裡沒有講到產品本身")

    def test_the_funnel_words_are_untouched(self):
        """反面，也是這次改動最容易弄壞的東西。

        推測本來服務的是「都要」「全部」這種單獨看沒有意義的短語。
        它們的行為必須一個字都沒變——不然這次修的是一個洞、挖的是另一個。
        """
        for word in ("都有", "都要", "都需要", "全部", "全都要", "導入",
                     "外出管理", "可以導入", "兩個都要",
                     # 下面這幾個字 `detect()` 給的是 `vague_clarify`＝「我聽不懂，
                     # 請縮小範圍」。它們**沒有**準備訊號，所以只有
                     # `_NO_MEANING_KINDS` 那條路能讓推測接手。
                     # 2026-09-09 第一版清單全是準備訊號字，於是把
                     # `_NO_MEANING_KINDS` 清空的那一發突變活了下來——
                     # 不是那個常數沒用，是我的清單挑得不夠寬。
                     "想了解一下", "怎麼用", "有什麼", "這要怎麼辦"):
            with self.subTest(word=word):
                self.assertEqual("institution_service_ready",
                                 self._route(word),
                                 f"「{word}」原本會被整理成導入需求，現在不會了")

    def test_a_readiness_signal_still_goes_straight_to_the_funnel(self):
        """「都有，想報價」這種句子有意思，但也明說了準備好了——推測要接手。

        這一條是我第一版守門弄壞的東西。當時只問「這句話有沒有意思」，
        「都有，想報價」的 `detect()` 是 `quote`（有意思），於是被擋掉，
        顧客明明說想報價，卻被回頭問「是家庭還是機構」——往回推一步。
        `tests/test_conversation_state.py` 當場轉紅，那條測試是對的。
        """
        for phrase in ("都有，想報價", "可以導入嗎", "想導入", "請專人聯絡"):
            with self.subTest(phrase=phrase):
                self.assertEqual("institution_service_ready",
                                 self._route(phrase),
                                 f"「{phrase}」已經表明準備好了，不該再被問一輪")

    def test_context_still_answers_things_that_mean_nothing_alone(self):
        """推測的另一半工作也要還在：單獨看沒意義的追問。"""
        history = [
            {"role": "user", "content": "APP 要去哪裡下載"},
            {"role": "assistant", "content": "請依手機系統選擇下載 Ultra Tag App。"},
        ]
        self.assertEqual("app_download", detect_contextual("蘋果的呢", history))


class AudienceReplyTests(unittest.TestCase):
    """「適用對象」是新加的一則答案——內容不能是新編的產品宣稱。"""

    def test_it_names_the_three_scenes_the_product_already_claims(self):
        text, _ = REPLIES["audience"]
        for scene in ("居家", "長照", "物流"):
            self.assertIn(scene, text, f"沒有提到 {scene} 這個場景")

    def test_it_keeps_the_limits_the_other_replies_already_state(self):
        text, _ = REPLIES["audience"]
        self.assertIn("不能取代", text, "少了「不能取代陪伴與緊急應變」")
        self.assertIn("不是醫療", text, "少了「不是醫療診斷器材」")

    def test_it_offers_a_way_forward(self):
        _text, quick = REPLIES["audience"]
        self.assertGreaterEqual(len(quick), 3, "沒有給下一步可以按的方向")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
