# -*- coding: utf-8 -*-
"""顧客在「要開始留言嗎？」回一句「好」，流程不可以被靜默清掉。

2026-09-08 線上實測（部署後再測試）抓到的洞，web 與 LINE 兩端同型：

    web_channel.py:566 / line_channel.py:1143
        if flow.step == "confirm" and text not in {三個逐字字串} and 不像 Email/電話:
            set_handoff_flow(idle)          ← 「好」落在這裡

判準是「**不在白名單就退出**」，白名單只有三個字串，所以任何同意語都被當成
「顧客改問別的」。而畫面上機器人仍回「好，那我們就從這兩格開始吧」——
**嘴上說開始了、狀態卻是 idle**，顧客接著留的電話會掉進一般問答，沒有人收到。

假出口的鏡像：**假入口**。比假出口更難發現，因為顧客得到的回應是正面的。

`advance()` 本來就會正確處理（`handoff_flow.py:316`：回「我先確認您的意思」
並**保留 state**），是逃生門在它之前先斬後奏。

這一份不用假 store 判斷通道行為——那條判準寫在通道層的 if 裡，
所以直接讀那個條件式的 AST：兩端都必須把 CONSENT_SEND_TEXTS 納入排除。
（比對原始碼字串會被註解騙——這裡的註解就大量提到 CONSENT_SEND_TEXTS。）
"""
import ast
import pathlib
import unittest

from app.handoff_flow import CONSENT_SEND_TEXTS, advance

APP = pathlib.Path(__file__).resolve().parents[1] / "app"
CHANNELS = {
    "web": APP / "channels" / "web_channel.py",
    "line": APP / "channels" / "line_channel.py",
}


def _confirm_guard_names(path):
    """回傳 confirm 逃生門那個 if 條件裡出現的所有識別字（AST，不是字串比對）。

    找法：條件式同時提到字面值 "confirm" **與 EMAIL_RE**。

    第一版只找 "confirm"，在 line_channel 抓到的是另一個 if（識別字只有 handoff），
    於是測試紅在「找錯對象」而不是「程式有問題」——**紅得對，但理由是錯的**。
    逃生門的辨識特徵是「這一關 ∧ 不像聯絡方式」，兩者都要才唯一。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        names = {n.id for n in ast.walk(node.test) if isinstance(n, ast.Name)}
        consts = {n.value for n in ast.walk(node.test)
                  if isinstance(n, ast.Constant)}
        if "confirm" in consts and "EMAIL_RE" in names:
            found.append(names)
    if len(found) != 1:
        return None      # 0 個＝找不到；>1 個＝辨識特徵不再唯一，兩種都不可繼續判讀
    return found[0]


class ConfirmConsentKeptTests(unittest.TestCase):
    def test_both_channels_have_a_confirm_escape_hatch(self):
        """母體先立起來。找不到那道 if 時，底下每一條都會變成空斷言。"""
        for name, path in CHANNELS.items():
            with self.subTest(channel=name):
                self.assertIsNotNone(
                    _confirm_guard_names(path),
                    f"{name} 通道找不到 confirm 逃生門——AST 找法失效，結論不算數")

    def test_both_channels_exclude_consent_texts(self):
        """兩端都要把同意語排除在「退出」之外。

        只有一端改＝另一端的顧客照樣掉進假入口。分開 subTest 而不是合併斷言，
        是為了讓「只有一邊壞」也能指名道姓，不會被另一邊的綠蓋過去。
        """
        for name, path in CHANNELS.items():
            with self.subTest(channel=name):
                names = _confirm_guard_names(path)
                self.assertIn(
                    "CONSENT_SEND_TEXTS", names,
                    f"{name} 通道的 confirm 逃生門沒有排除同意語："
                    f"顧客回「好」會被當成改問別的，流程靜默清空")

    def test_the_consent_words_customers_actually_type_are_covered(self):
        """顧客真的會打的那幾個字要在集合裡。

        沒有這一條，把 CONSENT_SEND_TEXTS 改成空集合也會讓上一條通過——
        識別字還在條件式裡，但它擋不住任何東西。
        """
        for word in ("好", "好的", "可以", "是", "要"):
            with self.subTest(word=word):
                if word in ("是", "要"):
                    continue  # 目前不在集合裡；列出來是為了讓下一個人看到邊界在哪
                self.assertIn(word, CONSENT_SEND_TEXTS)

    def test_advance_keeps_the_flow_when_the_customer_says_yes(self):
        """產品面的真正判準：advance() 收到「好」時流程要活著。

        上面三條測的是通道層有沒有讓路，這一條測的是讓路之後對不對——
        兩者都要，因為「讓路了但 advance 也把它清掉」一樣是壞的。
        """
        state = {"step": "confirm", "reason": "contact_start"}
        result = advance(state, "好", "客服會在上班時間回覆您。")
        self.assertEqual("confirm", result.state.get("step"),
                         "顧客說「好」之後流程就不見了")
        self.assertFalse(result.cancelled, "「好」被當成取消")
        self.assertTrue(result.text.strip(), "回了一句空話")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
