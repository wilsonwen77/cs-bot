"""Tenant-bound durable background jobs with lease/CAS transitions.

Only stable codes belong here. Source text, provider payloads and raw exceptions do not.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
from urllib.parse import parse_qsl, unquote, urlsplit
from uuid import UUID, uuid4


KINDS = frozenset({
    "markdown_import", "wordpress_import", "qa_import", "site60b_import",
    "knowledge_publish",
})
STAGES = frozenset({"queued", "preparing", "embedding", "validating", "indexing", "publishing", "finished"})
ERROR_CODES = frozenset({
    "source_unavailable", "invalid_source", "provider_timeout", "provider_auth",
    "provider_rate_limit", "provider_failure", "invalid_artifact", "lease_lost",
    "publish_conflict", "cancelled",
})
SECRET_KEYS = frozenset({
    "token", "access_token", "refresh_token", "secret", "channel_secret",
    "password", "passwd", "api_key", "apikey", "authorization",
})
STATUS_LABELS = {
    "queued": "等待處理；現行知識庫正常服務",
    "running": "正在建立候選版本；現行知識庫正常服務",
    "retry_wait": "暫時無法完成，將依排程再試；現行版本未變更",
    "succeeded": "候選資料已備妥；等待發布流程確認切換",
    "failed": "本次未完成；現行版本未變更",
    "blocked_manual": "偵測到版本狀態不一致；尚未切換，請管理員確認",
    "cancelled": "已取消；正式內容未變更",
}
STAGE_LABELS = {
    "queued": "等待中", "preparing": "準備資料", "embedding": "建立語意索引",
    "validating": "驗證候選版本", "indexing": "建立候選索引",
    "publishing": "切換版本", "finished": "已結束",
}
ERROR_LABELS = {
    "source_unavailable": "來源目前無法連線",
    "invalid_source": "來源格式不受支援",
    "provider_timeout": "模型服務暫時逾時",
    "provider_auth": "模型服務授權異常",
    "provider_rate_limit": "模型服務目前忙碌",
    "provider_failure": "模型服務暫時無法完成",
    "invalid_artifact": "候選資料驗證未通過",
    "lease_lost": "工作中斷，需管理員確認",
    "publish_conflict": "正式版本已變更，請重新確認",
    "cancelled": "工作已取消",
}
RECONCILE_ACTIONS = frozenset({
    "keep_active_discard_candidate", "revalidate_candidate",
    "rebuild_candidate", "approve_candidate_publish",
})
CHUNK_ACTIONS = frozenset({
    "REUSE_PENDING_EVENT", "USE_READY_ARTIFACT", "BLOCK_AMBIGUOUS",
    "CREATE_REBUILD_EVENT", "CREATE_PROVIDER_EVENT", "NO_PROVIDER",
})
CHUNK_RECONCILE_MODES = frozenset({
    None, "normal", "rebuild_with_new_attempt",
    "revalidate_without_provider", "publish_verified_candidate",
})
CHUNK_EMBEDDING_STATES = frozenset({"pending", "event_reserved", "artifact_ready"})


class JobContractError(ValueError):
    pass


class JobStoreUnavailable(RuntimeError):
    pass


class _ArtifactCompleteDenied(RuntimeError):
    pass


def plan_chunk_action(*, reconcile_mode: str | None, embedding_state: str,
                      event_status: str | None = None,
                      dispatch_status: str | None = None) -> str:
    """Decide whether a worker may create or dispatch a provider event.

    This is intentionally pure: provider cardinality rules stay testable before
    any worker or SDK code exists.
    """
    if reconcile_mode not in CHUNK_RECONCILE_MODES or embedding_state not in CHUNK_EMBEDDING_STATES:
        return "BLOCK_AMBIGUOUS"
    if reconcile_mode == "rebuild_with_new_attempt":
        return "CREATE_REBUILD_EVENT" if embedding_state == "pending" else "BLOCK_AMBIGUOUS"
    if embedding_state == "artifact_ready":
        return "USE_READY_ARTIFACT"
    if reconcile_mode in {"revalidate_without_provider", "publish_verified_candidate"}:
        return "NO_PROVIDER" if embedding_state == "pending" else "BLOCK_AMBIGUOUS"
    if embedding_state == "pending":
        return "CREATE_PROVIDER_EVENT"
    if embedding_state != "event_reserved":
        return "BLOCK_AMBIGUOUS"
    if event_status == "pending" and dispatch_status == "not_dispatched":
        return "REUSE_PENDING_EVENT"
    return "BLOCK_AMBIGUOUS"


def fingerprint(kind: str, source_identity: str, options: dict | None = None) -> str:
    if kind not in KINDS or not source_identity or len(source_identity) > 2048:
        raise JobContractError("JOB_FINGERPRINT_INPUT_INVALID")
    payload = json.dumps([kind, source_identity, options or {}], ensure_ascii=False,
                         sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def chunk_manifest_hash(pairs: list[tuple[int, str]]) -> str:
    if (not pairs or [item_no for item_no, _ in pairs] != list(range(len(pairs)))
            or any(len(content_hash) != 64
                   or any(c not in "0123456789abcdef" for c in content_hash)
                   for _, content_hash in pairs)):
        raise JobContractError("JOB_CHUNK_MANIFEST_INVALID")
    payload = json.dumps(pairs, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ClaimedJob:
    id: UUID
    tenant_id: int
    kind: str
    request_id: UUID
    lease_owner: UUID
    lease_token: UUID
    attempt_count: int


@dataclass(frozen=True)
class AdminJobView:
    id: UUID
    display_serial: str
    job_type: str
    status: str
    status_label: str
    stage: str
    stage_label: str
    completed_units: int
    total_units: int | None
    attempt_count: int
    error_label: str | None
    retry_label: str | None
    created_at: object
    last_progress_at: object | None
    next_retry_at: object | None
    base_version: int | None
    candidate_version: int | None
    candidate_verified: bool
    artifact_count: int
    validation_summary: str
    row_version: int


@dataclass(frozen=True)
class StagedEmbeddingItem:
    item_no: int
    content: str
    content_hash: str
    embedding_state: str
    event_id: UUID | None
    event_status: str | None
    dispatch_status: str | None
    reconcile_mode: str | None


def _row_get(row, key: str, default=None):
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def _admin_view(row) -> AdminJobView:
    status = row["status"] if row["status"] in STATUS_LABELS else "unknown"
    stage = row["stage"] if row["stage"] in STAGE_LABELS else "unknown"
    return AdminJobView(
        id=row["id"], display_serial=f"JOB-{str(row['id'])[:8].upper()}",
        job_type=row["kind"], status=status,
        status_label=STATUS_LABELS.get(status, "狀態異常，請聯絡系統管理員"),
        stage=stage, stage_label=STAGE_LABELS.get(stage, "狀態異常"),
        completed_units=row["completed_units"], total_units=row["total_units"],
        attempt_count=row["attempt_count"],
        error_label=ERROR_LABELS.get(row["error_code"], "系統暫時無法完成") if row["error_code"] else None,
        retry_label=ERROR_LABELS.get(_row_get(row, "retry_reason_code"), "系統稍後會再試")
        if _row_get(row, "retry_reason_code") else None,
        created_at=row["created_at"], last_progress_at=row["last_progress_at"],
        next_retry_at=row["next_retry_at"], base_version=row["base_version"],
        candidate_version=row["candidate_version"],
        candidate_verified=bool(_row_get(row, "candidate_verified", False)),
        artifact_count=int(_row_get(row, "artifact_count", 0) or 0),
        validation_summary=(
            "候選資料已驗證" if _row_get(row, "candidate_verified", False)
            else "尚未完成候選驗證"
        ),
        row_version=row["row_version"],
    )


async def list_for_admin(pool, actor, tenant_id: int, limit: int = 50) -> list[AdminJobView]:
    if actor.role != "admin" and tenant_id not in actor.tenant_ids:
        return []
    limit = max(1, min(limit, 100))
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch("""SELECT id,kind,status,stage,completed_units,total_units,
              attempt_count,error_code,retry_reason_code,created_at,last_progress_at,next_retry_at,base_version,
              candidate_version,candidate_verified,row_version,
              (SELECT COUNT(*) FROM background_provider_job_staging s
               WHERE s.job_id=background_provider_jobs.id
                 AND s.tenant_id=background_provider_jobs.tenant_id
                 AND s.embedding_state='artifact_ready') AS artifact_count
              FROM background_provider_jobs
              WHERE tenant_id=$1 ORDER BY created_at DESC LIMIT $2""", tenant_id, limit)
    except Exception as exc:
        raise JobStoreUnavailable("JOB_LIST_FAILED") from exc
    return [_admin_view(row) for row in rows]


async def reconcile(pool, actor, *, tenant_id: int, job_id: UUID, action: str,
                    reason: str, expected_row_version: int) -> str:
    """Record one explicit blocked-job decision; never performs provider/network work."""
    reason = reason.strip()
    if (action not in RECONCILE_ACTIONS or not 1 <= len(reason) <= 500
            or expected_row_version < 1):
        raise JobContractError("JOB_RECONCILE_INPUT_INVALID")
    if actor.role not in {"admin", "supervisor"}:
        raise JobContractError("JOB_RECONCILE_ROLE_REQUIRED")
    if actor.role != "admin" and tenant_id not in actor.tenant_ids:
        raise JobContractError("JOB_RECONCILE_NOT_FOUND")
    if action == "approve_candidate_publish" and actor.role != "admin":
        raise JobContractError("JOB_PUBLISH_ROLE_REQUIRED")
    modes = {
        "keep_active_discard_candidate": None,
        "revalidate_candidate": "revalidate_without_provider",
        "rebuild_candidate": "rebuild_with_new_attempt",
        "approve_candidate_publish": "publish_verified_candidate",
    }
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                result = await conn.execute("""UPDATE background_provider_jobs SET
                  status=CASE WHEN $4='keep_active_discard_candidate' THEN 'cancelled' ELSE 'queued' END,
                  stage=CASE WHEN $4='keep_active_discard_candidate' THEN 'finished' ELSE 'queued' END,
                  reconcile_mode=$5,error_code=NULL,
                  finished_at=CASE WHEN $4='keep_active_discard_candidate' THEN NOW() ELSE NULL END,
                  row_version=row_version+1,updated_at=NOW()
                  WHERE id=$1 AND tenant_id=$2 AND status='blocked_manual' AND row_version=$3
                    AND ($4<>'approve_candidate_publish' OR
                         (candidate_verified=TRUE AND base_version IS NOT NULL
                          AND candidate_version IS NOT NULL
                          AND candidate_receipt_hash IS NOT NULL))""",
                  job_id, tenant_id, expected_row_version, action, modes[action])
                if result != "UPDATE 1":
                    return "VERSION_CONFLICT"
                await conn.execute("""INSERT INTO background_provider_job_reconciliations
                  (job_id,tenant_id,actor_admin_id,action,reason,expected_row_version)
                  VALUES($1,$2,$3,$4,$5,$6)""", job_id, tenant_id, actor.user_id,
                  action, reason, expected_row_version)
    except JobContractError:
        raise
    except Exception as exc:
        raise JobStoreUnavailable("JOB_RECONCILE_FAILED") from exc
    return "ACCEPTED"


def _payload_has_secret(value) -> bool:
    if isinstance(value, dict):
        for key, nested in value.items():
            lowered = str(key).lower()
            if lowered in SECRET_KEYS or any(part in lowered for part in ("token", "secret", "password")):
                return True
            if _payload_has_secret(nested):
                return True
    elif isinstance(value, list):
        return any(_payload_has_secret(item) for item in value)
    elif isinstance(value, str):
        lowered = value.lower()
        if "authorization:" in lowered or "bearer " in lowered or "access_token=" in lowered:
            return True
        try:
            parsed = urlsplit(value)
        except ValueError:
            return False
        if parsed.username or parsed.password:
            return True
        for key, _ in parse_qsl(parsed.query, keep_blank_values=True):
            decoded = unquote(key).lower()
            if decoded in SECRET_KEYS or any(part in decoded for part in ("token", "secret", "password")):
                return True
    return False


async def submit(pool, *, tenant_id: int, kind: str, idempotency_key: str,
                 request_id: UUID, created_by_admin_id: int | None = None,
                 source_payload: dict | None = None, source_revision: str | None = None,
                 chunker_version: str = "v1") -> UUID:
    if pool is None or tenant_id < 1 or kind not in KINDS or not isinstance(request_id, UUID):
        raise JobContractError("JOB_SUBMIT_CONTEXT_INVALID")
    if len(idempotency_key) != 64 or any(c not in "0123456789abcdef" for c in idempotency_key):
        raise JobContractError("JOB_IDEMPOTENCY_KEY_INVALID")
    job_id = uuid4()
    source_payload = source_payload or {}
    if not isinstance(source_payload, dict) or _payload_has_secret(source_payload):
        raise JobContractError("JOB_SOURCE_PAYLOAD_INVALID")
    encoded_payload = json.dumps(source_payload, ensure_ascii=False,
                                 sort_keys=True, separators=(",", ":"))
    revision = source_revision or hashlib.sha256(encoded_payload.encode("utf-8")).hexdigest()
    if (len(encoded_payload.encode("utf-8")) > 2097152 or len(revision) != 64
            or any(c not in "0123456789abcdef" for c in revision)):
        raise JobContractError("JOB_SOURCE_PAYLOAD_INVALID")
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow("""INSERT INTO background_provider_jobs
                  (id,tenant_id,kind,idempotency_key,request_id,created_by_admin_id)
                  VALUES($1,$2,$3,$4,$5,$6)
                  ON CONFLICT (tenant_id,kind,idempotency_key)
                  DO UPDATE SET updated_at=background_provider_jobs.updated_at
                  RETURNING id""", job_id, tenant_id, kind, idempotency_key, request_id,
                  created_by_admin_id)
                await conn.execute("""INSERT INTO background_provider_job_inputs
                  (job_id,tenant_id,source_revision,chunker_version,source_payload)
                  VALUES($1,$2,$3,$4,$5::jsonb) ON CONFLICT(job_id,tenant_id) DO NOTHING""",
                  row["id"], tenant_id, revision, chunker_version, encoded_payload)
    except Exception as exc:
        raise JobStoreUnavailable("JOB_SUBMIT_FAILED") from exc
    return row["id"]


@dataclass(frozen=True)
class QueuedEmbeddingJob:
    id: UUID
    tenant_id: int


async def next_embedding_job(pool) -> QueuedEmbeddingJob | None:
    """挑出下一個「現在就做得動」的排隊工作；挑不到回 None。

    三個條件缺一不可，而且每一個都是為了不去碰別人的東西：

      * `manifest_sealed_at IS NOT NULL`：清單還沒封存的工作，代表**還有另一個
        呼叫端正在分段、待會要自己 claim**（見 background_import 的送件流程）。
        搶在它前面 claim 會讓它的 claim 落空、整批匯入失敗。
      * 有任何一段還不是 `artifact_ready`：全部做完的工作留給後面的驗證／發布階段，
        撿回來只會 claim→重跑→再放掉，白白把 attempt_count 灌大。
      * `status='queued'`：running 的有人拿著租約，過期回收是 recover_expired 的事。

    先到先做（created_at, id）：批次匯入之間沒有優先權差別，穩定排序至少讓
    「哪一個會被先做」是可預測的。一次只回一筆——一個行程同時只跑一個工作，
    才不會讓幾百段的匯入把 embedding 服務塞滿、拖慢正在等回覆的顧客。
    """
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow("""SELECT j.id,j.tenant_id
              FROM background_provider_jobs j
              JOIN background_provider_job_inputs i
                ON i.job_id=j.id AND i.tenant_id=j.tenant_id
              WHERE j.status='queued' AND i.manifest_sealed_at IS NOT NULL
                AND EXISTS (SELECT 1 FROM background_provider_job_staging s
                  WHERE s.job_id=j.id AND s.tenant_id=j.tenant_id
                    AND s.embedding_state<>'artifact_ready')
              ORDER BY j.created_at,j.id
              LIMIT 1""")
    except Exception as exc:
        raise JobStoreUnavailable("JOB_NEXT_QUEUED_FAILED") from exc
    return QueuedEmbeddingJob(id=row["id"], tenant_id=row["tenant_id"]) if row else None


async def claim(pool, *, job_id: UUID, tenant_id: int, worker_id: UUID,
                lease_seconds: int = 60) -> ClaimedJob | None:
    if not all((isinstance(job_id, UUID), isinstance(worker_id, UUID), tenant_id > 0)):
        raise JobContractError("JOB_CLAIM_CONTEXT_INVALID")
    if not 5 <= lease_seconds <= 900:
        raise JobContractError("JOB_LEASE_INVALID")
    try:
        lease_token = uuid4()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("""UPDATE background_provider_jobs SET
              status='running',stage='preparing',lease_owner=$3,lease_token=$5,
              lease_expires_at=NOW()+($4::int * INTERVAL '1 second'),
              attempt_count=attempt_count+1,started_at=COALESCE(started_at,NOW()),
              last_progress_at=NOW(),updated_at=NOW()
              WHERE id=$1 AND tenant_id=$2 AND status='queued'
              RETURNING id,tenant_id,kind,request_id,lease_owner,lease_token,attempt_count""",
              job_id, tenant_id, worker_id, lease_seconds, lease_token)
    except Exception as exc:
        raise JobStoreUnavailable("JOB_CLAIM_FAILED") from exc
    return ClaimedJob(**dict(row)) if row else None


async def heartbeat(pool, *, job_id: UUID, tenant_id: int, worker_id: UUID,
                    lease_token: UUID, lease_seconds: int = 60) -> bool:
    if not 5 <= lease_seconds <= 900:
        raise JobContractError("JOB_LEASE_INVALID")
    try:
        async with pool.acquire() as conn:
            result = await conn.execute("""UPDATE background_provider_jobs SET
              lease_expires_at=NOW()+($4::int * INTERVAL '1 second'),updated_at=NOW()
              WHERE id=$1 AND tenant_id=$2 AND status='running' AND lease_owner=$3 AND lease_token=$5
                AND lease_expires_at>NOW()""", job_id, tenant_id, worker_id, lease_seconds,
              lease_token)
    except Exception as exc:
        raise JobStoreUnavailable("JOB_HEARTBEAT_FAILED") from exc
    return result == "UPDATE 1"


async def advance(pool, *, job_id: UUID, tenant_id: int, worker_id: UUID, stage: str,
                  lease_token: UUID, completed_units: int, total_units: int | None = None) -> bool:
    if stage not in STAGES - {"queued", "finished"} or completed_units < 0:
        raise JobContractError("JOB_PROGRESS_INVALID")
    if total_units is not None and (total_units < 0 or completed_units > total_units):
        raise JobContractError("JOB_PROGRESS_INVALID")
    try:
        async with pool.acquire() as conn:
            result = await conn.execute("""UPDATE background_provider_jobs SET stage=$4,
              completed_units=$5,
              total_units=CASE WHEN total_units IS NULL THEN $6::int ELSE total_units END,
              last_progress_at=NOW(),updated_at=NOW(),row_version=row_version+1
              WHERE id=$1 AND tenant_id=$2 AND status='running' AND lease_owner=$3
                AND lease_token=$7 AND lease_expires_at>NOW()
                AND completed_units <= $5
                AND (total_units IS NULL OR $6::int IS NULL OR total_units=$6::int)
                AND CASE stage
                  WHEN 'preparing' THEN $4 IN ('embedding')
                  WHEN 'embedding' THEN $4 IN ('validating')
                  WHEN 'validating' THEN $4 IN ('indexing')
                  WHEN 'indexing' THEN $4 IN ('publishing')
                  ELSE FALSE END""", job_id, tenant_id, worker_id, stage,
              completed_units, total_units, lease_token)
    except Exception as exc:
        raise JobStoreUnavailable("JOB_ADVANCE_FAILED") from exc
    return result == "UPDATE 1"


async def stage_item(pool, *, job_id: UUID, tenant_id: int, worker_id: UUID,
                     lease_token: UUID, item_no: int, content: str) -> bool:
    if item_no < 0 or not content or len(content.encode("utf-8")) > 262144:
        raise JobContractError("JOB_STAGE_ITEM_INVALID")
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    try:
        async with pool.acquire() as conn:
            result = await conn.execute("""INSERT INTO background_provider_job_staging
              (job_id,tenant_id,item_no,content_text,content_hash)
              SELECT j.id,j.tenant_id,$4,$5,$6
              FROM background_provider_jobs j
              JOIN background_provider_job_inputs i
                ON i.job_id=j.id AND i.tenant_id=j.tenant_id
              WHERE j.id=$1 AND j.tenant_id=$2 AND j.status='running'
                AND j.lease_owner=$3 AND j.lease_token=$7
                AND j.lease_expires_at>NOW() AND j.stage='preparing'
                AND i.manifest_sealed_at IS NULL
                AND i.expected_total IS NOT NULL AND $4 < i.expected_total
              FOR UPDATE OF j,i
              ON CONFLICT(job_id,item_no) DO NOTHING""",
              job_id, tenant_id, worker_id, item_no, content, digest, lease_token)
    except Exception as exc:
        raise JobStoreUnavailable("JOB_STAGE_ITEM_FAILED") from exc
    return result == "INSERT 0 1"


def _parse_expected_total(value) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if 1 <= parsed <= 100000 else None


def _staging_row_valid(row) -> bool:
    content = row["content_text"]
    content_hash = row["content_hash"]
    return (bool(content)
            and len(content_hash) == 64
            and all(c in "0123456789abcdef" for c in content_hash)
            and hashlib.sha256(content.encode("utf-8")).hexdigest() == content_hash)


async def plan_staging_total(pool, *, job_id: UUID, tenant_id: int,
                             worker_id: UUID, lease_token: UUID,
                             expected_total: int) -> bool:
    """Freeze the split plan's expected chunk count before staging is sealed."""
    parsed_expected_total = _parse_expected_total(expected_total)
    if parsed_expected_total is None:
        raise JobContractError("JOB_EXPECTED_TOTAL_INVALID")
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow("""SELECT i.expected_total,i.manifest_sealed_at
                  FROM background_provider_jobs j
                  JOIN background_provider_job_inputs i
                    ON i.job_id=j.id AND i.tenant_id=j.tenant_id
                  WHERE j.id=$1 AND j.tenant_id=$2 AND j.status='running'
                    AND j.stage='preparing' AND j.lease_owner=$3
                    AND j.lease_token=$4 AND j.lease_expires_at>NOW()
                    AND NOT EXISTS (
                      SELECT 1 FROM background_provider_job_staging s
                      WHERE s.job_id=j.id AND s.tenant_id=j.tenant_id
                    )
                  FOR UPDATE OF j,i""", job_id, tenant_id, worker_id, lease_token)
                if not row or row["manifest_sealed_at"] is not None:
                    return False
                if row["expected_total"] is not None:
                    return row["expected_total"] == parsed_expected_total
                result = await conn.execute("""UPDATE background_provider_job_inputs SET
                  expected_total=$3
                  WHERE job_id=$1 AND tenant_id=$2 AND expected_total IS NULL
                    AND manifest_sealed_at IS NULL""",
                  job_id, tenant_id, parsed_expected_total)
                return result == "UPDATE 1"
    except Exception as exc:
        raise JobStoreUnavailable("JOB_PLAN_STAGING_TOTAL_FAILED") from exc


