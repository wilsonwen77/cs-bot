"""Release-specific guard: the family/outdoor chain and knife gate stay fail-closed."""
from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from app.conversation_state import derive_conversation_state
from app.line_menu import detect, detect_contextual


ROOT = pathlib.Path(__file__).resolve().parents[1]
FAMILY_HISTORY = [
    {"role": "user", "content": "我想幫媽媽了解外出安全"},
    {"role": "assistant", "content": "若媽媽去日照中心，也可評估外出提醒。"},
]


def family_role_is_safe() -> bool:
    state = derive_conversation_state("都有", FAMILY_HISTORY)
    return state.role_guess == "family" and state.suggested_route != "institution_service_ready"


class ReplyReleaseGuardTests(unittest.TestCase):
    def test_family_assistant_example_does_not_create_institution_lead(self):
        self.assertTrue(family_role_is_safe())
        self.assertEqual(detect("外出安全"), "daycare_outdoor")
        self.assertIsNone(detect_contextual("外出安全", FAMILY_HISTORY))

    def test_real_institution_still_keeps_quote_route(self):
        history = [{"role": "user", "content": "我們是日照中心，想了解外出安全導入"}]
        self.assertEqual(detect_contextual("想報價", history), "institution_service_ready")

    def test_mutation_of_customer_role_is_caught(self):
        with patch("app.conversation_state._role_guess", return_value="institution"):
            self.assertFalse(family_role_is_safe(), "mutant must violate the release guard")

    def test_deploy_without_registered_knife_is_blocked_before_any_write(self):
        with tempfile.TemporaryDirectory(prefix="ut-release-no-knife-") as tmp:
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "deploy_files.py"),
                 "--rev", "HEAD", "--commits", "HEAD", "--apply",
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
