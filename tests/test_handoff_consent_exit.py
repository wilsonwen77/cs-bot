"""修 1：consent 階段「不用／沒有」不可以等於「同意並送出」。

蓄意違規：把 OPTIONAL_SKIP_TEXTS 裡的「不用」「沒有」加回去，
`test_consent_buyong_does_not_become_submit` 必須紅；
`test_consent_buyongbu_still_skips_optional` 仍綠。
"""
from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.handoff_flow import OPTIONAL_SKIP_TEXTS, advance, offer


def _consent_state() -> dict:
    state = offer("user_request").state
    state = advance(state, "確認聯絡客服").state
    return advance(state, "0912345678 想了解家庭照護方案").state


class HandoffConsentExitTests(unittest.TestCase):
    def test_consent_buyong_does_not_become_submit(self):
        """consent 送「不用」→ 不得變成同意並送出／不得 complete。"""
        state = _consent_state()
        self.assertEqual(state["step"], "consent")
        result = advance(state, "不用")
        self.assertFalse(result.complete, "「不用」不可送出工單")
        self.assertNotEqual(result.state.get("step"), "complete")
        self.assertIn("還沒送出", result.text)

    def test_consent_buyongbu_still_skips_optional(self):
        """consent 送「不用補」→ 仍是跳過選填並送出（不可過度修正）。"""
        state = _consent_state()
        result = advance(state, "不用補")
        self.assertTrue(result.complete)
        self.assertEqual(result.state["step"], "complete")

    def test_consent_meiyou_does_not_become_submit(self):
        state = _consent_state()
        result = advance(state, "沒有")
        self.assertFalse(result.complete)
        self.assertNotEqual(result.state.get("step"), "complete")

    def test_optional_skip_set_no_longer_treats_refuse_as_send(self):
        """原始碼錨點：拒絕語不在 OPTIONAL_SKIP_TEXTS。

        蓄意違規：把「不用」「沒有」加回集合，這一條紅。
        """
        self.assertNotIn("不用", OPTIONAL_SKIP_TEXTS)
        self.assertNotIn("沒有", OPTIONAL_SKIP_TEXTS)
        for keep in ("略過", "先略過", "不用補", "不補", "先送出", "直接送出"):
            self.assertIn(keep, OPTIONAL_SKIP_TEXTS, keep)


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