async def seal_staging_manifest(pool, *, job_id: UUID, tenant_id: int,
                                worker_id: UUID, lease_token: UUID) -> str | None:
    """Seal the ordered staged chunk inventory before embedding begins."""
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                job = await conn.fetchrow("""SELECT j.id,i.expected_total,i.chunk_manifest_hash,
                  i.manifest_sealed_at
                  FROM background_provider_jobs j
                  JOIN background_provider_job_inputs i
                    ON i.job_id=j.id AND i.tenant_id=j.tenant_id
                  WHERE j.id=$1 AND j.tenant_id=$2 AND j.status='running'
                    AND j.stage='preparing' AND j.lease_owner=$3
                    AND j.lease_token=$4 AND j.lease_expires_at>NOW()
                  FOR UPDATE OF j,i""", job_id, tenant_id, worker_id, lease_token)
                if not job:
                    return None
                parsed_expected_total = _parse_expected_total(job["expected_total"])
                if parsed_expected_total is None:
                    return None
                rows = await conn.fetch("""SELECT s.item_no,s.content_text,s.content_hash
                  FROM background_provider_job_staging s
                  WHERE s.job_id=$1 AND s.tenant_id=$2
                  ORDER BY s.item_no
                  FOR UPDATE OF s""", job_id, tenant_id)
                if not rows:
                    return None
                if len(rows) != parsed_expected_total:
                    return None
                if [row["item_no"] for row in rows] != list(range(len(rows))):
                    return None
                if any(not _staging_row_valid(row) for row in rows):
                    return None
                manifest = chunk_manifest_hash([
                    (row["item_no"], row["content_hash"]) for row in rows
                ])
                if job["manifest_sealed_at"] is not None:
                    return manifest if job["chunk_manifest_hash"] == manifest else None
                await conn.execute(
                    "SELECT background_provider_authorize_manifest_seal($1,$2)",
                    job_id, tenant_id)
                result = await conn.execute("""UPDATE background_provider_job_inputs SET
                  chunk_manifest_hash=$3,manifest_sealed_at=NOW()
                  WHERE job_id=$1 AND tenant_id=$2 AND manifest_sealed_at IS NULL""",
                  job_id, tenant_id, manifest)
                return manifest if result == "UPDATE 1" else None
    except Exception as exc:
        raise JobStoreUnavailable("JOB_SEAL_STAGING_MANIFEST_FAILED") from exc


