from pathlib import Path
import asyncio
import hashlib
import sys
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.background_jobs import ClaimedJob, JobContractError, StagedEmbeddingItem
from app.background_worker import (
    BackgroundWorkerBlocked, operation_for_job, process_embedding_stage,
    process_staged_embedding, subject_kind_for_job,
)
from app.llm import ProviderCallFailed


class BackgroundProviderWorkerPrimitive(unittest.TestCase):
    def job(self, kind="qa_import") -> ClaimedJob:
        return ClaimedJob(
            id=uuid4(), tenant_id=21, kind=kind, request_id=uuid4(),
            lease_owner=uuid4(), lease_token=uuid4(), attempt_count=1,
        )

    def digest(self, text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def test_job_kind_maps_to_ledger_subject_and_operation(self):
        self.assertEqual("embedding_import", operation_for_job("qa_import"))
        self.assertEqual("import", subject_kind_for_job("qa_import"))
        self.assertEqual("embedding_publish", operation_for_job("knowledge_publish"))
        self.assertEqual("knowledge_publish", subject_kind_for_job("knowledge_publish"))

    def test_new_provider_event_orders_ledger_dispatch_provider_finalize_and_save(self):
        job = self.job()
        event_id = uuid4()
        calls = []

        async def begin_event(*args, **kwargs):
            calls.append(("begin", args[1], args[2], kwargs))
            return event_id

        async def attach(*_args, **kwargs):
            calls.append(("attach", kwargs["event_id"]))
            return True

        async def dispatch(*_args, **kwargs):
            calls.append(("dispatch", kwargs["event_id"]))
            return True

        async def provider(text):
            calls.append(("provider", text))
            return [0.0] * 1024

        async def complete(*_args, **kwargs):
            calls.append(("complete", kwargs["event_id"], kwargs["latency_ms"]))
            return True

        with patch("app.background_worker.begin", begin_event), \
             patch("app.background_worker.attach_event", attach), \
             patch("app.background_worker.mark_dispatched_for_job", dispatch), \
             patch("app.background_worker.complete_artifact_for_job", complete):
            result = asyncio.run(process_staged_embedding(
                object(), job=job, lease_token=job.lease_token, item_no=0,
                content="private chunk", content_hash=self.digest("private chunk"),
                embedding_state="pending", embed_provider=provider))

        self.assertEqual(result.event_id, event_id)
        self.assertEqual([c[0] for c in calls], ["begin", "attach", "dispatch", "provider", "complete"])
        self.assertEqual(calls[0][1:3], ("embedding_import", "self-hosted-bge"))
        self.assertNotIn("parent_event_id", calls[0][3])
        self.assertNotIn("private chunk", repr(calls[:3] + calls[4:]))

    def test_rebuild_is_blocked_until_reset_api_exists(self):
        job = self.job()
        begin_event = AsyncMock(return_value=uuid4())
        provider = AsyncMock(return_value=[0.0] * 1024)
        with patch("app.background_worker.begin", begin_event):
            with self.assertRaisesRegex(BackgroundWorkerBlocked, "WORKER_REBUILD_REQUIRES_RESET_API"):
                asyncio.run(process_staged_embedding(
                    object(), job=job, lease_token=job.lease_token, item_no=0,
                    content="private rebuild", content_hash=self.digest("private rebuild"),
                    embedding_state="pending", reconcile_mode="rebuild_with_new_attempt",
                    embed_provider=provider))
        begin_event.assert_not_awaited()
        provider.assert_not_awaited()

    def test_attach_or_dispatch_denial_prevents_provider_call(self):
        job = self.job()
        provider = AsyncMock(return_value=[0.0] * 1024)

        with patch("app.background_worker.begin", AsyncMock(return_value=uuid4())), \
             patch("app.background_worker.attach_event", AsyncMock(return_value=False)):
            with self.assertRaisesRegex(BackgroundWorkerBlocked, "WORKER_EVENT_ATTACH_DENIED"):
                asyncio.run(process_staged_embedding(
                    object(), job=job, lease_token=job.lease_token, item_no=0,
                    content="private", content_hash=self.digest("private"),
                    embedding_state="pending", embed_provider=provider))
        provider.assert_not_awaited()

        with patch("app.background_worker.mark_dispatched_for_job", AsyncMock(return_value=False)):
            with self.assertRaisesRegex(BackgroundWorkerBlocked, "WORKER_EVENT_DISPATCH_DENIED"):
                asyncio.run(process_staged_embedding(
                    object(), job=job, lease_token=job.lease_token, item_no=0,
                    content="private", content_hash=self.digest("private"),
                    embedding_state="event_reserved", event_id=uuid4(),
                    event_status="pending", dispatch_status="not_dispatched",
                    embed_provider=provider))
        provider.assert_not_awaited()

    def test_content_hash_mismatch_blocks_before_ledger_or_provider(self):
        job = self.job()
        begin_event = AsyncMock(return_value=uuid4())
        provider = AsyncMock(return_value=[0.0] * 1024)
        with patch("app.background_worker.begin", begin_event):
            with self.assertRaisesRegex(BackgroundWorkerBlocked, "WORKER_CONTENT_HASH_MISMATCH"):
                asyncio.run(process_staged_embedding(
                    object(), job=job, lease_token=job.lease_token, item_no=0,
                    content="private B", content_hash=self.digest("private A"),
                    embedding_state="pending", embed_provider=provider))
        begin_event.assert_not_awaited()
        provider.assert_not_awaited()

    def test_zero_provider_and_ready_artifact_do_not_call_provider(self):
        job = self.job()
        provider = AsyncMock(return_value=[0.0] * 1024)
        no_provider = asyncio.run(process_staged_embedding(
            object(), job=job, lease_token=job.lease_token, item_no=0,
            content="private", content_hash=self.digest("private"), embedding_state="pending",
            reconcile_mode="revalidate_without_provider", embed_provider=provider))
        ready = asyncio.run(process_staged_embedding(
            object(), job=job, lease_token=job.lease_token, item_no=1,
            content="private", content_hash=self.digest("private"), embedding_state="artifact_ready",
            event_id=uuid4(), event_status="succeeded", dispatch_status="dispatched",
            embed_provider=provider))
        self.assertEqual(no_provider.action, "NO_PROVIDER")
        self.assertEqual(ready.action, "USE_READY_ARTIFACT")
        provider.assert_not_awaited()

    def test_provider_failure_is_normalized_and_finalized_without_raw_detail(self):
        job = self.job()
        event_id = uuid4()
        failed = AsyncMock(return_value=True)

        async def provider(_text):
            raise TimeoutError("raw private provider timeout")

        with patch("app.background_worker.mark_dispatched_for_job", AsyncMock(return_value=True)), \
             patch("app.background_worker.fail", failed):
            with self.assertRaisesRegex(ProviderCallFailed, "PROVIDER_CALL_FAILED:timeout") as raised:
                asyncio.run(process_staged_embedding(
                    object(), job=job, lease_token=job.lease_token, item_no=0,
                    content="private", content_hash=self.digest("private"),
                    embedding_state="event_reserved", event_id=event_id,
                    event_status="pending", dispatch_status="not_dispatched",
                    embed_provider=provider))
        failed.assert_awaited_once()
        self.assertEqual(failed.await_args.args[1], event_id)
        self.assertEqual(failed.await_args.args[2], "timeout")
        self.assertNotIn("raw private provider timeout", repr(raised.exception))

    def test_invalid_provider_embedding_fails_ledger_before_complete(self):
        job = self.job()
        event_id = uuid4()
        failed = AsyncMock(return_value=True)
        complete = AsyncMock(return_value=True)
        with patch("app.background_worker.mark_dispatched_for_job", AsyncMock(return_value=True)), \
             patch("app.background_worker.fail", failed), \
             patch("app.background_worker.complete_artifact_for_job", complete):
            with self.assertRaisesRegex(ProviderCallFailed, "PROVIDER_CALL_FAILED:invalid_response"):
                asyncio.run(process_staged_embedding(
                    object(), job=job, lease_token=job.lease_token, item_no=0,
                    content="private", content_hash=self.digest("private"),
                    embedding_state="event_reserved", event_id=event_id,
                    event_status="pending", dispatch_status="not_dispatched",
                    embed_provider=AsyncMock(return_value=[0.0] * 1023)))
        self.assertEqual(failed.await_args.args[2], "invalid_response")
        complete.assert_not_awaited()

    def test_malformed_provider_response_is_normalized_as_invalid_response(self):
        job = self.job()
        for value in (None, {"embedding": [0.0]}, "not-a-vector", object(), [0.0, float("nan")], [True] * 1024):
            with self.subTest(value_type=type(value).__name__):
                event_id = uuid4()
                failed = AsyncMock(return_value=True)
                complete = AsyncMock(return_value=True)
                with patch("app.background_worker.mark_dispatched_for_job", AsyncMock(return_value=True)), \
                     patch("app.background_worker.fail", failed), \
                     patch("app.background_worker.complete_artifact_for_job", complete):
                    with self.assertRaisesRegex(ProviderCallFailed, "PROVIDER_CALL_FAILED:invalid_response") as raised:
                        asyncio.run(process_staged_embedding(
                            object(), job=job, lease_token=job.lease_token, item_no=0,
                            content="private", content_hash=self.digest("private"),
                            embedding_state="event_reserved", event_id=event_id,
                            event_status="pending", dispatch_status="not_dispatched",
                            embed_provider=AsyncMock(return_value=value)))
                self.assertEqual(failed.await_args.args[2], "invalid_response")
                complete.assert_not_awaited()
                self.assertNotIn(repr(value), repr(raised.exception))

    def test_ambiguous_or_missing_event_blocks_without_provider(self):
        job = self.job()
        provider = AsyncMock(return_value=[0.0] * 1024)
        with self.assertRaisesRegex(BackgroundWorkerBlocked, "WORKER_CHUNK_AMBIGUOUS"):
            asyncio.run(process_staged_embedding(
                object(), job=job, lease_token=job.lease_token, item_no=0,
                content="private", content_hash=self.digest("private"),
                embedding_state="event_reserved", event_status="succeeded",
                dispatch_status="dispatched", embed_provider=provider))
        with self.assertRaisesRegex(BackgroundWorkerBlocked, "WORKER_EVENT_MISSING"):
            asyncio.run(process_staged_embedding(
                object(), job=job, lease_token=job.lease_token, item_no=0,
                content="private", content_hash=self.digest("private"),
                embedding_state="event_reserved", event_status="pending",
                dispatch_status="not_dispatched", embed_provider=provider))
        provider.assert_not_awaited()

    def test_embedding_stage_processes_staged_items_and_advances_once_each_side(self):
        job = self.job()
        calls = []
        items = [
            StagedEmbeddingItem(0, "one", self.digest("one"), "pending",
                                None, None, None, None),
            StagedEmbeddingItem(1, "two", self.digest("two"), "artifact_ready",
                                uuid4(), "succeeded", "dispatched", None),
        ]

        async def begin_stage(*_args, **_kwargs):
            calls.append(("begin_stage",))
            return items

        async def advance_job(*_args, **kwargs):
            calls.append(("advance", kwargs["stage"], kwargs["completed_units"], kwargs["total_units"]))
            return True

        async def heartbeat_job(*_args, **_kwargs):
            calls.append(("heartbeat",))
            return True

        async def process_item(*_args, **kwargs):
            calls.append(("process", kwargs["item_no"], kwargs["embedding_state"]))
            action = "CREATE_PROVIDER_EVENT" if kwargs["item_no"] == 0 else "USE_READY_ARTIFACT"
            return type("Result", (), {"action": action})()

        with patch("app.background_worker.begin_embedding_stage", begin_stage), \
             patch("app.background_worker.advance", advance_job), \
             patch("app.background_worker.heartbeat", heartbeat_job), \
             patch("app.background_worker.process_staged_embedding", process_item):
            result = asyncio.run(process_embedding_stage(
                object(), job=job, lease_token=job.lease_token,
                embed_provider=AsyncMock(return_value=[0.0] * 1024)))

        self.assertEqual(calls, [
            ("begin_stage",),
            ("heartbeat",),
            ("process", 0, "pending"),
            ("heartbeat",),
            ("process", 1, "artifact_ready"),
            ("heartbeat",),
            ("advance", "validating", 2, 2),
        ])
        self.assertEqual((result.total, result.provider_events, result.ready_artifacts), (2, 1, 1))

    def test_embedding_stage_precheck_blocks_before_provider(self):
        job = self.job()
        provider = AsyncMock(return_value=[0.0] * 1024)
        with patch("app.background_worker.begin_embedding_stage", AsyncMock(return_value=[])):
            with self.assertRaisesRegex(BackgroundWorkerBlocked, "WORKER_STAGING_PRECHECK_FAILED"):
                asyncio.run(process_embedding_stage(
                    object(), job=job, lease_token=job.lease_token,
                    embed_provider=provider))
        provider.assert_not_awaited()

    def test_begin_embedding_stage_preflight_failures_block_before_provider(self):
        job = self.job()
        provider = AsyncMock(return_value=[0.0] * 1024)
        for reason in ("gap", "unsupported", "expected-total", "bad-hash"):
            with self.subTest(reason=reason):
                with patch("app.background_worker.begin_embedding_stage", AsyncMock(return_value=[])):
                    with self.assertRaisesRegex(BackgroundWorkerBlocked, "WORKER_STAGING_PRECHECK_FAILED"):
                        asyncio.run(process_embedding_stage(
                            object(), job=job, lease_token=job.lease_token,
                            embed_provider=provider))
        provider.assert_not_awaited()

    def test_embedding_stage_timeout_contract_is_validated_before_precheck(self):
        job = self.job()
        provider = AsyncMock(return_value=[0.0] * 1024)
        with patch("app.background_worker.begin_embedding_stage", AsyncMock(return_value=[])):
            with self.assertRaisesRegex(JobContractError, "WORKER_TIMEOUT_INVALID"):
                asyncio.run(process_embedding_stage(
                    object(), job=job, lease_token=job.lease_token,
                    embed_provider=provider, lease_seconds=10, chunk_timeout_seconds=10))
        provider.assert_not_awaited()

    def test_embedding_stage_requires_heartbeat_and_times_out_chunks(self):
        job = self.job()
        item = StagedEmbeddingItem(0, "one", self.digest("one"), "pending", None, None, None, None)
        provider = AsyncMock(return_value=[0.0] * 1024)
        with patch("app.background_worker.begin_embedding_stage", AsyncMock(return_value=[item])), \
             patch("app.background_worker.heartbeat", AsyncMock(return_value=False)):
            with self.assertRaisesRegex(BackgroundWorkerBlocked, "WORKER_HEARTBEAT_DENIED"):
                asyncio.run(process_embedding_stage(
                    object(), job=job, lease_token=job.lease_token,
                    embed_provider=provider))
        provider.assert_not_awaited()

        async def slow_process(*_args, **_kwargs):
            await asyncio.sleep(0.05)
            return type("Result", (), {"action": "CREATE_PROVIDER_EVENT"})()

        with patch("app.background_worker.begin_embedding_stage", AsyncMock(return_value=[item])), \
             patch("app.background_worker.heartbeat", AsyncMock(return_value=True)), \
             patch("app.background_worker.process_staged_embedding", slow_process):
            with self.assertRaisesRegex(BackgroundWorkerBlocked, "WORKER_CHUNK_TIMEOUT"):
                asyncio.run(process_embedding_stage(
                    object(), job=job, lease_token=job.lease_token,
                    embed_provider=provider, chunk_timeout_seconds=0.01))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
