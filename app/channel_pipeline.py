"""共用通路管線：任何通路把一則進站文字丟進來，跑完「品牌→會話→AI→轉真人→回覆」，回傳要送出的文字。

抽這層是為了新通路（Telegram／WhatsApp／IG／Messenger／Email）不必各自複製 web/LINE 的數百行；
既有 LINE／網頁本輪不改（它們有串流、選單、完整 consent 流程等進階行為，風險高）。

最小正確路徑（契約見 docs/OMNICHANNEL-INTEGRATION-PLAN-20261003.md，摘要）：
1. tenant 由呼叫端先解析好（查不到就別進來，不可退回預設品牌）。
2. get_or_create_conversation 會自動認列會員，通路不必自己 upsert。
3. save_message("user") 自動記會員互動；save_message("assistant") 在同一交易自動推進 decision_state，
   所以通路不要自己接 decision_state（逐點接會漏輪）。
4. core.handle 必須帶 conversation_id（否則用量記錄 raise）；history 傳 [:-1] 排除剛存的這句。
5. 轉真人第一版只做「偵測到 handoff → create_handoff 建單 ＋ 回一句提示」，完整 consent 流程延後。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from uuid import uuid4

from .chat_core import detect_lang

logger = logging.getLogger(__name__)

HANDOFF_NOTICE_ZH = "已為您轉接客服人員，稍後由真人與您聯繫。"


@dataclass
class InboundResult:
    reply_text: str
    handed_off: bool = False
    conversation_id: int | None = None


async def run_inbound(store, core, tenant, *, channel: str, external_user_id: str,
                      text: str) -> InboundResult:
    """一則進站文字 → 要回覆的文字。tenant 必須由呼叫端先解析好（None 不要進來）。"""
    conv = await store.get_or_create_conversation(tenant.id, channel, external_user_id)
    conv_id = conv["id"]
    await store.save_message(conv_id, "user", text)

    history = await store.get_context_history(conv_id, limit=12)
    lang = detect_lang(text, conv.get("preferred_lang") or "zh-TW")
    result = await core.handle(
        text, tenant,
        history=history[:-1] if history else [],
        lang=lang,
        request_id=uuid4(),
        conversation_id=conv_id,
    )

    await store.save_message(
        conv_id, "assistant", result.text,
        top_score=result.top_score,
        cited_chunk_ids=result.cited_chunk_ids or None,
        model_used=result.model_used,
        handoff_reason=result.handoff_reason,
        latency_ms=result.latency_ms,
    )

    if result.handoff:
        # 第一版：直接建單（create_handoff 內含同顧客未結單去重＋advisory lock），回一句提示。
        # 完整 contact_bundle/consent 流程延後，等共用管線成熟再接 handoff_flow。
        await store.create_handoff(
            conv_id, result.handoff_reason or "user_request",
            conv.get("preferred_lang") or lang, tenant)
        reply = f"{result.text}\n\n{HANDOFF_NOTICE_ZH}" if result.text else HANDOFF_NOTICE_ZH
        return InboundResult(reply_text=reply, handed_off=True, conversation_id=conv_id)

    return InboundResult(reply_text=result.text, handed_off=False, conversation_id=conv_id)