async def begin_embedding_stage(pool, *, job_id: UUID, tenant_id: int,
                                worker_id: UUID, lease_token: UUID) -> list[StagedEmbeddingItem]:
    """Atomically freeze staged chunks and move a claimed job to embedding."""
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                job = await conn.fetchrow("""SELECT j.id,j.reconcile_mode,
                  i.expected_total,i.chunk_manifest_hash,i.manifest_sealed_at
                  FROM background_provider_jobs j
                  JOIN background_provider_job_inputs i
                    ON i.job_id=j.id AND i.tenant_id=j.tenant_id
                  WHERE j.id=$1 AND j.tenant_id=$2 AND j.status='running'
                    AND j.stage='preparing' AND j.lease_owner=$3
                    AND j.lease_token=$4 AND j.lease_expires_at>NOW()
                  FOR UPDATE OF j,i""", job_id, tenant_id, worker_id, lease_token)
                expected_total = _parse_expected_total(job["expected_total"]) if job else None
                expected_manifest = job["chunk_manifest_hash"] if job else None
                if (not job or job["manifest_sealed_at"] is None
                        or expected_total is None or expected_manifest is None
                        or len(expected_manifest) != 64
                        or any(c not in "0123456789abcdef" for c in expected_manifest)):
                    return []
                rows = await conn.fetch("""SELECT s.item_no,s.content_text,s.content_hash,
                  s.embedding_state,s.embedding_event_id,e.status AS event_status,
                  e.dispatch_status,$3::text AS reconcile_mode
                  FROM background_provider_job_staging s
                  LEFT JOIN provider_usage_events e
                    ON e.id=s.embedding_event_id AND e.tenant_id=s.tenant_id
                  WHERE s.job_id=$1 AND s.tenant_id=$2
                  ORDER BY s.item_no
                  FOR UPDATE OF s""", job_id, tenant_id, job["reconcile_mode"])
                if len(rows) != expected_total or [row["item_no"] for row in rows] != list(range(expected_total)):
                    return []
                if any(not _staging_row_valid(row) for row in rows):
                    return []
                actual_manifest = chunk_manifest_hash([
                    (row["item_no"], row["content_hash"]) for row in rows
                ])
                if actual_manifest != expected_manifest:
                    return []
                actions = [
                    plan_chunk_action(
                        reconcile_mode=row["reconcile_mode"],
                        embedding_state=row["embedding_state"],
                        event_status=row["event_status"],
                        dispatch_status=row["dispatch_status"],
                    )
                    for row in rows
                ]
                if any(action in {"BLOCK_AMBIGUOUS", "CREATE_REBUILD_EVENT", "NO_PROVIDER"}
                       for action in actions):
                    return []
                result = await conn.execute("""UPDATE background_provider_jobs SET
                  stage='embedding',completed_units=0,total_units=$5,
                  last_progress_at=NOW(),updated_at=NOW(),row_version=row_version+1
                  WHERE id=$1 AND tenant_id=$2 AND status='running'
                    AND stage='preparing' AND lease_owner=$3 AND lease_token=$4
                    AND lease_expires_at>NOW()""",
                  job_id, tenant_id, worker_id, lease_token, expected_total)
                if result != "UPDATE 1":
                    return []
    except Exception as exc:
        raise JobStoreUnavailable("JOB_BEGIN_EMBEDDING_FAILED") from exc
    return [StagedEmbeddingItem(
        item_no=row["item_no"],
        content=row["content_text"],
        content_hash=row["content_hash"],
        embedding_state=row["embedding_state"],
        event_id=row["embedding_event_id"],
        event_status=row["event_status"],
        dispatch_status=row["dispatch_status"],
        reconcile_mode=row["reconcile_mode"],
    ) for row in rows]


