"""Telegram 薄轉接器：webhook 收 update → 共用通路管線 → sendMessage 回覆。

用原生 Bot API over httpx（專案已用 httpx、不加新依賴）。token 從 settings.telegram_bot_token（.env）。
一個 bot 對應一個品牌（settings.telegram_tenant_slug，預設 default）；多品牌日後用 token→slug 對應表擴充。
webhook 路徑帶 secret 標頭驗證（setWebhook 時設的 secret_token，Telegram 以 X-Telegram-Bot-Api-Secret-Token 帶回）。
"""
from __future__ import annotations

import logging

import httpx
from fastapi import APIRouter, HTTPException, Request

from ..channel_pipeline import run_inbound
from ..config import settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/telegram")
CHANNEL = "telegram"
API_BASE = "https://api.telegram.org"


async def send_message(chat_id, text: str) -> bool:
    """送一則文字給 Telegram 聊天；回是否送達。token 缺或 API 失敗回 False、不丟例外。"""
    token = settings.telegram_bot_token
    if not token:
        logger.warning("Telegram 未設定 TELEGRAM_BOT_TOKEN，無法送出")
        return False
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                f"{API_BASE}/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": text})
        return resp.status_code == 200 and bool(resp.json().get("ok"))
    except Exception:
        logger.exception("Telegram sendMessage 失敗 chat_id=%s", chat_id)
        return False


# 一次性 webhook 設定由 團隊 手動 curl（避免無常態呼叫端的孤兒）：
#   curl "https://api.telegram.org/bot<TOKEN>/setWebhook?url=https://demo.example.com/telegram/webhook&secret_token=<SECRET>"


def _extract(update: dict) -> tuple[str | None, int | None, str | None]:
    """從 update 取 (文字, chat_id, external_user_id)。非訊息/非文字回 (None, …)。"""
    message = update.get("message") or update.get("edited_message")
    if not isinstance(message, dict):
        return None, None, None
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    from_user = message.get("from") or {}
    external_user_id = from_user.get("id") or chat_id
    text = message.get("text")
    return (text if isinstance(text, str) else None,
            chat_id,
            str(external_user_id) if external_user_id is not None else None)


@router.post("/webhook")
async def telegram_webhook(request: Request):
    secret = settings.telegram_webhook_secret
    if secret and request.headers.get("X-Telegram-Bot-Api-Secret-Token") != secret:
        raise HTTPException(status_code=403, detail="bad secret token")

    update = await request.json()
    text, chat_id, external_user_id = _extract(update)
    if not text or chat_id is None or external_user_id is None:
        return {"ok": True}  # 非文字訊息（貼圖/圖片/加入群組等）本版忽略、不報錯

    tenant = request.app.state.tenants.by_slug(settings.telegram_tenant_slug)
    if tenant is None:
        logger.error("Telegram 對應品牌 slug=%s 不存在，無法處理", settings.telegram_tenant_slug)
        await send_message(chat_id, "系統設定異常，請稍後再試或改用其他管道。")
        return {"ok": True}

    try:
        result = await run_inbound(
            request.app.state.store, request.app.state.core, tenant,
            channel=CHANNEL, external_user_id=external_user_id, text=text)
        await send_message(chat_id, result.reply_text)
    except Exception:
        logger.exception("Telegram 進站處理失敗 chat_id=%s", chat_id)
        await send_message(chat_id, "抱歉，系統忙碌中，請稍後再試。")
    return {"ok": True}
