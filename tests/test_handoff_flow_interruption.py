"""修 2／3：流程可被插問打斷但不清空；web／LINE 共用分類函式。

蓄意違規：把 classify_active_flow_input 的 interrupt 分支拿掉（或兩通道
不再呼叫它），`test_contact_step_purchase_question_interrupts_without_clearing`
與兩邊的共用接線錨點必須紅；其餘（真電話填答、退出、自由文字當填答）仍綠。
"""
from __future__ import annotations

import ast
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.handoff_flow import (
    FLOW_PAUSE_REMINDER,
    advance,
    classify_active_flow_input,
    offer,
    paused_flow_answer,
)
from app.line_menu import detect as detect_menu
from app.line_menu import response as menu_response


def _contact_waiting_state() -> dict:
    """剛進 contact_bundle、還在等電話／Email。

    2026-09-09 起 `user_request` 跳過 confirm，`offer()` 直接回 contact_bundle，
    所以不再需要模擬顧客按「確認聯絡客服」。多走那一步不是無害的——
    它會把那句話當成需求文字吃進 state，讓後面每一格都偏移一位。
    """
    return offer("user_request").state


def _issue_waiting_state() -> dict:
    """已有電話、還在等自由文字需求。"""
    return advance(_contact_waiting_state(), "0912345678").state


class FlowInterruptionClassifyTests(unittest.TestCase):
    def test_contact_step_purchase_question_interrupts_without_clearing(self):
        state = _contact_waiting_state()
        self.assertEqual(state["step"], "contact_bundle")
        self.assertTrue(not (state.get("phone") or state.get("email")))
        before = dict(state)
        decision = classify_active_flow_input(
            state, "我要去哪裡購買？", detect_menu_fn=detect_menu)
        self.assertEqual(decision.action, "interrupt")
        self.assertEqual(decision.menu_kind, "purchase_location")
        self.assertEqual(state, before, "分類不可改動流程狀態")
        menu_text, _ = menu_response(decision.menu_kind)
        reply = paused_flow_answer(menu_text)
        self.assertIn("購買地點", reply)
        self.assertIn(FLOW_PAUSE_REMINDER, reply)

    def test_real_phone_at_contact_step_is_fill(self):
        state = _contact_waiting_state()
        decision = classify_active_flow_input(
            state, "0912345678", detect_menu_fn=detect_menu)
        self.assertEqual(decision.action, "fill")
        filled = advance(state, "0912345678")
        self.assertEqual(filled.state["step"], "contact_bundle")
        self.assertEqual(filled.state.get("phone"), "0912345678")
        self.assertIn("想被協助的事", filled.text)

    def test_natural_exit_clears_to_idle(self):
        state = _contact_waiting_state()
        decision = classify_active_flow_input(
            state, "不用了，我先不留資料", detect_menu_fn=detect_menu)
        self.assertEqual(decision.action, "cancel")
        result = advance(state, "不用了，我先不留資料")
        self.assertTrue(result.cancelled)
        self.assertEqual(result.state["step"], "idle")

    def test_issue_step_purchase_price_question_stays_fill(self):
        """收自由文字需求那關：同一句當填答，刻意不逃脫。"""
        state = _issue_waiting_state()
        self.assertTrue(state.get("phone") or state.get("email"))
        decision = classify_active_flow_input(
            state, "我想知道台北哪裡能買，價格多少？", detect_menu_fn=detect_menu)
        self.assertEqual(decision.action, "fill")
        filled = advance(state, "我想知道台北哪裡能買，價格多少？")
        self.assertEqual(filled.state["step"], "consent")
        self.assertIn("台北哪裡能買", filled.state.get("issue", ""))


class SharedInterruptWiringTests(unittest.TestCase):
    """web 與 line 都必須呼叫 classify_active_flow_input。

    蓄意違規：只改一邊或拿掉 interrupt 呼叫 → 對應錨點紅。
    """

    def _calls_classify(self, relative: str) -> bool:
        tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name) and func.id == "classify_active_flow_input":
                    return True
                if isinstance(func, ast.Attribute) and func.attr == "classify_active_flow_input":
                    return True
        return False

    def _has_interrupt_branch(self, relative: str) -> bool:
        tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
        source = (ROOT / relative).read_text(encoding="utf-8")
        # 真正接線：呼叫分類後，以 action == "interrupt" 分支處理。
        if "classify_active_flow_input" not in source:
            return False
        for node in ast.walk(tree):
            if not isinstance(node, ast.Compare):
                continue
            # decision.action == "interrupt"
            if not (isinstance(node.left, ast.Attribute) and node.left.attr == "action"):
                continue
            for comparator in node.comparators:
                if isinstance(comparator, ast.Constant) and comparator.value == "interrupt":
                    return True
        return False

    def test_web_channel_uses_shared_classify_interrupt(self):
        self.assertTrue(self._calls_classify("app/channels/web_channel.py"))
        self.assertTrue(self._has_interrupt_branch("app/channels/web_channel.py"))

    def test_line_channel_uses_shared_classify_interrupt(self):
        self.assertTrue(self._calls_classify("app/channels/line_channel.py"))
        self.assertTrue(self._has_interrupt_branch("app/channels/line_channel.py"))


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
