from pathlib import Path
import unittest

ROOT = Path(__file__).parents[1]
SQL = (ROOT / "sql" / "014-admin-invite-first-login.sql").read_text(encoding="utf-8")
ADMIN = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
AUTH = (ROOT / "app" / "admin_auth.py").read_text(encoding="utf-8")
MAIN = (ROOT / "app" / "main.py").read_text(encoding="utf-8")


class AdminInviteDeployContractTests(unittest.TestCase):
    def test_migration_is_additive_idempotent_and_hash_only(self):
        self.assertIn("ADD COLUMN IF NOT EXISTS must_change_password", SQL)
        self.assertIn("CREATE TABLE IF NOT EXISTS admin_password_invites", SQL)
        self.assertIn("token_hash CHAR(64) NOT NULL UNIQUE", SQL)
        self.assertNotIn("DROP TABLE", SQL.upper())
        self.assertNotIn("token TEXT", SQL)

    def test_deployed_runtime_has_invite_and_first_login_paths(self):
        self.assertIn('@router.post("/accounts/{user_id}/invite"', ADMIN)
        self.assertIn('@router.get("/invite/{token}"', ADMIN)
        self.assertIn('@router.post("/invite/{token}"', ADMIN)
        self.assertIn('@router.get("/change-password"', ADMIN)
        self.assertIn('@router.post("/change-password"', ADMIN)
        self.assertIn("actor.must_change_password", MAIN)

    def test_password_delivery_never_depends_on_plaintext_email(self):
        self.assertIn("Email 只寄入口、帳號與角色", ADMIN)
        self.assertIn("不要把密碼明文放進 Email", ADMIN)
        self.assertIn("token_hash(token)", AUTH)
        self.assertNotIn("send_password", ADMIN + AUTH)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
