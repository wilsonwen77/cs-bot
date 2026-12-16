from pathlib import Path
import sys
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.usage_ledger import (ERROR_CODES, OPERATIONS, UsageContext,
                              UsageContextRequired, UsageLedgerUnavailable, begin,
                              fail, hash_provider_request_id, succeed)

SQL = (ROOT / "sql" / "012-provider-usage-events.sql").read_text(encoding="utf-8")


class UsageLedgerContracts(unittest.TestCase):
    def test_context_requires_pool_tenant_and_uuid(self):
        for args in ((None, 1, uuid4()), (object(), 0, uuid4()), (object(), 1, "bad")):
            with self.assertRaises(UsageContextRequired):
                UsageContext(*args)

    def test_schema_has_tenant_conversation_integrity(self):
        self.assertIn("FOREIGN KEY (conversation_id, tenant_id)", SQL)
        self.assertIn("UNIQUE (id, tenant_id)", SQL)
        self.assertIn("tenant_id INT NOT NULL", SQL)
        self.assertIn("FOREIGN KEY (parent_event_id, tenant_id)", SQL)

    def test_schema_has_no_content_columns_or_estimated_tokens(self):
        lowered = SQL.lower()
        for forbidden in ("prompt", "answer", "raw_error", "external_user", "estimated_token"):
            self.assertNotIn(forbidden, lowered)
        self.assertIn("dispatch_status", lowered)
        self.assertIn("usage_state", lowered)

    def test_operations_and_error_codes_are_allowlisted(self):
        self.assertIn("llm_main", OPERATIONS)
        self.assertIn("embedding_publish", OPERATIONS)
        self.assertIn("timeout", ERROR_CODES)
        self.assertNotIn("raw_exception", ERROR_CODES)

    def test_provider_request_id_is_hashed(self):
        raw = "provider-secret-request-id"
        hashed = hash_provider_request_id(raw)
        self.assertEqual(len(hashed), 64)
        self.assertNotIn(raw, hashed)

    def test_subject_cannot_be_freeform_personal_data(self):
        with self.assertRaises(UsageContextRequired):
            UsageContext(object(), 1, uuid4(), subject_kind="admin_preview",
                         subject_id="person@example.com")
        with self.assertRaises(UsageContextRequired):
            UsageContext(object(), 1, uuid4(), subject_kind="freeform")
        for pii in ("0912-345-678", "A123456789", "U" + "a" * 32):
            with self.assertRaises(UsageContextRequired):
                UsageContext(object(), 1, uuid4(), subject_kind="admin_preview", subject_id=pii)
        UsageContext(object(), 1, uuid4(), subject_kind="admin_preview", subject_id=str(uuid4()))
        UsageContext(object(), 1, uuid4(), conversation_id=1, subject_kind="customer_chat")
        with self.assertRaisesRegex(UsageContextRequired, "USAGE_CUSTOMER_SUBJECT_INVALID"):
            UsageContext(object(), 1, uuid4(), subject_kind="customer_chat")
        with self.assertRaisesRegex(UsageContextRequired, "USAGE_CONVERSATION_SUBJECT_INVALID"):
            UsageContext(object(), 1, uuid4(), conversation_id=1)

    def test_usage_state_and_negative_latency_fail_closed(self):
        class NeverAcquire:
            def acquire(self):
                raise AssertionError("validation must happen before database access")

        context = UsageContext(NeverAcquire(), 1, uuid4())
        with self.assertRaisesRegex(ValueError, "USAGE_REPORTED_WITHOUT_TOKENS"):
            __import__("asyncio").run(succeed(context, uuid4(), usage_state="reported"))
        with self.assertRaisesRegex(ValueError, "USAGE_UNREPORTED_WITH_TOKENS"):
            __import__("asyncio").run(succeed(context, uuid4(), usage_state="not_reported", input_tokens=1))
        with self.assertRaisesRegex(ValueError, "USAGE_VALUE_NEGATIVE"):
            __import__("asyncio").run(fail(context, uuid4(), "timeout", latency_ms=-1))

    def test_ledger_dependency_failure_is_fail_closed(self):
        class BrokenAcquire:
            async def __aenter__(self):
                raise RuntimeError("database offline")
            async def __aexit__(self, *_):
                return False

        class BrokenPool:
            def acquire(self):
                return BrokenAcquire()

        context = UsageContext(BrokenPool(), 1, uuid4())
        with self.assertRaisesRegex(UsageLedgerUnavailable, "USAGE_LEDGER_BEGIN_FAILED"):
            __import__("asyncio").run(begin(context, "llm_main", "provider"))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
