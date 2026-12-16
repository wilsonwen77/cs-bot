"""Release guard for customer-word truth and fail-closed deployment scope."""
from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.line_menu import detect, detect_contextual, response


ROOT = pathlib.Path(__file__).resolve().parents[1]


def false_emergency_alias():
    return SimpleNamespace(target_type="menu", target_kind="wandering_emergency")


class ReplyTruthReleaseTests(unittest.TestCase):
    def test_allow_actual_missing_person_retains_emergency_route(self):
        self.assertEqual(detect("媽媽現在走失了，找不到人"), "wandering_emergency")

    def test_deny_exploratory_family_question_under_false_alias(self):
        with patch("app.line_menu.detect_alias", return_value=false_emergency_alias()):
            self.assertEqual(detect("我想幫媽媽了解外出安全"), "family_plan")

    def test_dependency_institution_quote_keeps_context_without_invented_word(self):
        customer_history = [{"role": "user", "content": "我們是日照中心，想了解外出安全導入"}]
        self.assertEqual(detect_contextual("報價", customer_history), "institution_service_ready")
        for _ in range(3):
            reply, options = response("institution_service_ready")
            self.assertNotIn("這句「都有」", reply)
            self.assertNotIn("您說的「都有」", reply)
            self.assertIn("聯絡客服人員", options)

    def test_mutant_false_emergency_alias_does_not_override_family_question(self):
        with patch("app.line_menu.detect_alias", return_value=false_emergency_alias()):
            self.assertNotEqual(detect("我想幫媽媽了解外出安全"), "wandering_emergency")

    def test_intentional_missing_knife_blocks_apply_without_runtime_write(self):
        with tempfile.TemporaryDirectory(prefix="ut-truth-no-knife-") as tmp:
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "deploy_files.py"),
                 "--rev", "266ada9", "--commits", "266ada9", "--apply",
                 "--runtime", tmp],
                cwd=ROOT, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30,
            )
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertIn("KNIFE_REQUIRED", proc.stderr)
            self.assertEqual(list(pathlib.Path(tmp).iterdir()), [])


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
