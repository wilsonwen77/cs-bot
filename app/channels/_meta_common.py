"""Meta 家族通路（WhatsApp／Messenger／Instagram）共用：

- webhook GET 驗證握手（Meta 設定 webhook 時打 GET，帶 hub.mode/verify_token/challenge）。
- webhook POST 簽章驗證（X-Hub-Signature-256＝HMAC-SHA256(app_secret, body)）。
- Messenger 平台（Messenger＋Instagram 私訊共用）收訊解析與送出（POST /me/messages）。

WhatsApp 的 payload 與送出 API 與 Messenger 不同，另寫在 whatsapp_channel.py。
用原生 Graph API over httpx、不加新依賴。
"""
from __future__ import annotations

import hashlib
import hmac
import logging

import httpx

logger = logging.getLogger(__name__)

GRAPH = "https://graph.facebook.com"


def verify_handshake(mode, token, challenge, expected_token: str):
    """Meta webhook 設定時的 GET 驗證：mode=subscribe 且 token 相符 → 回 challenge；否則 None。"""
    if mode == "subscribe" and token and expected_token and token == expected_token:
        return challenge
    return None


def verify_signature(app_secret: str, raw_body: bytes, header) -> bool:
    """驗 X-Hub-Signature-256。未設 app_secret 時放行（僅限開發、記 log）——正式站務必設。"""
    if not app_secret:
        logger.warning("Meta 通路未設 app_secret，略過簽章驗證（僅限開發）")
        return True
    if not header or not isinstance(header, str) or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.split("=", 1)[1])


def extract_messenger_messages(data: dict) -> list[tuple[str, str]]:
    """Messenger／IG 私訊 webhook → [(sender_id, text)…]。只取有文字的；回聲（echo）與非文字略過。"""
    out: list[tuple[str, str]] = []
    for entry in data.get("entry", []) or []:
        for ev in entry.get("messaging", []) or []:
            msg = ev.get("message") or {}
            if msg.get("is_echo"):
                continue  # 自己送出的回聲，不要當成進站
            text = msg.get("text")
            sender = (ev.get("sender") or {}).get("id")
            if isinstance(text, str) and text and sender:
                out.append((str(sender), text))
    return out


async def send_messenger_message(token: str, recipient_id, text: str, *, graph_version: str) -> bool:
    """Messenger／IG 共用送出：POST /me/messages（page/IG token）。回是否送達，不丟例外。"""
    if not token:
        logger.warning("Messenger/IG 未設 page token，無法送出")
        return False
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                f"{GRAPH}/{graph_version}/me/messages",
                params={"access_token": token},
                json={"recipient": {"id": recipient_id},
                      "messaging_type": "RESPONSE",
                      "message": {"text": text}})
        return resp.status_code == 200
    except Exception:
        logger.exception("Messenger/IG 送出失敗 recipient=%s", recipient_id)
        return False
