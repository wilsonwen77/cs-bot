"""Contract: every customer-visible button must have a deterministic destination."""
from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import HUMAN_REQUEST_KEYWORDS
from app.handoff_flow import advance, offer
from app.line_menu import REPLIES, detect, response
from app.channels.line_channel import WELCOME_OPTIONS


def _is_human_action(label: str) -> bool:
    value = label.lower()
    return any(keyword.lower() in value for keyword in HUMAN_REQUEST_KEYWORDS)


class AllButtonRouteTests(unittest.TestCase):
    def test_every_welcome_and_menu_button_has_answer_or_handoff(self):
        labels = list(WELCOME_OPTIONS)
        for _, options in REPLIES.values():
            labels.extend(options)
        for label in dict.fromkeys(labels):
            with self.subTest(label=label):
                if _is_human_action(label):
                    self.assertTrue(label.strip())
                    continue
                kind = detect(label)
                self.assertIsNotNone(kind, f"按鈕沒有意圖：{label}")
                self.assertIn(kind, REPLIES, f"按鈕意圖沒有回答：{label} -> {kind}")
                text, next_options = response(kind)
                self.assertTrue(text.strip(), f"按鈕回答為空：{label}")
                self.assertIsInstance(next_options, list)
                self.assertNotIn("這題我還差一點點資料", text)

    def test_handoff_confirmation_buttons_have_valid_transitions(self):
        offered = offer("user_requested")
        self.assertEqual(set(offered.options), {"繼續問智能客服", "確認聯絡客服"})
        cancelled = advance(offered.state, "繼續問智能客服")
        self.assertTrue(cancelled.cancelled)
        contact = advance(offered.state, "確認聯絡客服")
        self.assertEqual(contact.state["step"], "contact_bundle")
        self.assertTrue(contact.text)

    def test_contact_form_buttons_have_valid_transitions(self):
        state = {"step": "contact_bundle", "reason": "user_requested"}
        cancelled = advance(state, "取消留言")
        self.assertTrue(cancelled.cancelled)
        summary = advance(state, "0912-345-678，想了解家庭方案")
        self.assertEqual(summary.state["step"], "consent")
        self.assertEqual(set(summary.options), {"同意並送出", "取消留言"})
        submitted = advance(summary.state, "同意並送出")
        self.assertTrue(submitted.complete)
        self.assertTrue(submitted.text)

    def test_legacy_category_and_time_buttons_remain_consumable(self):
        categories = ["產品特色", "規格尺寸", "APP 功能", "使用協助", "方案報價",
                      "補助申請", "售後服務", "合作洽詢", "其他問題"]
        for label in categories:
            result = advance({"step": "category"}, label)
            self.assertEqual(result.state["step"], "issue", label)
            self.assertTrue(result.text)
        for label in ("平日上午", "平日下午", "不指定"):
            result = advance({"step": "preferred_time"}, label)
            self.assertEqual(result.state["step"], "consent", label)
            self.assertTrue(result.text)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
