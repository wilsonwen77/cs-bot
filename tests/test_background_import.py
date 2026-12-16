from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.background_import import (
    PreparedImportUnavailable,
    chunk_hashes,
    prepared_import_fingerprint,
    submit_prepared_import_job,
)
from app.background_jobs import JobContractError


class BackgroundImportContracts(unittest.TestCase):
    def test_prepared_import_fingerprint_is_content_manifest_bound(self):
        first = prepared_import_fingerprint("markdown_import", "manual://source", ["a", "b"])
        self.assertEqual(first, prepared_import_fingerprint("markdown_import", "manual://source", ["a", "b"]))
        self.assertNotEqual(first, prepared_import_fingerprint("markdown_import", "manual://source", ["a"]))
        self.assertNotEqual(first, prepared_import_fingerprint("markdown_import", "manual://source", ["b", "a"]))

    def test_prepared_import_rejects_empty_or_invalid_chunks(self):
        with self.assertRaisesRegex(JobContractError, "IMPORT_CHUNKS_INVALID"):
            chunk_hashes([])
        with self.assertRaisesRegex(JobContractError, "IMPORT_CHUNKS_INVALID"):
            chunk_hashes([""])
        with self.assertRaisesRegex(JobContractError, "IMPORT_CHUNKS_INVALID"):
            chunk_hashes(["x"] * 100001)
        with self.assertRaisesRegex(JobContractError, "IMPORT_KIND_INVALID"):
            prepared_import_fingerprint("knowledge_publish", "manual://source", ["a"])

    def test_unexpected_store_error_is_normalized_without_raw_context(self):
        async def boom(*args, **kwargs):
            raise RuntimeError("password=secret manual://raw-source")

        job_id = uuid4()
        lease_token = uuid4()
        with patch("app.background_import.submit", AsyncMock(return_value=job_id)), \
                patch("app.background_import.claim", AsyncMock(
                    return_value=SimpleNamespace(lease_token=lease_token))), \
                patch("app.background_import._best_effort_requeue", AsyncMock(return_value=True)), \
                patch("app.background_import._stage_and_seal_prepared_chunks", boom):
            with self.assertRaises(PreparedImportUnavailable) as caught:
                import asyncio
                asyncio.run(submit_prepared_import_job(
                    object(),
                    tenant_id=1,
                    kind="markdown_import",
                    source_identity="manual://raw-source",
                    chunks=["safe chunk"],
                    request_id=uuid4(),
                ))
        self.assertEqual(str(caught.exception), "IMPORT_STORE_FAILED")
        self.assertIsNone(caught.exception.__cause__)
        self.assertNotIn("secret", repr(caught.exception))
        self.assertNotIn("raw-source", repr(caught.exception))

    def test_failed_failure_record_becomes_recovery_required(self):
        async def boom(*args, **kwargs):
            raise RuntimeError("db detail")

        with patch("app.background_import.submit", AsyncMock(return_value=uuid4())), \
                patch("app.background_import.claim", AsyncMock(
                    return_value=SimpleNamespace(lease_token=uuid4()))), \
                patch("app.background_import._best_effort_requeue", AsyncMock(return_value=False)), \
                patch("app.background_import._stage_and_seal_prepared_chunks", boom):
            with self.assertRaisesRegex(PreparedImportUnavailable, "IMPORT_RECOVERY_REQUIRED"):
                import asyncio
                asyncio.run(submit_prepared_import_job(
                    object(),
                    tenant_id=1,
                    kind="markdown_import",
                    source_identity="manual://source",
                    chunks=["safe chunk"],
                    request_id=uuid4(),
                ))

    def test_submit_error_is_normalized_without_raw_context(self):
        with patch("app.background_import.submit",
                   AsyncMock(side_effect=RuntimeError("secret submit manual://raw-source"))):
            with self.assertRaises(PreparedImportUnavailable) as caught:
                import asyncio
                asyncio.run(submit_prepared_import_job(
                    object(),
                    tenant_id=1,
                    kind="markdown_import",
                    source_identity="manual://raw-source",
                    chunks=["safe chunk"],
                    request_id=uuid4(),
                ))
        self.assertEqual(str(caught.exception), "IMPORT_STORE_FAILED")
        self.assertIsNone(caught.exception.__cause__)
        self.assertNotIn("secret", repr(caught.exception))
        self.assertNotIn("raw-source", repr(caught.exception))

    def test_claim_error_is_normalized_without_raw_context(self):
        with patch("app.background_import.submit", AsyncMock(return_value=uuid4())), \
                patch("app.background_import.claim",
                      AsyncMock(side_effect=RuntimeError("secret claim manual://raw-source"))):
            with self.assertRaises(PreparedImportUnavailable) as caught:
                import asyncio
                asyncio.run(submit_prepared_import_job(
                    object(),
                    tenant_id=1,
                    kind="markdown_import",
                    source_identity="manual://raw-source",
                    chunks=["safe chunk"],
                    request_id=uuid4(),
                ))
        self.assertEqual(str(caught.exception), "IMPORT_STORE_FAILED")
        self.assertIsNone(caught.exception.__cause__)
        self.assertNotIn("secret", repr(caught.exception))
        self.assertNotIn("raw-source", repr(caught.exception))

    def test_prelease_contract_error_stays_contract_error(self):
        with patch("app.background_import.submit",
                   AsyncMock(side_effect=JobContractError("JOB_KIND_INVALID"))):
            with self.assertRaisesRegex(JobContractError, "JOB_KIND_INVALID"):
                import asyncio
                asyncio.run(submit_prepared_import_job(
                    object(),
                    tenant_id=1,
                    kind="markdown_import",
                    source_identity="manual://source",
                    chunks=["safe chunk"],
                    request_id=uuid4(),
                ))

    def test_failure_record_error_becomes_recovery_required_without_raw_context(self):
        async def deterministic_failure(*args, **kwargs):
            raise JobContractError("IMPORT_STAGE_CONFLICT")

        with patch("app.background_import.submit", AsyncMock(return_value=uuid4())), \
                patch("app.background_import.claim", AsyncMock(
                    return_value=SimpleNamespace(lease_token=uuid4()))), \
                patch("app.background_import.fail_safe",
                      AsyncMock(side_effect=RuntimeError("secret fail_safe detail"))), \
                patch("app.background_import._stage_and_seal_prepared_chunks",
                      deterministic_failure):
            with self.assertRaises(PreparedImportUnavailable) as caught:
                import asyncio
                asyncio.run(submit_prepared_import_job(
                    object(),
                    tenant_id=1,
                    kind="markdown_import",
                    source_identity="manual://source",
                    chunks=["safe chunk"],
                    request_id=uuid4(),
                ))
        self.assertEqual(str(caught.exception), "IMPORT_RECOVERY_REQUIRED")
        self.assertIsNone(caught.exception.__cause__)
        self.assertNotIn("secret", repr(caught.exception))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