async def list_staged_embedding_items(pool, *, job_id: UUID, tenant_id: int,
                                      worker_id: UUID, lease_token: UUID) -> list[StagedEmbeddingItem]:
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch("""SELECT s.item_no,s.content_text,s.content_hash,
              s.embedding_state,s.embedding_event_id,e.status AS event_status,
              e.dispatch_status,j.reconcile_mode
              FROM background_provider_job_staging s
              JOIN background_provider_jobs j ON j.id=s.job_id AND j.tenant_id=s.tenant_id
              LEFT JOIN provider_usage_events e
                ON e.id=s.embedding_event_id AND e.tenant_id=s.tenant_id
              WHERE s.job_id=$1 AND s.tenant_id=$2 AND j.status='running'
                AND j.lease_owner=$3 AND j.lease_token=$4 AND j.lease_expires_at>NOW()
              ORDER BY s.item_no""", job_id, tenant_id, worker_id, lease_token)
    except Exception as exc:
        raise JobStoreUnavailable("JOB_LIST_STAGED_ITEMS_FAILED") from exc
    return [StagedEmbeddingItem(
        item_no=row["item_no"],
        content=row["content_text"],
        content_hash=row["content_hash"],
        embedding_state=row["embedding_state"],
        event_id=row["embedding_event_id"],
        event_status=row["event_status"],
        dispatch_status=row["dispatch_status"],
        reconcile_mode=row["reconcile_mode"],
    ) for row in rows]


