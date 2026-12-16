"""Cost and privacy guardrails for the admin-only single-question preview."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
from uuid import UUID


ACTOR_HOURLY_LIMIT = 20
TENANT_DAILY_LIMIT = 100
TENANT_IN_FLIGHT_LIMIT = 3
MAX_QUESTION_LENGTH = 500

_EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"(?<!\d)(?:\+?886[\s()-]?)?(?:0[\s()-]?)?(?:9(?:[\s-]?\d){8}|[2-8](?:[\s()-]?\d){7,8})(?!\d)")
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
_SECRET = re.compile(r"(?:密碼|password|passwd|信用卡|卡號|身分證|病歷|醫療紀錄)", re.I)
_TAIWAN_ID = re.compile(r"(?<![A-Za-z0-9])[A-Z][12]\d{8}(?!\d)", re.I)
_CREDENTIAL = re.compile(r"(?:bearer\s+[A-Za-z0-9._~-]{12,}|(?:api[_ -]?key|token)\s*[:=]\s*\S+|U[0-9a-f]{32})", re.I)


class PreviewInputError(ValueError):
    pass


@dataclass(frozen=True)
class Reservation:
    allowed: bool
    reason: str
    actor_used: int
    tenant_used: int


def validate_question(raw: str) -> str:
    question = raw.strip()
    if not question:
        raise PreviewInputError("請輸入一個顧客問句。")
    if len(question) > MAX_QUESTION_LENGTH:
        raise PreviewInputError("測試問句不可超過 500 字。")
    if (_EMAIL.search(question) or _PHONE.search(question) or _CARD.search(question)
            or _SECRET.search(question) or _TAIWAN_ID.search(question)
            or _CREDENTIAL.search(question)):
        raise PreviewInputError("這段文字可能包含個人或敏感資料，已停止試問。請改用虛構資料後重試。")
    return question


def question_hash(question: str) -> str:
    return hashlib.sha256(question.encode("utf-8")).hexdigest()


async def reserve(pool, request_id: UUID, actor_key: str, actor_user_id: int | None,
                  tenant_id: int, question: str) -> Reservation:
    """Atomically reserve both quotas. Any DB failure propagates and blocks preview."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", "preview-actor:" + actor_key)
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"preview-tenant:{tenant_id}")
            actor_used = await conn.fetchval("""SELECT count(*) FROM admin_preview_requests
                WHERE actor_key=$1 AND created_at >= NOW()-INTERVAL '1 hour'""", actor_key)
            tenant_used = await conn.fetchval("""SELECT count(*) FROM admin_preview_requests
                WHERE tenant_id=$1
                  AND created_at >= date_trunc('day',NOW() AT TIME ZONE 'Asia/Taipei') AT TIME ZONE 'Asia/Taipei'
                  AND created_at < (date_trunc('day',NOW() AT TIME ZONE 'Asia/Taipei') + INTERVAL '1 day') AT TIME ZONE 'Asia/Taipei'""", tenant_id)
            in_flight = await conn.fetchval("""SELECT count(*) FROM admin_preview_requests
                WHERE tenant_id=$1 AND status='reserved' AND created_at >= NOW()-INTERVAL '2 minutes'""", tenant_id)
            if actor_used >= ACTOR_HOURLY_LIMIT:
                return Reservation(False, "actor_hour", actor_used, tenant_used)
            if tenant_used >= TENANT_DAILY_LIMIT:
                return Reservation(False, "tenant_day", actor_used, tenant_used)
            if in_flight >= TENANT_IN_FLIGHT_LIMIT:
                return Reservation(False, "tenant_busy", actor_used, tenant_used)
            await conn.execute("""INSERT INTO admin_preview_requests
                (id,actor_key,actor_user_id,tenant_id,question_hash,question_length,status)
                VALUES($1,$2,$3,$4,$5,$6,'reserved')""",
                request_id, actor_key, actor_user_id, tenant_id,
                question_hash(question), len(question))
            return Reservation(True, "allowed", actor_used + 1, tenant_used + 1)


async def finish(pool, request_id: UUID, *, status: str, model_used: str = "",
                 latency_ms: int | None = None, error_code: str = "") -> None:
    async with pool.acquire() as conn:
        await conn.execute("""UPDATE admin_preview_requests
            SET status=$2,model_used=NULLIF($3,''),latency_ms=$4,
                error_code=NULLIF($5,''),finished_at=NOW()
            WHERE id=$1 AND status='reserved'""",
            request_id, status, model_used, latency_ms, error_code)
