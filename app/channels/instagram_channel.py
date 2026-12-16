"""Instagram 私訊薄轉接器：IG 私訊走 Messenger 平台，與 messenger_channel 共用 _meta_common。

差別只在設定（IG 帳號連的粉專 token、自己的 verify/app secret）與前綴 /instagram。
注意（Meta 政策）：IG 自動私訊每小時上限 200 則、客戶來訊後 24 小時內才可回——這是 Meta 端限制，程式不另擋。
"""
from __future__ import annotations

import json
import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse

from ..channel_pipeline import run_inbound
from ..config import settings
from ._meta_common import extract_messenger_messages, send_messenger_message, verify_handshake, verify_signature

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/instagram")
CHANNEL = "instagram"


@router.get("/webhook")
async def instagram_verify(request: Request):
    p = request.query_params
    challenge = verify_handshake(p.get("hub.mode"), p.get("hub.verify_token"),
                                 p.get("hub.challenge"), settings.instagram_verify_token)
    if challenge is None:
        raise HTTPException(status_code=403, detail="verify failed")
    return PlainTextResponse(challenge)


@router.post("/webhook")
async def instagram_webhook(request: Request):
    raw = await request.body()
    if not verify_signature(settings.instagram_app_secret, raw, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(status_code=403, detail="bad signature")
    messages = extract_messenger_messages(json.loads(raw or b"{}"))
    if not messages:
        return {"ok": True}
    tenant = request.app.state.tenants.by_slug(settings.instagram_tenant_slug)
    if tenant is None:
        logger.error("Instagram 對應品牌 slug=%s 不存在", settings.instagram_tenant_slug)
        return {"ok": True}
    for sender, text in messages:
        try:
            result = await run_inbound(request.app.state.store, request.app.state.core, tenant,
                                       channel=CHANNEL, external_user_id=sender, text=text)
            await send_messenger_message(settings.instagram_page_token, sender, result.reply_text,
                                         graph_version=settings.meta_graph_version)
        except Exception:
            logger.exception("Instagram 進站處理失敗 sender=%s", sender)
            await send_messenger_message(settings.instagram_page_token, sender, "抱歉，系統忙碌中，請稍後再試。",
                                         graph_version=settings.meta_graph_version)
    return {"ok": True}