async def expected_staged_total(pool, *, job_id: UUID, tenant_id: int,
                                worker_id: UUID, lease_token: UUID) -> int | None:
    try:
        async with pool.acquire() as conn:
            value = await conn.fetchval("""SELECT i.expected_total
              FROM background_provider_job_inputs i
              JOIN background_provider_jobs j ON j.id=i.job_id AND j.tenant_id=i.tenant_id
              WHERE i.job_id=$1 AND i.tenant_id=$2 AND j.status='running'
                AND j.lease_owner=$3 AND j.lease_token=$4 AND j.lease_expires_at>NOW()""",
              job_id, tenant_id, worker_id, lease_token)
    except Exception as exc:
        raise JobStoreUnavailable("JOB_EXPECTED_TOTAL_FAILED") from exc
    if value is None:
        return None
    return _parse_expected_total(value)


async def attach_event(pool, *, job_id: UUID, tenant_id: int, worker_id: UUID,
                       lease_token: UUID, item_no: int, event_id: UUID, content_hash: str) -> bool:
    """Bind a committed, not-yet-dispatched ledger event before any provider call."""
    try:
        async with pool.acquire() as conn:
            result = await conn.execute("""UPDATE background_provider_job_staging s SET
              embedding_state='event_reserved',embedding_event_id=$5
              FROM background_provider_jobs j,provider_usage_events e
              WHERE s.job_id=$1 AND s.tenant_id=$2 AND s.item_no=$4
                AND s.content_hash=$6 AND s.embedding_state='pending'
                AND j.id=s.job_id AND j.tenant_id=s.tenant_id AND j.status='running'
                AND j.lease_owner=$3 AND j.lease_token=$7 AND j.lease_expires_at>NOW()
                AND COALESCE(j.reconcile_mode,'') NOT IN
                  ('revalidate_without_provider','publish_verified_candidate')
                AND e.id=$5 AND e.tenant_id=s.tenant_id AND e.status='pending'
                AND e.dispatch_status='not_dispatched' AND e.subject_kind IN ('import','knowledge_publish')
                AND ((j.kind='knowledge_publish' AND e.subject_kind='knowledge_publish'
                      AND e.operation='embedding_publish') OR
                     (j.kind<>'knowledge_publish' AND e.subject_kind='import'
                      AND e.operation='embedding_import'))
                AND e.subject_id=$1::text""", job_id, tenant_id, worker_id, item_no,
              event_id, content_hash, lease_token)
    except Exception as exc:
        raise JobStoreUnavailable("JOB_ATTACH_EVENT_FAILED") from exc
    return result == "UPDATE 1"


