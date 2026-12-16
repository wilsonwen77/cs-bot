"""Email 通路：背景輪詢 IMAP 收未讀信 → 共用管線 → SMTP 回信（重用 notify._send_sync）。

與其他通路不同，Email 沒有 webhook，是 lifespan 背景迴圈每隔 interval 收一次 INBOX。
imaplib／smtplib 是同步的，包進 asyncio.to_thread 跑，不卡事件迴圈、不加新依賴。
一個信箱對應一個品牌（settings.email_tenant_slug）；憑證全放 .env；預設關閉（email_enabled）。
去重靠 IMAP 的 UNSEEN＋處理後標 \\Seen（best-effort）。
"""
from __future__ import annotations

import asyncio
import imaplib
import logging
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default as _default_policy
from email.utils import make_msgid, parseaddr

from ..channel_pipeline import run_inbound
from ..config import settings

logger = logging.getLogger(__name__)

CHANNEL = "email"


def _body_text(msg) -> str:
    """取純文字內文（偏好 text/plain；跳過附件）。用現代 email API，CTE／charset 自動解好。"""
    try:
        body = msg.get_body(preferencelist=("plain",))
        if body is not None:
            return (body.get_content() or "").strip()
    except Exception:
        logger.exception("Email 內文解析失敗")
    return ""


def _parse(raw: bytes) -> dict | None:
    # policy=default：標頭（Subject/From）自動從 RFC2047 解回 unicode，不會把 =?utf-8?b?..?= 餵給 AI。
    msg = message_from_bytes(raw, policy=_default_policy)
    sender = parseaddr(str(msg.get("From", "")))[1]
    if not sender:
        return None
    message_id = str(msg.get("Message-ID") or "").strip() or None
    return {"from": sender,
            "subject": str(msg.get("Subject") or "").strip(),
            "message_id": message_id,
            "body": _body_text(msg)}


def fetch_unseen(host: str, port: int, user: str, password: str, *, limit: int = 20) -> list[dict]:
    """同步 IMAP：收 INBOX 未讀信、解析，**不標已讀**。回 dict 清單（含 uid）。放進 to_thread 跑。

    用 UID（非序號）：標已讀在另一條連線、處理成功後才做（見 mark_seen／poll_once），
    UID 跨連線穩定、序號不穩。審查 M-A：先標已讀會讓處理/回信失敗的信永久靜音遺失。
    """
    out: list[dict] = []
    conn = imaplib.IMAP4_SSL(host, port)
    try:
        conn.login(user, password)
        conn.select("INBOX")
        typ, data = conn.uid("search", None, "UNSEEN")
        if typ != "OK" or not data or not data[0]:
            return out
        for uid in data[0].split()[:limit]:
            # 必須 BODY.PEEK[]：IMAP 的 RFC822/BODY[] 在「抓取當下」就隱性標 \Seen，
            # 那樣處理/回信失敗的信仍會永久靜音遺失（審查 M-A r2）。PEEK 不改旗標。
            typ, md = conn.uid("fetch", uid, "(BODY.PEEK[])")
            if typ != "OK" or not md or not isinstance(md[0], tuple):
                continue
            parsed = _parse(md[0][1])
            if parsed:
                parsed["uid"] = uid.decode() if isinstance(uid, bytes) else str(uid)
                out.append(parsed)
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    return out


def mark_seen(host: str, port: int, user: str, password: str, uids: list[str]) -> None:
    """同步 IMAP：把指定 UID 標已讀（處理＋回信都成功後才呼叫）。放進 to_thread 跑。"""
    if not uids:
        return
    conn = imaplib.IMAP4_SSL(host, port)
    try:
        conn.login(user, password)
        conn.select("INBOX")
        for uid in uids:
            conn.uid("store", uid, "+FLAGS", "\\Seen")
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def _build_reply(to: str, subject: str, body: str, in_reply_to) -> EmailMessage:
    sender = settings.smtp_from or settings.smtp_user
    m = EmailMessage()
    if subject and subject.lower().startswith("re:"):
        m["Subject"] = subject
    else:
        m["Subject"] = f"Re: {subject}" if subject else "Re: 您的來信"
    m["From"] = sender
    m["To"] = to
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
        m["References"] = in_reply_to
    m["Message-ID"] = make_msgid(domain=sender.split("@")[-1] if "@" in sender else None)
    m.set_content(body)
    return m


async def _reply(to: str, subject: str, body: str, in_reply_to) -> None:
    from ..notify import _send_sync
    await asyncio.to_thread(_send_sync, _build_reply(to, subject, body, in_reply_to))


async def poll_once(store, core, tenant, *, fetched: list[dict]) -> list[str]:
    """處理一批已收的信：每封跑管線＋回信。回「可標已讀的 UID 清單」。

    審查 M-A：只有處理＋回信都成功（或信本身空內容無可處理）才回報該 UID 去標已讀；
    中途失敗的**不**回報 → 不標已讀 → 下輪 UNSEEN 會再撈重試（重覆回信遠比靜音遺失可接受）。
    """
    seen_ok: list[str] = []
    for mail in fetched:
        uid = mail.get("uid")
        text = mail.get("body") or mail.get("subject")
        if not text:
            if uid:
                seen_ok.append(uid)  # 空內容無可回覆，但標已讀避免反覆撈同一封
            continue
        try:
            result = await run_inbound(store, core, tenant,
                                       channel=CHANNEL, external_user_id=mail["from"], text=text)
            await _reply(mail["from"], mail.get("subject", ""), result.reply_text, mail.get("message_id"))
            if uid:
                seen_ok.append(uid)
        except Exception:
            logger.exception("Email 進站處理失敗 from=%s（不標已讀、下輪重試）", mail.get("from"))
    return seen_ok


async def email_poll_loop(app, *, interval_seconds: int | None = None) -> None:
    """由 lifespan 起。未啟用或缺 IMAP 設定就不啟動（記 log）。"""
    interval = settings.email_poll_interval_sec if interval_seconds is None else interval_seconds
    if not settings.email_enabled or not settings.email_imap_host or not settings.email_imap_user:
        logger.info("Email 通路未啟用（enabled=%s、有 IMAP host=%s）：不收信",
                    settings.email_enabled, bool(settings.email_imap_host))
        return
    logger.info("Email 通路啟動：每 %d 秒收 INBOX（品牌 slug=%s）", interval, settings.email_tenant_slug)
    while True:
        try:
            tenant = app.state.tenants.by_slug(settings.email_tenant_slug)
            if tenant is None:
                logger.error("Email 對應品牌 slug=%s 不存在，本輪跳過", settings.email_tenant_slug)
            else:
                fetched = await asyncio.to_thread(
                    fetch_unseen, settings.email_imap_host, settings.email_imap_port,
                    settings.email_imap_user, settings.email_imap_pass)
                if fetched:
                    seen_ok = await poll_once(app.state.store, app.state.core, tenant, fetched=fetched)
                    if seen_ok:
                        # 只標「處理＋回信成功」的信為已讀；失敗的留 UNSEEN 下輪重試（M-A）。
                        await asyncio.to_thread(
                            mark_seen, settings.email_imap_host, settings.email_imap_port,
                            settings.email_imap_user, settings.email_imap_pass, seen_ok)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Email 收信這一輪失敗，下一輪自動重試")
        await asyncio.sleep(interval)
