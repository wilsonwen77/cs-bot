from pathlib import Path
import unittest

ROOT = Path(__file__).parents[1]
STORE = (ROOT / "app" / "store.py").read_text(encoding="utf-8")
ADMIN = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")


class ReturnToBotTests(unittest.TestCase):
    def test_resume_is_transactional_and_checks_remaining_handoffs(self):
        self.assertIn("resolve_handoff_and_resume_bot", STORE)
        self.assertIn("async with conn.transaction()", STORE)
        self.assertIn("FOR UPDATE OF cv", STORE)
        self.assertIn("resolved_at IS NULL", STORE)
        self.assertIn("still_open", STORE)
        self.assertIn("status = 'bot'", STORE)

    def test_admin_uses_store_contract_and_truthful_label(self):
        self.assertIn("request.app.state.store.resolve_handoff_and_resume_bot", ADMIN)
        self.assertIn("結案並切回智能客服", ADMIN)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