async def mark_dispatched_for_job(pool, *, job_id: UUID, tenant_id: int, worker_id: UUID,
                                  lease_token: UUID, item_no: int, event_id: UUID) -> bool:
    """Move a reserved event to dispatched only while the exact job lease is valid."""
    try:
        async with pool.acquire() as conn:
            result = await conn.execute("""UPDATE provider_usage_events e SET
              dispatch_status='dispatched'
              FROM background_provider_job_staging s, background_provider_jobs j
              WHERE e.id=$5 AND e.tenant_id=$2 AND e.status='pending'
                AND e.dispatch_status='not_dispatched' AND e.cache_hit=FALSE
                AND s.job_id=$1 AND s.tenant_id=$2 AND s.item_no=$4
                AND s.embedding_event_id=e.id AND s.embedding_state='event_reserved'
                AND j.id=s.job_id AND j.tenant_id=s.tenant_id
                AND j.status='running' AND j.lease_owner=$3 AND j.lease_token=$6
                AND j.lease_expires_at>NOW()
                AND COALESCE(j.reconcile_mode,'') NOT IN
                  ('revalidate_without_provider','publish_verified_candidate')""",
              job_id, tenant_id, worker_id, item_no, event_id, lease_token)
    except Exception as exc:
        raise JobStoreUnavailable("JOB_DISPATCH_FAILED") from exc
    return result == "UPDATE 1"


