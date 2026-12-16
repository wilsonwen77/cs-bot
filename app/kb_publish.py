"""Atomic candidate publication for background knowledge jobs.

封存中（2026-09-01 團隊 拍板）：本模組尚未接上真產線，正式路徑呼叫 0 次。
詳見 docs/ARCHIVED-BACKGROUND-IMPORT-20260901.md。


This module never calls a provider. It only validates staged artifacts and moves
them into the active KB inside one database transaction.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from urllib.parse import parse_qsl, unquote, urlsplit
from uuid import UUID

from .retrieval import _to_pgvector


class KnowledgePublishError(ValueError):
    pass


class KnowledgePublishUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class PublishResult:
    tenant_id: int
    job_id: UUID
    base_version: int
    published_version: int
    documents: int
    chunks: int
    receipt: str


def _source_config(source_payload) -> dict:
    if isinstance(source_payload, str):
        source_payload = json.loads(source_payload)
    if not isinstance(source_payload, dict):
        raise KnowledgePublishError("PUBLISH_SOURCE_INVALID")
    category = str(source_payload.get("category") or "background-import").strip()
    title = str(source_payload.get("title") or "背景匯入候選").strip()
    scope = str(source_payload.get("source_scope") or category).strip()
    source_url = source_payload.get("source_url")
    if (not category or len(category) > 80 or not title or len(title) > 200
            or not scope or len(scope) > 128):
        raise KnowledgePublishError("PUBLISH_SOURCE_INVALID")
    if source_url is not None:
        source_url = str(source_url).strip()
        if not source_url or len(source_url) > 500:
            raise KnowledgePublishError("PUBLISH_SOURCE_INVALID")
        _validate_public_source_url(source_url)
    return {"category": category, "title": title, "source_scope": scope,
            "source_url": source_url}


def _validate_public_source_url(value: str) -> None:
    try:
        parsed = urlsplit(value)
    except ValueError as exc:
        raise KnowledgePublishError("PUBLISH_SOURCE_INVALID") from exc
    if parsed.scheme and parsed.scheme not in {"http", "https"}:
        raise KnowledgePublishError("PUBLISH_SOURCE_INVALID")
    if parsed.username or parsed.password:
        raise KnowledgePublishError("PUBLISH_SOURCE_INVALID")
    for key, _ in parse_qsl(parsed.query, keep_blank_values=True):
        decoded = unquote(key).lower()
        if any(part in decoded for part in ("token", "secret", "password", "api_key", "apikey")):
            raise KnowledgePublishError("PUBLISH_SOURCE_INVALID")


def _receipt_payload(*, tenant_id: int, job_id: UUID, job_kind: str,
                     source_revision: str, chunker_version: str,
                     source_config: dict, base_version: int,
                     total_units: int, rows: list[dict]) -> str:
    if not rows:
        raise KnowledgePublishError("PUBLISH_EMPTY_CANDIDATE")
    if len(rows) != total_units:
        raise KnowledgePublishError("PUBLISH_TOTAL_MISMATCH")
    canonical = []
    for expected_item_no, row in enumerate(rows):
        if int(row["item_no"]) != expected_item_no:
            raise KnowledgePublishError("PUBLISH_ITEM_GAP")
        embedding = _embedding_list(row["embedding"])
        content = row.get("content_text")
        if not isinstance(content, str) or not content:
            raise KnowledgePublishError("PUBLISH_CONTENT_INVALID")
        computed_content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if computed_content_hash != row["content_hash"]:
            raise KnowledgePublishError("PUBLISH_CONTENT_HASH_DRIFT")
        expected_subject = (
            ("knowledge_publish", "embedding_publish")
            if job_kind == "knowledge_publish" else ("import", "embedding_import")
        )
        if (row["event_status"] != "succeeded" or row["dispatch_status"] != "dispatched"
                or row["subject_kind"] != expected_subject[0]
                or row["event_operation"] != expected_subject[1]
                or row["subject_id"] != str(job_id)):
            raise KnowledgePublishError("PUBLISH_EVENT_INVALID")
        canonical.append({
            "item_no": int(row["item_no"]),
            "content_hash": computed_content_hash,
            "embedding_hash": hashlib.sha256(
                json.dumps(embedding, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "event_id": str(row["embedding_event_id"]),
            "event_operation": row["event_operation"],
        })
    payload = {
        "tenant_id": tenant_id,
        "job_id": str(job_id),
        "job_kind": job_kind,
        "source_revision": source_revision,
        "chunker_version": chunker_version,
        "source_scope": source_config["source_scope"],
        "category": source_config["category"],
        "title": source_config["title"],
        "source_url": source_config["source_url"],
        "base_version": base_version,
        "total_units": total_units,
        "rows": canonical,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _embedding_list(value) -> list[float]:
    try:
        if isinstance(value, str):
            value = json.loads(value)
        if (not isinstance(value, list) or len(value) != 1024
                or any(not isinstance(v, (int, float)) or isinstance(v, bool) for v in value)):
            raise KnowledgePublishError("PUBLISH_EMBEDDING_INVALID")
        return [float(v) for v in value]
    except KnowledgePublishError:
        raise
    except Exception as exc:
        raise KnowledgePublishError("PUBLISH_EMBEDDING_INVALID") from exc


async def compute_candidate_receipt(conn, *, tenant_id: int, job_id: UUID,
                                    base_version: int) -> str:
    job = await conn.fetchrow("""SELECT j.kind,j.total_units,i.source_revision,
      i.chunker_version,i.source_payload
      FROM background_provider_jobs j
      JOIN background_provider_job_inputs i ON i.job_id=j.id AND i.tenant_id=j.tenant_id
      WHERE j.id=$1 AND j.tenant_id=$2""", job_id, tenant_id)
    if job is None or job["total_units"] is None:
        raise KnowledgePublishError("PUBLISH_JOB_INPUT_MISSING")
    source_config = _source_config(job["source_payload"])
    rows = [dict(row) for row in await conn.fetch("""SELECT s.item_no,s.content_text,
      s.content_hash,s.embedding,s.embedding_event_id,e.status AS event_status,
      e.dispatch_status,e.subject_kind,e.subject_id,e.operation AS event_operation
      FROM background_provider_job_staging s
      JOIN provider_usage_events e ON e.id=s.embedding_event_id AND e.tenant_id=s.tenant_id
      WHERE s.job_id=$1 AND s.tenant_id=$2 AND s.embedding_state='artifact_ready'
      ORDER BY item_no""", job_id, tenant_id)]
    return _receipt_payload(tenant_id=tenant_id, job_id=job_id,
                            job_kind=job["kind"],
                            source_revision=job["source_revision"],
                            chunker_version=job["chunker_version"],
                            source_config=source_config,
                            base_version=base_version,
                            total_units=job["total_units"], rows=rows)


async def mark_candidate_ready(pool, *, tenant_id: int, job_id: UUID,
                               worker_id: UUID, lease_token: UUID) -> str:
    """Recompute the canonical receipt and finalize the job as candidate-ready."""
    from . import background_jobs

    try:
        async with pool.acquire() as conn:
            base_version = int(await conn.fetchval(
                "SELECT COALESCE(version,0) FROM kb_versions WHERE tenant_id=$1",
                tenant_id) or 0)
            receipt = await compute_candidate_receipt(conn, tenant_id=tenant_id,
                                                      job_id=job_id,
                                                      base_version=base_version)
        ok = await background_jobs.finish(pool, job_id=job_id, tenant_id=tenant_id,
                                          worker_id=worker_id,
                                          lease_token=lease_token,
                                          candidate_receipt_hash=receipt,
                                          base_version=base_version)
    except KnowledgePublishError:
        raise
    except Exception as exc:
        raise KnowledgePublishUnavailable("CANDIDATE_FINALIZE_STORE_FAILED") from exc
    if not ok:
        raise KnowledgePublishError("CANDIDATE_FINALIZE_DENIED")
    return receipt


async def publish_verified_candidate(pool, *, tenant_id: int, job_id: UUID,
                                     expected_receipt: str) -> PublishResult:
    """Publish a verified candidate if the active KB version still equals base."""
    if (len(expected_receipt) != 64
            or any(c not in "0123456789abcdef" for c in expected_receipt)):
        raise KnowledgePublishError("PUBLISH_RECEIPT_INVALID")
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                job = await conn.fetchrow("""SELECT j.id,j.tenant_id,j.kind,j.status,
                  j.candidate_verified,j.candidate_receipt_hash,j.base_version,
                  j.total_units,i.source_revision,i.chunker_version,i.source_payload
                  FROM background_provider_jobs j
                  JOIN background_provider_job_inputs i ON i.job_id=j.id AND i.tenant_id=j.tenant_id
                  WHERE j.id=$1 AND j.tenant_id=$2 FOR UPDATE""", job_id, tenant_id)
                if (job is None or job["status"] != "succeeded"
                        or not job["candidate_verified"]
                        or job["candidate_receipt_hash"] != expected_receipt
                        or job["base_version"] is None or job["total_units"] is None):
                    raise KnowledgePublishError("PUBLISH_CANDIDATE_NOT_READY")
                existing = await conn.fetchrow("""SELECT candidate_receipt_hash,
                  base_version,published_version,documents_published,chunks_published
                  FROM background_provider_job_publications
                  WHERE job_id=$1 AND tenant_id=$2 FOR UPDATE""", job_id, tenant_id)
                if existing is not None:
                    if existing["candidate_receipt_hash"] != expected_receipt:
                        raise KnowledgePublishError("PUBLISH_RECEIPT_DRIFT")
                    return PublishResult(tenant_id=tenant_id, job_id=job_id,
                                         base_version=existing["base_version"],
                                         published_version=existing["published_version"],
                                         documents=existing["documents_published"],
                                         chunks=existing["chunks_published"],
                                         receipt=expected_receipt)
                await conn.execute("""INSERT INTO kb_versions(tenant_id,version,updated_at)
                  VALUES($1,0,NOW()) ON CONFLICT(tenant_id) DO NOTHING""", tenant_id)
                active_version = int(await conn.fetchval(
                    "SELECT version FROM kb_versions WHERE tenant_id=$1 FOR UPDATE",
                    tenant_id))
                if active_version != int(job["base_version"]):
                    raise KnowledgePublishError("PUBLISH_BASE_VERSION_DRIFT")
                source_config = _source_config(job["source_payload"])
                rows = [dict(row) for row in await conn.fetch("""SELECT s.item_no,s.content_text,
                  s.content_hash,s.embedding,s.embedding_event_id,e.status AS event_status,
                  e.dispatch_status,e.subject_kind,e.subject_id,e.operation AS event_operation
                  FROM background_provider_job_staging s
                  JOIN provider_usage_events e ON e.id=s.embedding_event_id AND e.tenant_id=s.tenant_id
                  WHERE s.job_id=$1 AND s.tenant_id=$2 AND s.embedding_state='artifact_ready'
                  ORDER BY item_no""", job_id, tenant_id)]
                receipt = _receipt_payload(tenant_id=tenant_id, job_id=job_id,
                                           job_kind=job["kind"],
                                           source_revision=job["source_revision"],
                                           chunker_version=job["chunker_version"],
                                           source_config=source_config,
                                           base_version=active_version,
                                           total_units=job["total_units"], rows=rows)
                if receipt != expected_receipt:
                    raise KnowledgePublishError("PUBLISH_RECEIPT_DRIFT")
                await conn.execute("""DELETE FROM kb_documents
                  WHERE tenant_id=$1 AND category=$2""",
                  tenant_id, source_config["source_scope"])
                document_id = await conn.fetchval("""INSERT INTO kb_documents
                  (tenant_id,title,source_url,category) VALUES($1,$2,$3,$4)
                  RETURNING id""", tenant_id, source_config["title"],
                  source_config["source_url"], source_config["source_scope"])
                for row in rows:
                    await conn.execute("""INSERT INTO kb_chunks
                      (tenant_id,document_id,chunk_index,content,embedding,token_count)
                      VALUES($1,$2,$3,$4,$5,$6)""",
                      tenant_id, document_id, int(row["item_no"]), row["content_text"],
                      _to_pgvector(_embedding_list(row["embedding"])), len(row["content_text"]))
                published_version = int(await conn.fetchval("""UPDATE kb_versions
                  SET version=version+1,updated_at=NOW()
                  WHERE tenant_id=$1 RETURNING version""", tenant_id))
                await conn.execute("""INSERT INTO background_provider_job_publications
                  (job_id,tenant_id,candidate_receipt_hash,base_version,published_version,
                   documents_published,chunks_published)
                  VALUES($1,$2,$3,$4,$5,1,$6)""",
                  job_id, tenant_id, expected_receipt, active_version,
                  published_version, len(rows))
    except KnowledgePublishError:
        raise
    except Exception as exc:
        raise KnowledgePublishUnavailable("PUBLISH_STORE_FAILED") from exc
    return PublishResult(tenant_id=tenant_id, job_id=job_id,
                         base_version=active_version,
                         published_version=published_version,
                         documents=1, chunks=len(rows), receipt=expected_receipt)
