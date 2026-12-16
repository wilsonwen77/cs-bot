from pathlib import Path
import asyncio
import sys
import unittest
from types import SimpleNamespace
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.background_jobs import JobContractError, reconcile


class FakeConn:
    def __init__(self, result="UPDATE 1"):
        self.result, self.calls = result, []
    def transaction(self): return self
    async def __aenter__(self): return self
    async def __aexit__(self, *_): return False
    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        return self.result if sql.lstrip().startswith("UPDATE") else "INSERT 0 1"


class FakePool:
    def __init__(self, conn): self.conn = conn
    def acquire(self): return self.conn


class ReconcileContract(unittest.TestCase):
    def test_supervisor_cannot_publish(self):
        actor = SimpleNamespace(role="supervisor", tenant_ids={1}, user_id=7)
        with self.assertRaisesRegex(JobContractError, "JOB_PUBLISH_ROLE_REQUIRED"):
            asyncio.run(reconcile(None, actor, tenant_id=1, job_id=uuid4(),
                                  action="approve_candidate_publish", reason="已核對",
                                  expected_row_version=1))

    def test_stale_version_returns_conflict_without_audit(self):
        conn = FakeConn("UPDATE 0")
        actor = SimpleNamespace(role="admin", tenant_ids=set(), user_id=1)
        result = asyncio.run(reconcile(FakePool(conn), actor, tenant_id=2, job_id=uuid4(),
                                       action="revalidate_candidate", reason="重新驗證候選版本",
                                       expected_row_version=9))
        self.assertEqual(result, "VERSION_CONFLICT")
        self.assertEqual(len(conn.calls), 1)

    def test_all_four_actions_are_explicit_and_audited(self):
        actor = SimpleNamespace(role="admin", tenant_ids=set(), user_id=1)
        for action in ("keep_active_discard_candidate", "revalidate_candidate",
                       "rebuild_candidate", "approve_candidate_publish"):
            conn = FakeConn()
            self.assertEqual("ACCEPTED", asyncio.run(reconcile(
                FakePool(conn), actor, tenant_id=2, job_id=uuid4(), action=action,
                reason="管理員明確確認", expected_row_version=1)))
            self.assertEqual(len(conn.calls), 2)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
