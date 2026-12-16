# -*- coding: utf-8 -*-
"""聯絡完成通知：顧客留下電話/Email 的那一刻，立刻通知客服「可回電」。

為什麼（2026-09-03 來單鈴工程，Codex 設計、主線審核落地）：
建工單時已會寄信（notify_handoff），但那封只有問題沒有聯絡方式；
顧客走完聯絡流程、真的留下回電方式的那一刻反而靜音——
整條轉真人鏈路最可行動的時刻沒有鈴。

防重（不改 schema）：在該對話最新未結工單的 transcript 尾端原子地
蓋一枚標記，蓋章成功才寄信；同一張工單第二次呼叫蓋不了章、就不寄。
UPDATE ... WHERE transcript NOT LIKE 的單句原子性由資料庫保證，
兩個併發請求最多一個蓋章成功。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from .notify import notify_handoff_contact_completed

logger = logging.getLogger(__name__)

CONTACT_NOTIFY_MARKER = "contact_notify:completed:v1"


@dataclass(frozen=True)
class ContactNotifyTicket:
    handoff_id: int
    transcript: str


def has_contact_notify_marker(transcript: str | None) -> bool:
    return CONTACT_NOTIFY_MARKER in (transcript or "")


async def mark_contact_notify_once(pool, conversation_id: int) -> ContactNotifyTicket | None:
    """對該對話最新未結工單蓋「已通知」章；蓋不了（沒工單或已蓋過）回 None。"""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE handoffs
               SET transcript = transcript || E'\\n\\n【系統】contact_notify:completed:v1'
             WHERE id = (
                SELECT id FROM handoffs
                 WHERE conversation_id = $1
                   AND resolved_at IS NULL
                   AND transcript NOT LIKE '%contact_notify:completed:v1%'
                 ORDER BY created_at DESC
                 LIMIT 1
             )
             RETURNING id, transcript
            """,
            conversation_id,
        )
    if not row:
        return None
    return ContactNotifyTicket(handoff_id=row["id"], transcript=row["transcript"] or "")


async def notify_contact_completed_safely(app, tenant, conversation_id: int, contact: str) -> None:
    """背景寄送。失敗只記 log——聯絡資料已在資料庫，絕不影響顧客那邊的回覆。"""
    try:
        ticket = await mark_contact_notify_once(app.state.pool, conversation_id)
        if ticket is None:
            logger.info("聯絡完成通知略過（無待處理工單或已通知）conversation=%s", conversation_id)
            return
        await notify_handoff_contact_completed(tenant, contact, ticket.transcript)
    except Exception:
        logger.exception("背景寄送聯絡完成通知失敗（資料已保存，不影響顧客）")
