"""Small worker primitives for durable background provider jobs.

2026-09-07 起接上正式路徑：`background_worker_loop` 由 app/main.py 的 lifespan
啟動，是這個子系統唯一的引擎。在那之前，這裡的每一個原語都寫完、也都有測試，
但真產線呼叫 0 次——七張表、818 行程式碼，零件齊全、沒有引擎
（封存決議與當時的理由留在 docs/ARCHIVED-BACKGROUND-IMPORT-20260901.md）。

接上的範圍只到 **embedding 這一段**：迴圈把排隊中的工作推進到 `validating`
就停手。後面的驗證、建索引、切換版本（indexing / publishing / finish）還沒有人接，
所以做完的工作會停在 validating，不會自己發布成顧客看得到的內容。

The primitive below freezes the expensive-provider order for one staged chunk so
the loop can retry without re-deciding cost and ledger semantics.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import math
import time
from typing import Awaitable, Callable
from uuid import UUID, uuid4

from .background_jobs import (
    ClaimedJob, JobContractError, attach_event, mark_dispatched_for_job,
    advance, begin_embedding_stage, claim, complete_artifact_for_job, fail_safe,
    heartbeat, next_embedding_job, plan_chunk_action, recover_expired,
    release_due_retries, schedule_retry,
)
from .config import settings
from .llm import ProviderCallFailed, normalize_provider_error
from .usage_ledger import UsageContext, begin, fail

logger = logging.getLogger(__name__)

# log 代碼固定不變：出事的人是用 grep 找它，不是用讀的。
CODE_TICK_FAILED = "BACKGROUND_WORKER_TICK_FAILED"
CODE_DISABLED = "BACKGROUND_WORKER_DISABLED"
CODE_BLOCKED = "BACKGROUND_WORKER_JOB_BLOCKED"
CODE_PARK_DENIED = "BACKGROUND_WORKER_PARK_DENIED"

EmbedProvider = Callable[[str], Awaitable[list[float]]]


class BackgroundWorkerBlocked(RuntimeError):
    """Stable worker block; never contains source text or provider details."""


@dataclass(frozen=True)
class ChunkProviderResult:
    item_no: int
    action: str
    event_id: UUID | None = None


@dataclass(frozen=True)
class EmbeddingStageResult:
    total: int
    processed: int
    provider_events: int
    reused_events: int
    ready_artifacts: int
    no_provider: int


def operation_for_job(kind: str) -> str:
    return "embedding_publish" if kind == "knowledge_publish" else "embedding_import"


def subject_kind_for_job(kind: str) -> str:
    return "knowledge_publish" if kind == "knowledge_publish" else "import"


def _valid_content_hash(content: str, content_hash: str) -> bool:
    return (len(content_hash) == 64
            and all(c in "0123456789abcdef" for c in content_hash)
            and hashlib.sha256(content.encode("utf-8")).hexdigest() == content_hash)


def _embedding_valid(embedding, expected_dimension: int) -> bool:
    return (isinstance(embedding, list)
            and len(embedding) == expected_dimension
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                    for v in embedding))


async def process_staged_embedding(
    pool,
    *,
    job: ClaimedJob,
    lease_token: UUID,
    item_no: int,
    content: str,
    content_hash: str,
    embedding_state: str,
    reconcile_mode: str | None = None,
    event_id: UUID | None = None,
    event_status: str | None = None,
    dispatch_status: str | None = None,
    embed_provider: EmbedProvider,
    provider_code: str = "self-hosted-bge",
    requested_model: str | None = None,
    expected_dimension: int = 1024,
) -> ChunkProviderResult:
    """Run provider work for one staged chunk only after durable gates pass.

    No provider call is made until:
    1. a usage event exists or a safe pending event is selected;
    2. the event is attached to the exact staged item under the job lease; and
    3. the same job-specific event is marked dispatched under the same lease.
    """
    if item_no < 0 or not content:
        raise JobContractError("WORKER_CHUNK_INPUT_INVALID")
    if not _valid_content_hash(content, content_hash):
        raise BackgroundWorkerBlocked("WORKER_CONTENT_HASH_MISMATCH")

    action = plan_chunk_action(
        reconcile_mode=reconcile_mode,
        embedding_state=embedding_state,
        event_status=event_status,
        dispatch_status=dispatch_status,
    )
    if action in {"USE_READY_ARTIFACT", "NO_PROVIDER"}:
        return ChunkProviderResult(item_no=item_no, action=action, event_id=event_id)
    if action == "BLOCK_AMBIGUOUS":
        raise BackgroundWorkerBlocked("WORKER_CHUNK_AMBIGUOUS")

    context = UsageContext(
        pool, job.tenant_id, job.request_id,
        subject_kind=subject_kind_for_job(job.kind),
        subject_id=str(job.id),
    )
    operation = operation_for_job(job.kind)
    reserved_event = event_id
    if action == "CREATE_REBUILD_EVENT":
        raise BackgroundWorkerBlocked("WORKER_REBUILD_REQUIRES_RESET_API")

    if action == "CREATE_PROVIDER_EVENT":
        reserved_event = await begin(
            context, operation, provider_code, requested_model=requested_model,
        )
        attached = await attach_event(
            pool, job_id=job.id, tenant_id=job.tenant_id, worker_id=job.lease_owner,
            lease_token=lease_token, item_no=item_no, event_id=reserved_event,
            content_hash=content_hash,
        )
        if not attached:
            raise BackgroundWorkerBlocked("WORKER_EVENT_ATTACH_DENIED")
    elif reserved_event is None:
        raise BackgroundWorkerBlocked("WORKER_EVENT_MISSING")

    dispatched = await mark_dispatched_for_job(
        pool, job_id=job.id, tenant_id=job.tenant_id, worker_id=job.lease_owner,
        lease_token=lease_token, item_no=item_no, event_id=reserved_event,
    )
    if not dispatched:
        raise BackgroundWorkerBlocked("WORKER_EVENT_DISPATCH_DENIED")

    started = time.monotonic()
    try:
        embedding = await embed_provider(content)
    except asyncio.CancelledError:
        await fail(context, reserved_event, "cancelled",
                   latency_ms=int((time.monotonic() - started) * 1000))
        raise
    except Exception as exc:
        code = normalize_provider_error(exc)
        await fail(context, reserved_event, code,
                   latency_ms=int((time.monotonic() - started) * 1000))
        raise ProviderCallFailed(code) from None

    if not _embedding_valid(embedding, expected_dimension):
        await fail(context, reserved_event, "invalid_response",
                   latency_ms=int((time.monotonic() - started) * 1000))
        raise ProviderCallFailed("invalid_response") from None

    saved = await complete_artifact_for_job(
        pool, job_id=job.id, tenant_id=job.tenant_id, worker_id=job.lease_owner,
        lease_token=lease_token, item_no=item_no, event_id=reserved_event,
        content_hash=content_hash, embedding=embedding,
        latency_ms=int((time.monotonic() - started) * 1000),
        expected_dimension=expected_dimension,
    )
    if not saved:
        raise BackgroundWorkerBlocked("WORKER_ARTIFACT_SAVE_DENIED")
    return ChunkProviderResult(item_no=item_no, action=action, event_id=reserved_event)


async def process_embedding_stage(
    pool,
    *,
    job: ClaimedJob,
    lease_token: UUID,
    embed_provider: EmbedProvider,
    provider_code: str = "self-hosted-bge",
    requested_model: str | None = None,
    expected_dimension: int = 1024,
    lease_seconds: int = 60,
    chunk_timeout_seconds: float = 45.0,
) -> EmbeddingStageResult:
    """Process all already-staged chunks for one claimed job.

    This is not a full worker loop: it does not fetch sources, split files,
    publish KB rows, expose a CLI, or support rebuild.  It only moves a claimed
    job through the embedding stage using the safe per-chunk primitive.
    """
    if chunk_timeout_seconds <= 0 or chunk_timeout_seconds >= lease_seconds:
        raise JobContractError("WORKER_TIMEOUT_INVALID")
    items = await begin_embedding_stage(
        pool, job_id=job.id, tenant_id=job.tenant_id,
        worker_id=job.lease_owner, lease_token=lease_token,
    )
    if not items:
        raise BackgroundWorkerBlocked("WORKER_STAGING_PRECHECK_FAILED")
    total = len(items)

    counts = {
        "CREATE_PROVIDER_EVENT": 0,
        "REUSE_PENDING_EVENT": 0,
        "USE_READY_ARTIFACT": 0,
        "NO_PROVIDER": 0,
    }
    for item in items:
        if not await heartbeat(
            pool, job_id=job.id, tenant_id=job.tenant_id, worker_id=job.lease_owner,
            lease_token=lease_token, lease_seconds=lease_seconds,
        ):
            raise BackgroundWorkerBlocked("WORKER_HEARTBEAT_DENIED")
        try:
            result = await asyncio.wait_for(
                process_staged_embedding(
                    pool, job=job, lease_token=lease_token, item_no=item.item_no,
                    content=item.content, content_hash=item.content_hash,
                    embedding_state=item.embedding_state,
                    reconcile_mode=item.reconcile_mode,
                    event_id=item.event_id,
                    event_status=item.event_status,
                    dispatch_status=item.dispatch_status,
                    embed_provider=embed_provider,
                    provider_code=provider_code,
                    requested_model=requested_model,
                    expected_dimension=expected_dimension,
                ),
                timeout=chunk_timeout_seconds,
            )
        except TimeoutError:
            raise BackgroundWorkerBlocked("WORKER_CHUNK_TIMEOUT") from None
        counts[result.action] = counts.get(result.action, 0) + 1

    if not await heartbeat(
        pool, job_id=job.id, tenant_id=job.tenant_id, worker_id=job.lease_owner,
        lease_token=lease_token, lease_seconds=lease_seconds,
    ):
        raise BackgroundWorkerBlocked("WORKER_HEARTBEAT_DENIED")
    if not await advance(
        pool, job_id=job.id, tenant_id=job.tenant_id, worker_id=job.lease_owner,
        lease_token=lease_token, stage="validating", completed_units=total,
        total_units=total,
    ):
        raise BackgroundWorkerBlocked("WORKER_STAGE_VALIDATING_DENIED")
    return EmbeddingStageResult(
        total=total,
        processed=total,
        provider_events=counts["CREATE_PROVIDER_EVENT"],
        reused_events=counts["REUSE_PENDING_EVENT"],
        ready_artifacts=counts["USE_READY_ARTIFACT"],
        no_provider=counts["NO_PROVIDER"],
    )


# 供應商錯誤碼（用量台帳的語彙）對應到工作的錯誤碼（工作表的語彙）。
# 兩套字彙刻意不共用：台帳記的是「這次呼叫怎麼死的」，工作表記的是
# 「這個工作要不要再試」。少了這張表就只能一律歸成 provider_failure，
# 於是「授權壞了」跟「對方忙」在後台長得一模一樣。
PROVIDER_ERROR_TO_JOB_ERROR = {
    "timeout": "provider_timeout",
    "auth": "provider_auth",
    "rate_limit": "provider_rate_limit",
    "invalid_response": "invalid_artifact",
    "cancelled": "cancelled",
}

# worker 自己擋下來的狀況（BackgroundWorkerBlocked）對應的工作錯誤碼。
# 沒列到的一律 invalid_artifact：不知道是什麼問題時，寧可扣住等人看，
# 也不要自動再打一次供應商——那是會花錢的方向。
BLOCK_CODE_TO_JOB_ERROR = {
    "WORKER_CHUNK_TIMEOUT": "provider_timeout",
    "WORKER_HEARTBEAT_DENIED": "lease_lost",
    "WORKER_EVENT_ATTACH_DENIED": "lease_lost",
    "WORKER_EVENT_DISPATCH_DENIED": "lease_lost",
    "WORKER_ARTIFACT_SAVE_DENIED": "lease_lost",
    "WORKER_STAGE_VALIDATING_DENIED": "lease_lost",
}


@dataclass(frozen=True)
class WorkerTick:
    """一輪 worker 做了什麼。回傳而不是只記 log，是為了讓測試問得出

        「那筆工作真的被推進了嗎」

    而不是只能問「有沒有例外」——後者在什麼都沒做的時候也是綠的。
    """
    released_retries: int
    requeued_leases: int
    blocked_leases: int
    outcome: str
    job_id: UUID | None = None
    stage_result: EmbeddingStageResult | None = None


async def _default_embed_provider(text: str) -> list[float]:
    """正式路徑的向量來源：自架 BGE-M3（text-embeddings-inference）。

    刻意不用 `retrieval.embed`，雖然那支做的是同一件事：它帶一個 256 筆的
    行程內 LRU，是為了「同一句話在一輪對話裡被算三次」設計的。匯入一批知識
    動輒幾百段、每段只算一次，走那條路會把顧客對話的快取整個沖掉——
    快取命中率掉光不會有任何錯誤訊息，只會讓每個人的回覆都慢半秒。

    也刻意不用 `embed_metered`：這條路的用量事件由 `process_staged_embedding`
    自己開（它要把事件綁到 staging 那一段），再讓這裡記一次就是雙重記帳。
    """
    from . import http_client
    resp = await http_client.get_client().post(
        settings.embedding_url, json={"inputs": text}, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    # 回傳形狀與 retrieval.embed 一致：TEI 回 [[...]]，其他服務可能直接回 [...]。
    if isinstance(data, list) and data and isinstance(data[0], list):
        return data[0]
    if isinstance(data, dict) and "embedding" in data:
        return data["embedding"]
    return data


async def _park_failed_job(pool, job: ClaimedJob, error_code: str, *,
                           now: datetime | None = None) -> str:
    """把做不下去的工作放回一個**有人看得到**的狀態，回傳處置結果。

    兩條路，順序不能反：

      1. `schedule_retry`：只有在台帳裡沒有「已送出、結果不明」的事件時才會成功。
         等於「這次還沒花到錢」，可以安全地整批重來。
      2. `fail_safe`：上面那條被拒絕就走這裡。它會自己判斷要標成 failed 還是
         blocked_manual——有事件已經送出去的，一律扣住等人裁決，因為自動重試
         等於同一批內容付兩次錢，而且會產生兩份互相矛盾的候選版本。

    兩條都不成立時（多半是租約已經過期、被別人接手了）只記一行，不再硬改狀態：
    那時候這個行程對這筆工作已經沒有發言權，`recover_expired` 會處理它。
    """
    base = now or datetime.now(timezone.utc)
    # 退避：第一次 1 分鐘，之後倍增，上限 30 分鐘。attempt_count 由 claim 累加，
    # 所以「一直失敗的工作」會自己愈退愈慢，不會每 30 秒去敲一次壞掉的供應商。
    delay = min(60 * 2 ** max(job.attempt_count - 1, 0), 1800)
    if await schedule_retry(
        pool, job_id=job.id, tenant_id=job.tenant_id, worker_id=job.lease_owner,
        lease_token=job.lease_token, next_retry_at=base + timedelta(seconds=delay),
        error_code=error_code,
    ):
        return "retry_scheduled"
    if await fail_safe(
        pool, job_id=job.id, tenant_id=job.tenant_id, worker_id=job.lease_owner,
        lease_token=job.lease_token, error_code=error_code,
    ):
        return "failed"
    logger.warning("%s 工作 %s 既排不進重試也標不了失敗，租約多半已經不在這裡；"
                   "交給 recover_expired 處理", CODE_PARK_DENIED, job.id)
    return "park_denied"


async def run_worker_once(pool, *, embed_provider: EmbedProvider,
                          worker_id: UUID | None = None,
                          lease_seconds: int = 60,
                          expected_dimension: int | None = None,
                          now: datetime | None = None) -> WorkerTick:
    """跑一輪：先維護佇列，再處理最多一個工作。

    維護放在處理之前，順序是有意義的：到期的重試與過期的租約都會**產生**新的
    排隊工作，先做完才輪得到它們，否則每一筆都要多等一輪。
    """
    released = await release_due_retries(pool)
    requeued, blocked = await recover_expired(pool)
    reference = await next_embedding_job(pool)
    if reference is None:
        return WorkerTick(released, requeued, blocked, "idle")

    job = await claim(pool, job_id=reference.id, tenant_id=reference.tenant_id,
                      worker_id=worker_id or uuid4(), lease_seconds=lease_seconds)
    if job is None:
        # 從挑到搶之間被別人拿走了。這是正常的併發結果，不是錯誤。
        return WorkerTick(released, requeued, blocked, "claim_lost", reference.id)

    try:
        result = await process_embedding_stage(
            pool, job=job, lease_token=job.lease_token, embed_provider=embed_provider,
            expected_dimension=expected_dimension or settings.embedding_dim,
            lease_seconds=lease_seconds,
        )
    except ProviderCallFailed as exc:
        code = PROVIDER_ERROR_TO_JOB_ERROR.get(str(exc), "provider_failure")
        outcome = await _park_failed_job(pool, job, code, now=now)
        logger.warning("%s 工作 %s 的供應商呼叫失敗（%s），處置=%s",
                       CODE_BLOCKED, job.id, code, outcome)
        return WorkerTick(released, requeued, blocked, outcome, job.id)
    except BackgroundWorkerBlocked as exc:
        code = BLOCK_CODE_TO_JOB_ERROR.get(str(exc), "invalid_artifact")
        outcome = await _park_failed_job(pool, job, code, now=now)
        logger.warning("%s 工作 %s 被 worker 擋下（%s），處置=%s",
                       CODE_BLOCKED, job.id, exc, outcome)
        return WorkerTick(released, requeued, blocked, outcome, job.id)

    return WorkerTick(released, requeued, blocked, "processed", job.id, result)


async def background_worker_loop(app, *, interval_seconds: int | None = None,
                                 embed_provider: EmbedProvider | None = None) -> None:
    """背景工作的引擎。由 app/main.py 的 lifespan 起，關機時要等它收完。

    為什麼一輪失敗不能讓整個迴圈死掉：這條線跟顧客對話共用同一個行程，
    迴圈炸掉就等於 lifespan 裡多一個沒人看的破 task，而服務照樣在跑——
    症狀是「匯入永遠不會完成」，跟「現在沒有匯入工作」長得一模一樣。

    但也不能安靜地吞掉。所以每一輪失敗都吼一次，並且**連續失敗會把間隔拉長**
    （上限 10 倍）。拉長不是為了安靜，是因為最可能的失敗是
    「sql/013 還沒套用到這個資料庫」這種要人動手的狀況——每 30 秒印一份
    traceback 只會把 log 淹到沒人看得下去，那反而讓真正的訊息消失。
    """
    interval = (settings.background_worker_interval_sec
                if interval_seconds is None else interval_seconds)
    if interval <= 0:
        logger.warning("%s 背景工作 worker 未啟動（間隔設為 %s）："
                       "排隊中的匯入工作不會有人處理", CODE_DISABLED, interval)
        return
    provider = embed_provider or _default_embed_provider
    # 這個行程的 worker 身分。整個行程共用一個，租約的 fencing 才認得出
    # 「還是原來那個我」——每輪換一個 UUID 會讓自己的心跳被自己判成外人。
    worker_id = uuid4()
    lease_seconds = settings.background_worker_lease_sec
    logger.info("背景工作 worker 啟動：每 %d 秒一輪，租約 %d 秒，worker=%s",
                interval, lease_seconds, worker_id)
    consecutive_failures = 0
    while True:
        try:
            tick = await run_worker_once(
                app.state.pool, embed_provider=provider, worker_id=worker_id,
                lease_seconds=lease_seconds)
        except asyncio.CancelledError:
            raise
        except Exception:
            consecutive_failures += 1
            logger.exception("%s 背景工作 worker 這一輪失敗（連續第 %d 次），下一輪重試",
                             CODE_TICK_FAILED, consecutive_failures)
        else:
            consecutive_failures = 0
            if tick.outcome != "idle" or tick.released_retries or tick.requeued_leases:
                logger.info("背景工作 worker：處置=%s job=%s 放行重試=%d 回收租約=%d 扣住=%d",
                            tick.outcome, tick.job_id, tick.released_retries,
                            tick.requeued_leases, tick.blocked_leases)
        await asyncio.sleep(interval * max(min(consecutive_failures, 10), 1))
