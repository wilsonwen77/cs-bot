"""Prepared import chunks routed into durable background provider jobs.

封存中（2026-09-01 團隊 拍板）：本模組尚未接上真產線，正式路徑呼叫 0 次。
背景匯入功能蓋到一半就停工——worker 迴圈、CLI 路由與後台介面都還沒做，
sql/013-background-provider-jobs.sql 也還沒套用到資料庫。
保留而不刪除的理由：測試覆蓋完整，日後真要做背景匯入時撿回來比重寫快。
要接上請先讀 docs/ARCHIVED-BACKGROUND-IMPORT-20260901.md。

This module intentionally does not fetch sources, call embedding providers or
write production KB tables.  It is the narrow bridge from a completed splitter
receipt into the plan -> stage -> seal job pipeline.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from uuid import UUID, uuid4

from .background_jobs import (
    JobContractError,
    claim,
    fail_safe,
    fingerprint,
    submit,
)


IMPORT_JOB_KINDS = frozenset({
    "markdown_import", "wordpress_import", "qa_import", "site60b_import",
})
MAX_PREPARED_CHUNKS = 100000
MAX_PREPARED_BYTES = 64 * 1024 * 1024


class PreparedImportUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class PreparedImportJob:
    job_id: UUID
    tenant_id: int
    kind: str
    total_chunks: int
    manifest_hash: str | None
    claimed: bool
    worker_id: UUID | None
    lease_token: UUID | None


def chunk_hashes(chunks: list[str]) -> list[str]:
    if (not chunks
            or len(chunks) > MAX_PREPARED_CHUNKS
            or any(not chunk or len(chunk.encode("utf-8")) > 262144 for chunk in chunks)):
        raise JobContractError("IMPORT_CHUNKS_INVALID")
    if sum(len(chunk.encode("utf-8")) for chunk in chunks) > MAX_PREPARED_BYTES:
        raise JobContractError("IMPORT_CHUNKS_INVALID")
    return [hashlib.sha256(chunk.encode("utf-8")).hexdigest() for chunk in chunks]


def _chunk_manifest_hash_from_hashes(hashes: list[str]) -> str:
    payload = "[" + ",".join(
        f'[{item_no},"{content_hash}"]'
        for item_no, content_hash in enumerate(hashes)
    ) + "]"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def prepared_import_fingerprint(kind: str, source_identity: str,
                                chunks: list[str]) -> str:
    if kind not in IMPORT_JOB_KINDS:
        raise JobContractError("IMPORT_KIND_INVALID")
    hashes = chunk_hashes(chunks)
    return fingerprint(kind, source_identity, {
        "chunk_count": len(hashes),
        "chunk_manifest_hash": _chunk_manifest_hash_from_hashes(hashes),
    })


async def _stage_and_seal_prepared_chunks(
    pool,
    *,
    job_id: UUID,
    tenant_id: int,
    worker_id: UUID,
    lease_token: UUID,
    chunks: list[str],
    hashes: list[str],
    manifest: str,
) -> str:
    async with pool.acquire() as conn:
        async with conn.transaction():
            job = await conn.fetchrow("""SELECT i.expected_total,i.chunk_manifest_hash,
              i.manifest_sealed_at
              FROM background_provider_jobs j
              JOIN background_provider_job_inputs i
                ON i.job_id=j.id AND i.tenant_id=j.tenant_id
              WHERE j.id=$1 AND j.tenant_id=$2 AND j.status='running'
                AND j.stage='preparing' AND j.lease_owner=$3
                AND j.lease_token=$4 AND j.lease_expires_at>NOW()
              FOR UPDATE OF j,i""", job_id, tenant_id, worker_id, lease_token)
            if not job:
                raise PreparedImportUnavailable("IMPORT_LEASE_LOST")
            rows = await conn.fetch("""SELECT item_no,content_hash
              FROM background_provider_job_staging
              WHERE job_id=$1 AND tenant_id=$2
              ORDER BY item_no
              FOR UPDATE""", job_id, tenant_id)
            existing = {row["item_no"]: row["content_hash"] for row in rows}
            if len(existing) != len(rows):
                raise JobContractError("IMPORT_STAGE_CONFLICT")
            for item_no, content_hash in existing.items():
                if item_no < 0 or item_no >= len(hashes) or hashes[item_no] != content_hash:
                    raise JobContractError("IMPORT_STAGE_CONFLICT")
            if job["manifest_sealed_at"] is not None:
                if (job["expected_total"] == len(chunks)
                        and job["chunk_manifest_hash"] == manifest
                        and len(existing) == len(chunks)):
                    return manifest
                raise JobContractError("IMPORT_SEAL_CONFLICT")
            if job["expected_total"] is None:
                await conn.execute("""UPDATE background_provider_job_inputs SET
                  expected_total=$3
                  WHERE job_id=$1 AND tenant_id=$2 AND expected_total IS NULL
                    AND manifest_sealed_at IS NULL""", job_id, tenant_id, len(chunks))
            elif job["expected_total"] != len(chunks):
                raise JobContractError("IMPORT_PLAN_CONFLICT")
            missing = [
                (job_id, tenant_id, item_no, chunks[item_no], hashes[item_no])
                for item_no in range(len(chunks))
                if item_no not in existing
            ]
            if missing:
                await conn.executemany("""INSERT INTO background_provider_job_staging
                  (job_id,tenant_id,item_no,content_text,content_hash)
                  VALUES($1,$2,$3,$4,$5)""", missing)
            lease_valid = await conn.fetchval("""SELECT lease_expires_at>clock_timestamp()
              FROM background_provider_jobs
              WHERE id=$1 AND tenant_id=$2 AND status='running'
                AND lease_owner=$3 AND lease_token=$4""",
              job_id, tenant_id, worker_id, lease_token)
            if not lease_valid:
                raise PreparedImportUnavailable("IMPORT_LEASE_LOST")
            await conn.execute(
                "SELECT background_provider_authorize_manifest_seal($1,$2)",
                job_id, tenant_id)
            result = await conn.execute("""UPDATE background_provider_job_inputs SET
              chunk_manifest_hash=$3,manifest_sealed_at=NOW()
              WHERE job_id=$1 AND tenant_id=$2 AND manifest_sealed_at IS NULL""",
              job_id, tenant_id, manifest)
            if result != "UPDATE 1":
                raise JobContractError("IMPORT_SEAL_DENIED")
    return manifest


async def submit_prepared_import_job(
    pool,
    *,
    tenant_id: int,
    kind: str,
    source_identity: str,
    chunks: list[str],
    request_id: UUID | None = None,
    created_by_admin_id: int | None = None,
    worker_id: UUID | None = None,
) -> PreparedImportJob:
    """Submit and seal a prepared import without provider calls or KB writes.

    If a duplicate idempotency key already exists and cannot be claimed by this
    caller, the existing job id is returned with ``claimed=False`` and no new
    staging mutation is attempted.
    """
    if kind not in IMPORT_JOB_KINDS:
        raise JobContractError("IMPORT_KIND_INVALID")
    hashes = chunk_hashes(chunks)
    manifest = _chunk_manifest_hash_from_hashes(hashes)
    job_id: UUID | None = None
    lease = None
    worker = worker_id or uuid4()
    try:
        job_id = await submit(
            pool,
            tenant_id=tenant_id,
            kind=kind,
            idempotency_key=fingerprint(kind, source_identity, {
                "chunk_count": len(chunks),
                "chunk_manifest_hash": manifest,
            }),
            request_id=request_id or uuid4(),
            created_by_admin_id=created_by_admin_id,
            source_payload={
                "source_identity_hash": hashlib.sha256(source_identity.encode("utf-8")).hexdigest(),
                "chunk_count": len(chunks),
            },
        )
        lease = await claim(pool, job_id=job_id, tenant_id=tenant_id, worker_id=worker,
                            lease_seconds=900)
        if not lease:
            return PreparedImportJob(
                job_id=job_id,
                tenant_id=tenant_id,
                kind=kind,
                total_chunks=len(chunks),
                manifest_hash=None,
                claimed=False,
                worker_id=None,
                lease_token=None,
            )
        sealed = await _stage_and_seal_prepared_chunks(
            pool,
            job_id=job_id,
            tenant_id=tenant_id,
            worker_id=worker,
            lease_token=lease.lease_token,
            chunks=chunks,
            hashes=hashes,
            manifest=manifest,
        )
        if sealed != manifest:
            raise JobContractError("IMPORT_SEAL_DENIED")
    except JobContractError:
        if job_id is None or lease is None:
            raise
        failed = await _best_effort_fail_safe(
            pool, job_id=job_id, tenant_id=tenant_id, worker_id=worker,
            lease_token=getattr(lease, "lease_token", None))
        if not failed:
            raise PreparedImportUnavailable("IMPORT_RECOVERY_REQUIRED") from None
        raise
    except PreparedImportUnavailable:
        requeued = await _best_effort_requeue(
            pool, job_id=job_id, tenant_id=tenant_id, worker_id=worker,
            lease_token=getattr(lease, "lease_token", None))
        if not requeued:
            raise PreparedImportUnavailable("IMPORT_RECOVERY_REQUIRED") from None
        raise PreparedImportUnavailable("IMPORT_STORE_FAILED") from None
    except Exception:
        requeued = await _best_effort_requeue(
            pool, job_id=job_id, tenant_id=tenant_id, worker_id=worker,
            lease_token=getattr(lease, "lease_token", None))
        if not requeued:
            code = "IMPORT_RECOVERY_REQUIRED" if job_id and lease else "IMPORT_STORE_FAILED"
            raise PreparedImportUnavailable(code) from None
        raise PreparedImportUnavailable("IMPORT_STORE_FAILED") from None
    return PreparedImportJob(
        job_id=job_id,
        tenant_id=tenant_id,
        kind=kind,
        total_chunks=len(chunks),
        manifest_hash=manifest,
        claimed=True,
        worker_id=worker,
        lease_token=lease.lease_token,
    )


async def _best_effort_fail_safe(pool, *, job_id: UUID | None, tenant_id: int,
                                 worker_id: UUID, lease_token: UUID | None) -> bool:
    if job_id is None or lease_token is None:
        return False
    try:
        return await fail_safe(
            pool,
            job_id=job_id,
            tenant_id=tenant_id,
            worker_id=worker_id,
            lease_token=lease_token,
            error_code="invalid_source",
        )
    except Exception:
        return False


async def _best_effort_requeue(pool, *, job_id: UUID | None, tenant_id: int,
                               worker_id: UUID, lease_token: UUID | None) -> bool:
    if job_id is None or lease_token is None:
        return False
    try:
        async with pool.acquire() as conn:
            result = await conn.execute("""UPDATE background_provider_jobs SET
              status='queued',stage='queued',lease_owner=NULL,lease_token=NULL,
              lease_expires_at=NULL,retry_reason_code=NULL,error_code=NULL,
              updated_at=NOW()
              WHERE id=$1 AND tenant_id=$2 AND status='running'
                AND lease_owner=$3 AND lease_token=$4
                AND NOT EXISTS (
                  SELECT 1 FROM provider_usage_events e
                  WHERE e.tenant_id=$2 AND e.subject_id=$1::text
                )""", job_id, tenant_id, worker_id, lease_token)
    except Exception:
        return False
    return result == "UPDATE 1"