async def save_artifact(pool, *, job_id: UUID, tenant_id: int, worker_id: UUID,
                        lease_token: UUID, item_no: int, event_id: UUID, content_hash: str,
                        embedding: list[float], expected_dimension: int = 1024) -> bool:
    if (len(embedding) != expected_dimension
            or any(not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v)
                   for v in embedding)):
        raise JobContractError("JOB_ARTIFACT_INVALID")
    try:
        async with pool.acquire() as conn:
            result = await conn.execute("""UPDATE background_provider_job_staging s SET
              embedding_state='artifact_ready',embedding=$7::jsonb
              FROM background_provider_jobs j,provider_usage_events e
              WHERE s.job_id=$1 AND s.tenant_id=$2 AND s.item_no=$4
                AND s.content_hash=$6 AND s.embedding_state='event_reserved'
                AND s.embedding_event_id=$5
                AND j.id=s.job_id AND j.tenant_id=s.tenant_id AND j.status='running'
                AND j.lease_owner=$3 AND j.lease_token=$8 AND j.lease_expires_at>NOW()
                AND e.id=$5 AND e.tenant_id=s.tenant_id AND e.status='succeeded'
                AND e.dispatch_status='dispatched'""", job_id, tenant_id, worker_id,
              item_no, event_id, content_hash, json.dumps(embedding), lease_token)
    except Exception as exc:
        raise JobStoreUnavailable("JOB_SAVE_ARTIFACT_FAILED") from exc
    return result == "UPDATE 1"


async def complete_artifact_for_job(pool, *, job_id: UUID, tenant_id: int, worker_id: UUID,
                                    lease_token: UUID, item_no: int, event_id: UUID,
                                    content_hash: str, embedding: list[float],
                                    latency_ms: int | None = None,
                                    expected_dimension: int = 1024) -> bool:
    """Atomically finalize provider usage and durably store the embedding artifact."""
    if (len(embedding) != expected_dimension
            or any(not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v)
                   for v in embedding)):
        raise JobContractError("JOB_ARTIFACT_INVALID")
    if latency_ms is not None and latency_ms < 0:
        raise JobContractError("JOB_LATENCY_INVALID")
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                result = await conn.execute("""WITH finalized_event AS (
                  UPDATE provider_usage_events e SET
                    status='succeeded',usage_state='not_reported',latency_ms=$8,
                    finished_at=NOW()
                  FROM background_provider_job_staging s, background_provider_jobs j
                  WHERE e.id=$5 AND e.tenant_id=$2 AND e.status='pending'
                    AND e.dispatch_status='dispatched' AND e.cache_hit=FALSE
                    AND s.job_id=$1 AND s.tenant_id=$2 AND s.item_no=$4
                    AND s.content_hash=$6 AND s.embedding_event_id=e.id
                    AND s.embedding_state='event_reserved'
                    AND j.id=s.job_id AND j.tenant_id=s.tenant_id
                    AND j.status='running' AND j.lease_owner=$3
                    AND j.lease_token=$9 AND j.lease_expires_at>NOW()
                  RETURNING e.id
                )
                UPDATE background_provider_job_staging s SET
                  embedding_state='artifact_ready',embedding=$7::jsonb
                WHERE s.job_id=$1 AND s.tenant_id=$2 AND s.item_no=$4
                  AND s.content_hash=$6 AND s.embedding_event_id=$5
                  AND s.embedding_state='event_reserved'
                  AND EXISTS (SELECT 1 FROM finalized_event)""",
                  job_id, tenant_id, worker_id, item_no, event_id, content_hash,
                  json.dumps(embedding), latency_ms, lease_token)
                if result != "UPDATE 1":
                    raise _ArtifactCompleteDenied()
    except _ArtifactCompleteDenied:
        return False
    except Exception as exc:
        raise JobStoreUnavailable("JOB_COMPLETE_ARTIFACT_FAILED") from exc
    return result == "UPDATE 1"


async def finish(pool, *, job_id: UUID, tenant_id: int, worker_id: UUID,
                 lease_token: UUID, candidate_receipt_hash: str,
                 base_version: int) -> bool:
    if (len(candidate_receipt_hash) != 64
            or any(c not in "0123456789abcdef" for c in candidate_receipt_hash)):
        raise JobContractError("JOB_RECEIPT_INVALID")
    if base_version < 0:
        raise JobContractError("JOB_BASE_VERSION_INVALID")
    try:
        async with pool.acquire() as conn:
            result = await conn.execute("""UPDATE background_provider_jobs SET
              status='succeeded',stage='finished',lease_owner=NULL,lease_token=NULL,lease_expires_at=NULL,
              candidate_verified=TRUE,candidate_receipt_hash=$5,base_version=$6,
              last_progress_at=NOW(),finished_at=NOW(),updated_at=NOW()
              WHERE id=$1 AND tenant_id=$2 AND status='running' AND lease_owner=$3
                AND lease_token=$4 AND lease_expires_at>NOW() AND stage='publishing'
                AND reconcile_mode IS NULL
                AND total_units IS NOT NULL AND completed_units=total_units
                AND (SELECT COUNT(*) FROM background_provider_job_staging s
                     WHERE s.job_id=$1 AND s.tenant_id=$2)=total_units
                AND NOT EXISTS (SELECT 1 FROM generate_series(0,total_units-1) n
                  WHERE NOT EXISTS (SELECT 1 FROM background_provider_job_staging s
                    WHERE s.job_id=$1 AND s.tenant_id=$2 AND s.item_no=n)) AND EXISTS (
                  SELECT 1 FROM background_provider_job_staging s
                  WHERE s.job_id=$1 AND s.tenant_id=$2)
                AND NOT EXISTS (
                  SELECT 1 FROM background_provider_job_staging s
                  WHERE s.job_id=$1 AND s.tenant_id=$2 AND s.embedding_state<>'artifact_ready')""",
              job_id, tenant_id, worker_id, lease_token,
              candidate_receipt_hash, base_version)
    except Exception as exc:
        raise JobStoreUnavailable("JOB_FINISH_FAILED") from exc
    return result == "UPDATE 1"


