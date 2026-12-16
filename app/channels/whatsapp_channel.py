"""WhatsApp 薄轉接器：官方 Cloud API。webhook GET 驗證＋POST 收訊 → 共用管線 → 送出。

送出走 Graph API：POST /{phone_number_id}/messages（Bearer access_token）。
一個號碼對應一個品牌（settings.whatsapp_tenant_slug）；憑證全放 .env。
"""
from __future__ import annotations

import json
import logging

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse

from ..channel_pipeline import run_inbound
from ..config import settings
from ._meta_common import GRAPH, verify_handshake, verify_signature

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/whatsapp")
CHANNEL = "whatsapp"


def _extract(data: dict) -> list[tuple[str, str]]:
    """WhatsApp webhook → [(from_wa_id, text)…]。只取 type=text。狀態回報（delivered/read）略過。"""
    out: list[tuple[str, str]] = []
    for entry in data.get("entry", []) or []:
        for change in entry.get("changes", []) or []:
            value = change.get("value") or {}
            for msg in value.get("messages", []) or []:
                if msg.get("type") != "text":
                    continue
                sender = msg.get("from")
                text = (msg.get("text") or {}).get("body")
                if sender and isinstance(text, str) and text:
                    out.append((str(sender), text))
    return out


async def send_message(to, text: str) -> bool:
    token = settings.whatsapp_access_token
    pnid = settings.whatsapp_phone_number_id
    if not token or not pnid:
        logger.warning("WhatsApp 未設 access_token/phone_number_id，無法送出")
        return False
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                f"{GRAPH}/{settings.meta_graph_version}/{pnid}/messages",
                headers={"Authorization": f"Bearer {token}"},
                json={"messaging_product": "whatsapp", "to": to,
                      "type": "text", "text": {"body": text}})
        return resp.status_code == 200
    except Exception:
        logger.exception("WhatsApp 送出失敗 to=%s", to)
        return False


@router.get("/webhook")
async def whatsapp_verify(request: Request):
    p = request.query_params
    challenge = verify_handshake(p.get("hub.mode"), p.get("hub.verify_token"),
                                 p.get("hub.challenge"), settings.whatsapp_verify_token)
    if challenge is None:
        raise HTTPException(status_code=403, detail="verify failed")
    return PlainTextResponse(challenge)


@router.post("/webhook")
async def whatsapp_webhook(request: Request):
    raw = await request.body()
    if not verify_signature(settings.whatsapp_app_secret, raw, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(status_code=403, detail="bad signature")
    data = json.loads(raw or b"{}")
    messages = _extract(data)
    if not messages:
        return {"ok": True}  # 狀態回報/非文字：忽略不報錯
    tenant = request.app.state.tenants.by_slug(settings.whatsapp_tenant_slug)
    if tenant is None:
        logger.error("WhatsApp 對應品牌 slug=%s 不存在", settings.whatsapp_tenant_slug)
        return {"ok": True}
    for sender, text in messages:
        try:
            result = await run_inbound(request.app.state.store, request.app.state.core, tenant,
                                       channel=CHANNEL, external_user_id=sender, text=text)
            await send_message(sender, result.reply_text)
        except Exception:
            logger.exception("WhatsApp 進站處理失敗 from=%s", sender)
            await send_message(sender, "抱歉，系統忙碌中，請稍後再試。")
    return {"ok": True}
