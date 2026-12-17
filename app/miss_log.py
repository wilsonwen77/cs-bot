"""Wave 8 miss log：bot 答不出來事件的持久化 + review 流程。

Wilson 2026-11-11：bot 顧客問題沒命中時留下紀錄、供週批次分群 + AI 建議新罐頭。
顧客流程不等它、log 失敗吞掉（asyncio.create_task + 內部 try/except）。

架構層：
- L1 本模組：寫入 + 讀取 + reviewer 流程
- L2 canned_suggester.py：分群 + AI 建議
- L3 admin.py：/admin/canned-suggestions 後台頁
"""
from __future__ import annotations

import logging
from typing import Literal, Sequence

logger = logging.getLogger(__name__)

FlagReason = Literal["low_score", "user_negated", "handoff", "empty_recall"]
ReviewerDecision = Literal["accepted", "rejected", "merged_into"]


async def log_miss(
    pool,
    *,
    tenant_id: int,
    question: str,
    flag_reason: FlagReason,
    conversation_id: int | None = None,
    top_chunk_id: int | None = None,
    top_score: float | None = None,
    answer_text: str | None = None,
) -> int | None:
    """寫一筆 miss。失敗吞掉、顧客流程不受影響。

    回傳新 row id；失敗回 None。
    """
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """INSERT INTO chatbot_miss_log
                   (tenant_id, conversation_id, question, top_chunk_id, top_score,
                    answer_text, flag_reason)
                   VALUES ($1,$2,$3,$4,$5,$6,$7)
                   RETURNING id""",
                tenant_id, conversation_id, question, top_chunk_id, top_score,
                answer_text, flag_reason,
            )
            return row["id"] if row else None
    except Exception:
        # 任何錯誤都不往上拋：顧客流程不該因為 log 失敗而中斷。
        logger.exception("miss_log.log_miss failed tenant=%s reason=%s", tenant_id, flag_reason)
        return None


async def recent_misses(
    pool, *, tenant_id: int, limit: int = 100, reviewed: bool = False,
) -> list[dict]:
    """撈某品牌的 miss。預設只看未 review 的。"""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT id, conversation_id, question, top_chunk_id, top_score,
                      answer_text, flag_reason, cluster_id, reviewed,
                      suggested_intent_code, suggested_canned_text, suggested_keywords,
                      reviewer_decision, reviewer_merged_into, created_at
               FROM chatbot_miss_log
               WHERE tenant_id = $1 AND reviewed = $2
               ORDER BY created_at DESC
               LIMIT $3""",
            tenant_id, reviewed, limit,
        )
        return [dict(r) for r in rows]


async def mark_cluster(pool, *, miss_ids: Sequence[int], cluster_id: int) -> int:
    """週批次分群完成後、把一組 miss id 標上同一個 cluster_id。回傳更新筆數。"""
    if not miss_ids:
        return 0
    async with pool.acquire() as conn:
        result = await conn.execute(
            """UPDATE chatbot_miss_log
               SET cluster_id = $1
               WHERE id = ANY($2::bigint[]) AND cluster_id IS NULL""",
            cluster_id, list(miss_ids),
        )
    # asyncpg result: "UPDATE N"
    return int(result.split()[-1]) if result.startswith("UPDATE") else 0


async def attach_suggestion(
    pool, *, cluster_id: int, intent_code: str, canned_text: str,
    keywords: Sequence[str],
) -> int:
    """AI 建議產生後、填進該 cluster 所有 miss 的 suggestion 欄位。"""
    async with pool.acquire() as conn:
        result = await conn.execute(
            """UPDATE chatbot_miss_log
               SET suggested_intent_code = $1,
                   suggested_canned_text = $2,
                   suggested_keywords = $3::text[]
               WHERE cluster_id = $4 AND reviewed = FALSE""",
            intent_code, canned_text, list(keywords), cluster_id,
        )
    return int(result.split()[-1]) if result.startswith("UPDATE") else 0


async def accept_suggestion(
    pool, *, miss_id: int,
) -> bool:
    """客服 review 接受建議、標記 reviewed=TRUE + decision='accepted'。
    真正的 CANNED 寫入在 admin.py 透過 diff preview 手動 edit、本函式只改 log 狀態。
    """
    async with pool.acquire() as conn:
        result = await conn.execute(
            """UPDATE chatbot_miss_log
               SET reviewed = TRUE, reviewer_decision = 'accepted'
               WHERE id = $1 AND reviewed = FALSE""",
            miss_id,
        )
    return result == "UPDATE 1"


async def reject_suggestion(pool, *, miss_id: int) -> bool:
    """客服 review 拒絕建議（可能是誤觸發 or 不需要新 intent）。"""
    async with pool.acquire() as conn:
        result = await conn.execute(
            """UPDATE chatbot_miss_log
               SET reviewed = TRUE, reviewer_decision = 'rejected'
               WHERE id = $1 AND reviewed = FALSE""",
            miss_id,
        )
    return result == "UPDATE 1"


async def merge_into(
    pool, *, miss_id: int, existing_intent_code: str,
) -> bool:
    """客服決定「這類問題該歸到既有 intent」、只加關鍵字、不建新 intent。"""
    async with pool.acquire() as conn:
        result = await conn.execute(
            """UPDATE chatbot_miss_log
               SET reviewed = TRUE,
                   reviewer_decision = 'merged_into',
                   reviewer_merged_into = $2
               WHERE id = $1 AND reviewed = FALSE""",
            miss_id, existing_intent_code,
        )
    return result == "UPDATE 1"
