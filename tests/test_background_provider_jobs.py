from pathlib import Path
import asyncio
import sys
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.background_jobs import (
    JobContractError, chunk_manifest_hash, fingerprint, claim, advance, submit,
    plan_chunk_action,
)

SQL = (ROOT / "sql" / "013-background-provider-jobs.sql").read_text(encoding="utf-8")


class ResultPool:
    def __init__(self, row=None, result="UPDATE 0"):
        self.row, self.result = row, result
    def acquire(self): return self
    async def __aenter__(self): return self
    async def __aexit__(self, *_): return False
    async def fetchrow(self, *_args): return self.row
    async def execute(self, *_args): return self.result


class BackgroundJobContracts(unittest.TestCase):
    def test_fingerprint_is_stable_and_sensitive_to_options(self):
        a = fingerprint("markdown_import", "source", {"b": 2, "a": 1})
        self.assertEqual(a, fingerprint("markdown_import", "source", {"a": 1, "b": 2}))
        self.assertNotEqual(a, fingerprint("markdown_import", "source", {"a": 2}))

    def test_chunk_manifest_hash_is_ordered_and_strict(self):
        pairs = [(0, "a" * 64), (1, "b" * 64)]
        self.assertEqual(chunk_manifest_hash(pairs), chunk_manifest_hash(list(pairs)))
        self.assertNotEqual(chunk_manifest_hash(pairs), chunk_manifest_hash([(0, "b" * 64), (1, "a" * 64)]))
        with self.assertRaisesRegex(JobContractError, "JOB_CHUNK_MANIFEST_INVALID"):
            chunk_manifest_hash([(1, "a" * 64)])
        with self.assertRaisesRegex(JobContractError, "JOB_CHUNK_MANIFEST_INVALID"):
            chunk_manifest_hash([(0, "not-hex")])

    def test_schema_is_tenant_bound_and_has_no_raw_error(self):
        self.assertIn("FOREIGN KEY (job_id, tenant_id)", SQL)
        self.assertIn("UNIQUE (id, tenant_id)", SQL)
        self.assertNotIn("raw_error", SQL.lower())
        self.assertIn("blocked_manual", SQL)
        self.assertIn("FOREIGN KEY (embedding_event_id, tenant_id)", SQL)

    def test_all_cli_job_kinds_are_explicit(self):
        for kind in ("markdown_import", "wordpress_import", "qa_import", "site60b_import"):
            self.assertIn(kind, SQL)
            self.assertEqual(len(fingerprint(kind, "opaque-source")), 64)

    def test_claim_is_compare_and_swap(self):
        self.assertIsNone(asyncio.run(claim(ResultPool(), job_id=uuid4(), tenant_id=1,
                                            worker_id=uuid4())))

    def test_cross_worker_or_expired_progress_is_denied(self):
        ok = asyncio.run(advance(ResultPool(result="UPDATE 0"), job_id=uuid4(), tenant_id=1,
                                 worker_id=uuid4(), lease_token=uuid4(),
                                 stage="embedding", completed_units=1))
        self.assertFalse(ok)

    def test_invalid_progress_fails_before_store(self):
        with self.assertRaisesRegex(JobContractError, "JOB_PROGRESS_INVALID"):
            asyncio.run(advance(None, job_id=uuid4(), tenant_id=1, worker_id=uuid4(), lease_token=uuid4(),
                                stage="finished", completed_units=1))
        with self.assertRaisesRegex(JobContractError, "JOB_PROGRESS_INVALID"):
            asyncio.run(advance(None, job_id=uuid4(), tenant_id=1, worker_id=uuid4(), lease_token=uuid4(),
                                stage="embedding", completed_units=2, total_units=1))

    def test_secret_source_payload_is_rejected_before_store(self):
        urls = [
            "https://example.test/?access_token=secret",
            "https://example.test/?password=secret",
            "https://example.test/?api_key=secret",
            "https://example.test/?token=secret",
            "https://example.test/?client_secret=secret",
            "https://user:pass@example.test/path",
            "https://example.test/?client%5Fsecret=secret",
        ]
        for url in urls:
            with self.subTest(url=url):
                with self.assertRaisesRegex(JobContractError, "JOB_SOURCE_PAYLOAD_INVALID"):
                    asyncio.run(submit(object(), tenant_id=1, kind="qa_import",
                                       idempotency_key="a" * 64, request_id=uuid4(),
                                       source_payload={"url": url}))

    def test_non_finite_artifact_is_rejected(self):
        from app.background_jobs import save_artifact
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaisesRegex(JobContractError, "JOB_ARTIFACT_INVALID"):
                asyncio.run(save_artifact(None, job_id=uuid4(), tenant_id=1,
                    worker_id=uuid4(), lease_token=uuid4(), item_no=0,
                    event_id=uuid4(), content_hash="a" * 64,
                    embedding=[0.0] * 1023 + [bad]))

    def test_schema_quarantines_ambiguous_retry(self):
        source = (ROOT / "app" / "background_jobs.py").read_text(encoding="utf-8")
        self.assertIn("s.embedding_state='event_reserved'", source)
        self.assertIn("e.dispatch_status='dispatched'", source)
        self.assertIn("mark_dispatched_for_job", source)

    def test_chunk_action_planner_freezes_provider_cardinality_rules(self):
        cases = [
            (None, "pending", None, None, "CREATE_PROVIDER_EVENT"),
            ("normal", "pending", None, None, "CREATE_PROVIDER_EVENT"),
            ("rebuild_with_new_attempt", "pending", None, None, "CREATE_REBUILD_EVENT"),
            ("rebuild_with_new_attempt", "artifact_ready", "succeeded", "dispatched", "BLOCK_AMBIGUOUS"),
            ("rebuild_with_new_attempt", "event_reserved", "pending", "not_dispatched", "BLOCK_AMBIGUOUS"),
            (None, "event_reserved", "pending", "not_dispatched", "REUSE_PENDING_EVENT"),
            (None, "event_reserved", "pending", "dispatched", "BLOCK_AMBIGUOUS"),
            (None, "event_reserved", "succeeded", "dispatched", "BLOCK_AMBIGUOUS"),
            (None, "event_reserved", "failed", "not_dispatched", "BLOCK_AMBIGUOUS"),
            (None, "failed", "failed", "not_dispatched", "BLOCK_AMBIGUOUS"),
            (None, "blocked_manual", "pending", "not_dispatched", "BLOCK_AMBIGUOUS"),
            (None, "artifact_ready", "succeeded", "dispatched", "USE_READY_ARTIFACT"),
            ("revalidate_without_provider", "pending", None, None, "NO_PROVIDER"),
            ("revalidate_without_provider", "event_reserved", "pending", "not_dispatched", "BLOCK_AMBIGUOUS"),
            ("revalidate_without_provider", "event_reserved", "pending", "dispatched", "BLOCK_AMBIGUOUS"),
            ("revalidate_without_provider", "event_reserved", "succeeded", "dispatched", "BLOCK_AMBIGUOUS"),
            ("revalidate_without_provider", "event_reserved", "failed", "not_dispatched", "BLOCK_AMBIGUOUS"),
            ("publish_verified_candidate", "pending", None, None, "NO_PROVIDER"),
            ("publish_verified_candidate", "artifact_ready", "succeeded", "dispatched", "USE_READY_ARTIFACT"),
            ("publish_verified_candidate", "event_reserved", "pending", "not_dispatched", "BLOCK_AMBIGUOUS"),
            ("publish_verified_candidate", "event_reserved", "pending", "dispatched", "BLOCK_AMBIGUOUS"),
            ("publish_verified_candidate", "event_reserved", "succeeded", "dispatched", "BLOCK_AMBIGUOUS"),
            ("publish_verified_candidate", "event_reserved", "failed", "not_dispatched", "BLOCK_AMBIGUOUS"),
            ("typo_mode", "pending", None, None, "BLOCK_AMBIGUOUS"),
        ]
        for mode, state, event_status, dispatch_status, expected in cases:
            with self.subTest(mode=mode, state=state, event_status=event_status,
                              dispatch_status=dispatch_status):
                self.assertEqual(expected, plan_chunk_action(
                    reconcile_mode=mode, embedding_state=state,
                    event_status=event_status, dispatch_status=dispatch_status))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