async def schedule_retry(pool, *, job_id: UUID, tenant_id: int, worker_id: UUID,
                         lease_token: UUID, next_retry_at, error_code: str) -> bool:
    if error_code not in ERROR_CODES:
        raise JobContractError("JOB_ERROR_CODE_INVALID")
    try:
        async with pool.acquire() as conn:
            result = await conn.execute("""UPDATE background_provider_jobs SET
              status='retry_wait',stage='queued',next_retry_at=$5,error_code=NULL,
              retry_reason_code=$6,
              lease_owner=NULL,lease_token=NULL,lease_expires_at=NULL,updated_at=NOW()
              WHERE id=$1 AND tenant_id=$2 AND status='running' AND lease_owner=$3
                AND lease_token=$4 AND lease_expires_at>NOW()
                AND NOT EXISTS (
                  SELECT 1 FROM background_provider_job_staging s
                  JOIN provider_usage_events e ON e.id=s.embedding_event_id AND e.tenant_id=s.tenant_id
                  WHERE s.job_id=$1 AND s.tenant_id=$2
                    AND s.embedding_state='event_reserved'
                    AND (e.dispatch_status<>'not_dispatched' OR e.status<>'pending'))""",
              job_id, tenant_id, worker_id, lease_token, next_retry_at, error_code)
    except Exception as exc:
        raise JobStoreUnavailable("JOB_RETRY_FAILED") from exc
    return result == "UPDATE 1"


async def release_due_retries(pool) -> int:
    try:
        async with pool.acquire() as conn:
            result = await conn.execute("""UPDATE background_provider_jobs SET
              status='queued',next_retry_at=NULL,retry_reason_code=NULL,updated_at=NOW()
              WHERE status='retry_wait' AND next_retry_at<=NOW()""")
    except Exception as exc:
        raise JobStoreUnavailable("JOB_RETRY_RELEASE_FAILED") from exc
    return int(result.rsplit(" ", 1)[-1])


async def fail_safe(pool, *, job_id: UUID, tenant_id: int, worker_id: UUID,
                    lease_token: UUID, error_code: str) -> bool:
    if error_code not in ERROR_CODES:
        raise JobContractError("JOB_ERROR_CODE_INVALID")
    try:
        async with pool.acquire() as conn:
            result = await conn.execute("""UPDATE background_provider_jobs SET
              status=CASE WHEN EXISTS (
                SELECT 1 FROM background_provider_job_staging s
                JOIN provider_usage_events e ON e.id=s.embedding_event_id AND e.tenant_id=s.tenant_id
                WHERE s.job_id=$1 AND s.tenant_id=$2 AND s.embedding_state='event_reserved'
                  AND e.dispatch_status='dispatched') THEN 'blocked_manual' ELSE 'failed' END,
              error_code=$5,lease_owner=NULL,lease_token=NULL,lease_expires_at=NULL,
              finished_at=CASE WHEN EXISTS (
                SELECT 1 FROM background_provider_job_staging s
                JOIN provider_usage_events e ON e.id=s.embedding_event_id AND e.tenant_id=s.tenant_id
                WHERE s.job_id=$1 AND s.tenant_id=$2 AND s.embedding_state='event_reserved'
                  AND e.dispatch_status='dispatched') THEN NULL ELSE NOW() END,
              updated_at=NOW()
              WHERE id=$1 AND tenant_id=$2 AND status='running' AND lease_owner=$3
                AND lease_token=$4 AND lease_expires_at>NOW()""",
              job_id, tenant_id, worker_id, lease_token, error_code)
    except Exception as exc:
        raise JobStoreUnavailable("JOB_FAIL_FAILED") from exc
    return result == "UPDATE 1"


async def recover_expired(pool) -> tuple[int, int]:
    """Recover pre-dispatch work; quarantine ambiguous provider dispatches."""
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                blocked = await conn.execute("""UPDATE background_provider_jobs j SET
                  status='blocked_manual',error_code='lease_lost',lease_owner=NULL,lease_token=NULL,
                  lease_expires_at=NULL,updated_at=NOW()
                  WHERE j.status='running' AND j.lease_expires_at<=NOW() AND EXISTS (
                    SELECT 1 FROM background_provider_job_staging s
                    JOIN provider_usage_events e ON e.id=s.embedding_event_id AND e.tenant_id=s.tenant_id
                    WHERE s.job_id=j.id AND s.tenant_id=j.tenant_id
                      AND s.embedding_state='event_reserved'
                      AND (e.dispatch_status<>'not_dispatched' OR e.status<>'pending'))""")
                queued = await conn.execute("""UPDATE background_provider_jobs j SET
                  status='queued',stage='queued',error_code=NULL,lease_owner=NULL,
                  lease_token=NULL,lease_expires_at=NULL,updated_at=NOW()
                  WHERE j.status='running' AND j.lease_expires_at<=NOW() AND NOT EXISTS (
                    SELECT 1 FROM background_provider_job_staging s
                    JOIN provider_usage_events e ON e.id=s.embedding_event_id AND e.tenant_id=s.tenant_id
                    WHERE s.job_id=j.id AND s.tenant_id=j.tenant_id
                      AND s.embedding_state='event_reserved'
                      AND (e.dispatch_status<>'not_dispatched' OR e.status<>'pending'))""")
    except Exception as exc:
        raise JobStoreUnavailable("JOB_RECOVER_FAILED") from exc
    return int(queued.rsplit(" ", 1)[-1]), int(blocked.rsplit(" ", 1)[-1])
