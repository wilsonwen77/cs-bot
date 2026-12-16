"""Privacy-safe provider usage events. Never accepts prompt or response content."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import logging
import re
from uuid import UUID, uuid4

from .config import settings

logger = logging.getLogger(__name__)

# log 代碼固定不變：出事的人是用 grep 找它，不是用讀的。
CODE_RECLAIMED = "USAGE_LEDGER_STALE_RECLAIMED"
CODE_RECLAIM_DISABLED = "USAGE_LEDGER_RECLAIM_DISABLED"


OPERATIONS = frozenset({
    "llm_main", "llm_chitchat", "llm_rewrite", "embedding_search",
    "embedding_cache_lookup", "embedding_cache_store", "embedding_import",
    "embedding_publish", "rerank_search",
})
ERROR_CODES = frozenset({
    "timeout", "auth", "rate_limit", "provider_4xx", "provider_5xx",
    "invalid_response", "network", "cancelled",
})
SUBJECT_KINDS = frozenset({"customer_chat", "admin_preview", "import", "knowledge_publish", "cache"})
FINISH_REASONS = frozenset({"stop", "length", "content_filter", "tool_calls", "unknown"})
USAGE_STATES = frozenset({"reported", "not_reported", "not_applicable"})
_SAFE_SUBJECT_ID = re.compile(r"^(?:[0-9a-f]{64}|[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})$")
_SAFE_PROVIDER_FIELD = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")


class UsageContextRequired(ValueError):
    pass


class UsageLedgerUnavailable(RuntimeError):
    pass


class UsageTransitionInvalid(RuntimeError):
    pass


@dataclass(frozen=True)
class UsageContext:
    pool: object
    tenant_id: int
    request_id: UUID
    conversation_id: int | None = None
    subject_kind: str | None = None
    subject_id: str | None = None

    def __post_init__(self):
        if self.pool is None or not self.tenant_id or not isinstance(self.request_id, UUID):
            raise UsageContextRequired("USAGE_CONTEXT_REQUIRED")
        if self.subject_kind is not None and self.subject_kind not in SUBJECT_KINDS:
            raise UsageContextRequired("USAGE_SUBJECT_KIND_INVALID")
        if self.subject_kind is None and self.subject_id is not None:
            raise UsageContextRequired("USAGE_SUBJECT_PAIR_INVALID")
        if self.subject_kind == "customer_chat" and (self.conversation_id is None or self.subject_id is not None):
            raise UsageContextRequired("USAGE_CUSTOMER_SUBJECT_INVALID")
        if self.subject_kind not in (None, "customer_chat") and self.subject_id is None:
            raise UsageContextRequired("USAGE_SUBJECT_PAIR_INVALID")
        if self.conversation_id is not None and self.subject_kind != "customer_chat":
            raise UsageContextRequired("USAGE_CONVERSATION_SUBJECT_INVALID")
        if self.subject_id is not None and not _SAFE_SUBJECT_ID.fullmatch(self.subject_id):
            raise UsageContextRequired("USAGE_SUBJECT_ID_INVALID")


async def begin(context: UsageContext, operation: str, provider: str,
                requested_model: str | None = None, *, parent_event_id: UUID | None = None,
                cache_hit: bool = False) -> UUID:
    if (operation not in OPERATIONS or not _SAFE_PROVIDER_FIELD.fullmatch(provider)
            or (requested_model is not None and not _SAFE_PROVIDER_FIELD.fullmatch(requested_model))):
        raise UsageContextRequired("USAGE_OPERATION_REQUIRED")
    event_id = uuid4()
    try:
        async with context.pool.acquire() as conn:
            await conn.execute("""INSERT INTO provider_usage_events
              (id,request_id,parent_event_id,tenant_id,conversation_id,subject_kind,
               subject_id,operation,provider,requested_model,cache_hit)
              VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)""",
              event_id, context.request_id, parent_event_id, context.tenant_id,
              context.conversation_id, context.subject_kind, context.subject_id,
              operation, provider, requested_model, cache_hit)
    except UsageTransitionInvalid:
        raise
    except Exception as exc:
        raise UsageLedgerUnavailable("USAGE_LEDGER_BEGIN_FAILED") from exc
    return event_id


async def mark_dispatched(context: UsageContext, event_id: UUID) -> bool:
    try:
        async with context.pool.acquire() as conn:
            result = await conn.execute("""UPDATE provider_usage_events
              SET dispatch_status='dispatched' WHERE id=$1 AND tenant_id=$2
                AND status='pending' AND dispatch_status='not_dispatched' AND cache_hit=FALSE
                AND COALESCE(subject_kind,'') NOT IN ('import','knowledge_publish')""",
              event_id, context.tenant_id)
            if result != "UPDATE 1":
                row = await conn.fetchrow("SELECT status,cache_hit FROM provider_usage_events WHERE id=$1 AND tenant_id=$2", event_id, context.tenant_id)
                if row is None or (row["status"] == "pending" and row["cache_hit"]):
                    raise UsageTransitionInvalid("USAGE_DISPATCH_TRANSITION_INVALID")
    except UsageTransitionInvalid:
        raise
    except Exception as exc:
        raise UsageLedgerUnavailable("USAGE_LEDGER_DISPATCH_FAILED") from exc
    return result == "UPDATE 1"


def hash_provider_request_id(value: str | None) -> str | None:
    if not value:
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


async def succeed(context: UsageContext, event_id: UUID, *, actual_model: str | None = None,
                  usage_state: str,
                  input_tokens: int | None = None, output_tokens: int | None = None,
                  cached_input_tokens: int | None = None, reasoning_tokens: int | None = None,
                  latency_ms: int | None = None, finish_reason: str | None = None,
                  provider_request_id: str | None = None) -> bool:
    values = (input_tokens, output_tokens, cached_input_tokens, reasoning_tokens, latency_ms)
    if any(value is not None and value < 0 for value in values):
        raise ValueError("USAGE_VALUE_NEGATIVE")
    if finish_reason is not None and finish_reason not in FINISH_REASONS:
        finish_reason = "unknown"
    if usage_state not in USAGE_STATES:
        raise ValueError("USAGE_STATE_INVALID")
    token_values = values[:4]
    if usage_state == "reported" and all(value is None for value in token_values):
        raise ValueError("USAGE_REPORTED_WITHOUT_TOKENS")
    if usage_state != "reported" and any(value is not None for value in token_values):
        raise ValueError("USAGE_UNREPORTED_WITH_TOKENS")
    if actual_model is not None and not _SAFE_PROVIDER_FIELD.fullmatch(actual_model):
        raise ValueError("USAGE_MODEL_INVALID")
    try:
        async with context.pool.acquire() as conn:
            result = await conn.execute("""UPDATE provider_usage_events SET
              status='succeeded',actual_model=$3,usage_state=$4,input_tokens=$5,
              output_tokens=$6,cached_input_tokens=$7,reasoning_tokens=$8,latency_ms=$9,
              finish_reason=$10,provider_request_id_hash=$11,finished_at=NOW()
              WHERE id=$1 AND tenant_id=$2 AND status='pending' AND (
                ($4 IN ('reported','not_reported') AND dispatch_status='dispatched' AND cache_hit=FALSE)
                OR ($4='not_applicable' AND dispatch_status='not_dispatched' AND cache_hit=TRUE)
              )""",
              event_id, context.tenant_id, actual_model, usage_state, input_tokens, output_tokens,
              cached_input_tokens, reasoning_tokens, latency_ms, finish_reason,
              hash_provider_request_id(provider_request_id))
            if result != "UPDATE 1":
                row = await conn.fetchrow("SELECT status FROM provider_usage_events WHERE id=$1 AND tenant_id=$2", event_id, context.tenant_id)
                if row is None or row["status"] == "pending":
                    raise UsageTransitionInvalid("USAGE_SUCCESS_TRANSITION_INVALID")
    except UsageTransitionInvalid:
        raise
    except Exception as exc:
        raise UsageLedgerUnavailable("USAGE_LEDGER_FINALIZE_FAILED") from exc
    return result == "UPDATE 1"


async def fail(context: UsageContext, event_id: UUID, error_code: str,
               *, latency_ms: int | None = None) -> bool:
    if error_code not in ERROR_CODES:
        raise ValueError("USAGE_ERROR_CODE_INVALID")
    if latency_ms is not None and latency_ms < 0:
        raise ValueError("USAGE_VALUE_NEGATIVE")
    try:
        async with context.pool.acquire() as conn:
            result = await conn.execute("""UPDATE provider_usage_events SET
              status='failed',usage_state='unknown',error_code=$3,latency_ms=$4,finished_at=NOW()
              WHERE id=$1 AND tenant_id=$2 AND status='pending'
                AND dispatch_status='dispatched' AND cache_hit=FALSE""",
              event_id, context.tenant_id, error_code, latency_ms)
            if result != "UPDATE 1":
                row = await conn.fetchrow("SELECT status FROM provider_usage_events WHERE id=$1 AND tenant_id=$2", event_id, context.tenant_id)
                if row is None or row["status"] == "pending":
                    raise UsageTransitionInvalid("USAGE_FAILURE_TRANSITION_INVALID")
    except UsageTransitionInvalid:
        raise
    except Exception as exc:
        raise UsageLedgerUnavailable("USAGE_LEDGER_FINALIZE_FAILED") from exc
    return result == "UPDATE 1"


async def abandon_stale(pool, older_than_minutes: int = 15) -> int:
    if older_than_minutes < 1:
        raise ValueError("USAGE_ABANDON_WINDOW_INVALID")
    async with pool.acquire() as conn:
        result = await conn.execute("""UPDATE provider_usage_events SET
          status='abandoned',finished_at=NOW()
          WHERE status='pending' AND started_at < NOW()-($1::int * INTERVAL '1 minute')""",
          older_than_minutes)
    return int(result.rsplit(" ", 1)[-1])


async def reclaim_stale_loop(app, *, interval_seconds: int | None = None,
                             older_than_minutes: int | None = None) -> None:
    """定期把卡住的 pending 用量事件標成 abandoned。由 app/main.py 的 lifespan 起。

    為什麼需要它：`begin()` 先寫一筆 pending，呼叫完才 `succeed`/`fail`。
    行程在中間死掉（部署硬砍、供應商把連線掛住）時那一筆永遠停在 pending，
    於是每一份用量報表都少算一次呼叫，而日檢的 stuck_pending 只會一直長。
    在這個迴圈接上以前，那個數字沒有任何人去清。

    標成 abandoned 不是「刪掉問題」：它跟 succeeded／failed 是三種不同的結局，
    報表看得出「這幾次我們不知道發生什麼事」。安靜地留在 pending 才是消失。
    """
    interval = (settings.usage_reclaim_interval_sec
                if interval_seconds is None else interval_seconds)
    window = (settings.usage_reclaim_after_minutes
              if older_than_minutes is None else older_than_minutes)
    if interval <= 0:
        logger.warning("%s 用量台帳回收未啟動（間隔設為 %s）："
                       "卡住的 pending 事件不會有人清", CODE_RECLAIM_DISABLED, interval)
        return
    logger.info("用量台帳回收啟動：每 %d 秒掃一次，超過 %d 分鐘沒有結果的視為卡住",
                interval, window)
    while True:
        try:
            count = await abandon_stale(app.state.pool, window)
            if count:
                # 有東西可清一律吼出來。這個數字持續不為零，代表有行程在
                # 「呼叫供應商的中途」反覆死掉——那是另一個要查的問題，
                # 不是這個迴圈該默默吸收的日常。
                logger.warning("%s 把 %d 筆卡住超過 %d 分鐘的用量事件標成 abandoned",
                               CODE_RECLAIMED, count, window)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("用量台帳回收這一輪失敗，下一輪自動重試")
        await asyncio.sleep(interval)
