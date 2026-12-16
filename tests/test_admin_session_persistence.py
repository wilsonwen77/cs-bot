from pathlib import Path
import unittest

ROOT = Path(__file__).parents[1]
AUTH = (ROOT / "app" / "admin_auth.py").read_text(encoding="utf-8")
ADMIN = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
MAIN = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
SQL = (ROOT / "sql" / "007-admin-sessions.sql").read_text(encoding="utf-8")


class AdminSessionPersistenceTests(unittest.TestCase):
    def test_database_stores_hash_not_raw_token(self):
        self.assertIn("token_hash", SQL)
        self.assertNotIn("\n    token     ", SQL.lower())
        self.assertIn("hashlib.sha256", AUTH)
        self.assertIn("token_hash(token)", AUTH)

    def test_restore_is_fail_closed(self):
        for clause in ("s.revoked_at IS NULL", "s.expires_at>NOW()", "u.is_active"):
            self.assertIn(clause, AUTH)
        self.assertIn("restore_session(pool, cookie_token)", MAIN)

    def test_logout_and_disable_revoke_durable_sessions(self):
        self.assertIn("revoke_session(request.app.state.pool", ADMIN)
        self.assertIn("revoke_user_sessions(request.app.state.pool", ADMIN)
        self.assertIn("SET revoked_at=NOW()", AUTH)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
