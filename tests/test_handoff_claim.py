from pathlib import Path
import unittest

ROOT = Path(__file__).parents[1]
STORE = (ROOT / "app" / "store.py").read_text(encoding="utf-8")
SQL = (ROOT / "sql" / "005-agent-presence.sql").read_text(encoding="utf-8")


class HandoffClaimContractTests(unittest.TestCase):
    def test_claim_is_atomic_tenant_scoped_and_requires_fresh_presence(self):
        self.assertIn("FOR UPDATE OF h", STORE)
        self.assertIn("tenant_id=$2", STORE)
        self.assertIn("last_seen_at >= NOW()", STORE)
        self.assertIn("HANDOFF_ALREADY_CLAIMED", STORE)
        self.assertIn("AGENT_NOT_ACTIVE", STORE)

    def test_migration_is_additive_and_has_constraints(self):
        self.assertIn("CREATE TABLE IF NOT EXISTS agent_presence", SQL)
        self.assertIn("CHECK (status IN ('online', 'busy', 'offline'))", SQL)
        self.assertIn("ADD COLUMN IF NOT EXISTS assigned_session_id", SQL)
        self.assertNotIn("DROP TABLE", SQL.upper())


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
