from pathlib import Path
import sys
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.background_jobs import _admin_view


class AdminViewContract(unittest.TestCase):
    def row(self, **changes):
        row = dict(id=uuid4(), kind="qa_import", status="running", stage="embedding",
                   completed_units=2, total_units=None, attempt_count=1, error_code=None,
                   created_at=datetime.now(timezone.utc), last_progress_at=None,
                   next_retry_at=None, base_version=3, candidate_version=4, row_version=2)
        row.update(changes)
        return row

    def test_view_is_allowlisted_and_has_fixed_traditional_chinese(self):
        view = _admin_view(self.row())
        self.assertIn("現行知識庫正常服務", view.status_label)
        forbidden = {"lease_owner", "lease_token", "source_payload", "idempotency_key",
                     "provider_request_id", "content_text"}
        self.assertTrue(forbidden.isdisjoint(view.__dict__))

    def test_unknown_values_never_echo_raw_text(self):
        marker = "postgres://user:secret@example.test/?token=abc"
        view = _admin_view(self.row(status=marker, stage=marker, error_code=marker))
        rendered = repr(view)
        self.assertNotIn(marker, rendered)
        self.assertIn("狀態異常", rendered)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
