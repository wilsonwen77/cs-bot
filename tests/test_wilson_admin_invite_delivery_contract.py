from pathlib import Path
import unittest

ROOT = Path(__file__).parents[1]
INTENT = (ROOT / ".claude/intent/ut-send-wilson-admin-invite-20260831.md").read_text(encoding="utf-8")
EVIDENCE = (ROOT / "evidence/ut-send-wilson-admin-invite-20260831/verification-summary.md").read_text(encoding="utf-8")


class 團隊AdminInviteDeliveryContractTests(unittest.TestCase):
    def test_invite_delivery_scope_is_single_admin_account(self):
        self.assertIn("Create 團隊's production backend admin account", INTENT)
        self.assertIn("role `admin`", INTENT)
        self.assertIn("No creation of other staff accounts", INTENT)

    def test_evidence_does_not_store_invite_secret_or_plaintext_password(self):
        forbidden = ("invite_link=", "/admin/invite/", "plaintext password:", "temporary password")
        for marker in forbidden:
            self.assertNotIn(marker, EVIDENCE)
        self.assertIn("invite token is intentionally not recorded", EVIDENCE)
        self.assertIn("No plaintext password was emailed", EVIDENCE)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
