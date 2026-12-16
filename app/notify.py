"""轉真人通知。

存在理由：機器人跟客戶說「已為您轉接真人客服」，如果沒有人收到通知，
那句話就是謊話，客戶會空等。工單寫進資料庫只是留底，通知才是履行承諾。

設計取捨：
  - 用標準函式庫的 smtplib 丟到執行緒跑，不引入 aiosmtplib（少一個相依）。
  - 寄信失敗**不可以**讓對話流程失敗——客戶已經拿到回覆了，
    寄信是我們內部的事，出錯記 log 並留在資料庫，不影響客戶。
  - 收件人可以每個品牌各自設定（tenants.settings.notify_email），
    沒設就用全域 HANDOFF_NOTIFY_TO。
"""
from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

from .config import settings

logger = logging.getLogger(__name__)


def _build_message(to: str, tenant_name: str, reason: str,
                   question: str, transcript: str) -> EmailMessage:
    reason_zh = {
        "high_risk": "高風險主題（退款／賠償／法律等）",
        "user_request": "客戶主動要求真人",
        "low_confidence": "知識庫找不到答案",
        "fabricated_citation": "模型引用了不存在的來源（已攔截）",
        "ungrounded": "回答未接地（沒有引用任何來源）",
        "self_low_confidence": "模型自評信心不足",
        "model_declined": "模型主動表示無法回答",
        "repeated_low_score": "客戶連續多輪問不到答案",
    }.get(reason, reason)

    # 2026-09-01：寄送被伺服器以 550 "classified as SPAM" 擋下。
    # 標頭階梯實測（一次只加一個標頭、內文固定為 "Hello."）結果：
    #   From/To/Subject                → 過
    #   ＋Date＋Message-ID             → 過
    #   ＋Reply-To                     → 550 SPAM
    #   ＋Auto-Submitted               → 550 SPAM
    #   Date＋Message-ID＋User-Agent   → 過（沒有 Reply-To）
    # 真兇是 Reply-To：它被設成收件人自己的地址，等於「寄給你、又叫你回覆給你自己」，
    # 這是釣魚信的典型特徵，主機的 ImunifyEmail 抓的就是這個。
    # 收件人本來就是客服自己的信箱，按「回覆」時 From 已經足夠，Reply-To 是多餘的。
    sender = settings.smtp_from or settings.smtp_user
    msg = EmailMessage()
    msg["Subject"] = f"客服通知：{tenant_name} 有顧客等待真人回覆（{question[:30]}）"
    msg["From"] = formataddr(("尋易客服系統", sender))
    msg["To"] = to
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1] if "@" in sender else None)
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(
        f"品牌：{tenant_name}\n"
        f"轉真人原因：{reason_zh}\n"
        f"客戶問題：{question}\n"
        f"\n"
        f"───────── 完整對話 ─────────\n"
        f"{transcript}\n"
        f"────────────────────────────\n"
        f"\n"
        f"此信由客服機器人自動發送。請直接聯繫客戶處理。\n"
    )
    return msg


def _send_sync(msg: EmailMessage) -> None:
    context = ssl.create_default_context()
    if settings.smtp_port == 465:
        with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port,
                              context=context, timeout=20) as s:
            s.login(settings.smtp_user, settings.smtp_pass)
            s.send_message(msg)
    else:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20) as s:
            s.starttls(context=context)
            s.login(settings.smtp_user, settings.smtp_pass)
            s.send_message(msg)


def _recipient_for(tenant) -> str:
    return (tenant.settings.get("notify_email") if tenant else None) or settings.handoff_notify_to


def _tenant_name(tenant) -> str:
    return tenant.name if tenant else "未知品牌"


def _tenant_slug(tenant) -> str:
    return tenant.slug if tenant else "?"


def _build_contact_completed_message(to: str, tenant_name: str, contact: str,
                                     transcript: str) -> EmailMessage:
    sender = settings.smtp_from or settings.smtp_user
    msg = EmailMessage()
    msg["Subject"] = f"可回電：{tenant_name} 顧客已留下聯絡方式"
    msg["From"] = formataddr(("尋易客服系統", sender))
    msg["To"] = to
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1] if "@" in sender else None)
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(
        f"品牌：{tenant_name}\n"
        f"狀態：顧客已留下聯絡方式，可回電／回信。\n\n"
        f"—— 聯絡資料 ——\n"
        f"{contact}\n\n"
        f"—— 工單完整內容 ——\n"
        f"{transcript}\n"
    )
    return msg


async def notify_handoff_contact_completed(tenant, contact: str, transcript: str) -> bool:
    """顧客留下電話/Email 的那一刻——整條轉真人鏈路最可行動的時刻。

    2026-09-03 之前這一刻是靜音的：建工單（只有問題）會寄信，
    顧客真的留下回電方式反而沒人知道。這封信的主旨開頭就是「可回電」。
    """
    to = _recipient_for(tenant)
    if not to:
        logger.warning("未設定聯絡完成通知收件人，工單只留在資料庫")
        return False
    if not settings.smtp_host or not settings.smtp_user:
        logger.warning("未設定 SMTP，聯絡完成通知無法寄出")
        return False
    msg = _build_contact_completed_message(to, _tenant_name(tenant), contact, transcript)
    try:
        await asyncio.to_thread(_send_sync, msg)
        logger.info("聯絡完成通知已寄出 -> %s（品牌 %s）", to, _tenant_slug(tenant))
        return True
    except Exception:
        logger.exception("聯絡完成通知寄送失敗 -> %s", to)
        return False


def _format_wait(minutes: int) -> str:
    hours, mins = divmod(max(0, minutes), 60)
    return f"{hours} 小時 {mins} 分" if hours else f"{mins} 分"


def _build_opening_summary_message(to: str, tenant_name: str, open_count: int,
                                   oldest_wait_minutes: int, rows: list[dict]) -> EmailMessage:
    sender = settings.smtp_from or settings.smtp_user
    msg = EmailMessage()
    msg["Subject"] = f"開工摘要：{tenant_name} 有 {open_count} 張未結工單"
    msg["From"] = formataddr(("尋易客服系統", sender))
    msg["To"] = to
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1] if "@" in sender else None)
    msg["Auto-Submitted"] = "auto-generated"
    lines = [
        f"品牌：{tenant_name}",
        f"未結工單數：{open_count}",
        f"最舊等待：{_format_wait(oldest_wait_minutes)}",
        "",
        "最近 12 小時新進：",
    ]
    if rows:
        for row in rows:
            created = row["created_at"]
            created_text = created.astimezone().strftime("%m-%d %H:%M") if hasattr(created, "astimezone") else str(created)
            contact = "有聯絡方式" if row["has_contact"] else "無聯絡方式"
            lines.append(f"- {created_text} / {row['summary']} / {contact}")
    else:
        lines.append("- 無")
    msg.set_content("\n".join(lines) + "\n")
    return msg


async def notify_opening_handoff_summary(tenant, *, open_count: int,
                                         oldest_wait_minutes: int,
                                         rows: list[dict]) -> bool:
    """開工那一刻把夜裡累積的工單遞到客服面前——每品牌每天最多一封。"""
    to = _recipient_for(tenant)
    if not to:
        logger.warning("未設定開工摘要收件人，略過品牌 %s", _tenant_slug(tenant))
        return False
    if not settings.smtp_host or not settings.smtp_user:
        logger.warning("未設定 SMTP，開工摘要無法寄出")
        return False
    msg = _build_opening_summary_message(
        to, _tenant_name(tenant), open_count, oldest_wait_minutes, rows)
    try:
        await asyncio.to_thread(_send_sync, msg)
        logger.info("開工摘要已寄出 -> %s（品牌 %s）", to, _tenant_slug(tenant))
        return True
    except Exception:
        logger.exception("開工摘要寄送失敗 -> %s", to)
        return False


async def notify_handoff(tenant, reason: str, question: str, transcript: str) -> bool:
    """寄出轉真人通知。回傳是否成功——失敗只記 log，絕不往上拋。"""
    to = _recipient_for(tenant)
    if not to:
        logger.warning("未設定轉真人通知收件人，工單只留在資料庫")
        return False
    if not settings.smtp_host or not settings.smtp_user:
        logger.warning("未設定 SMTP，轉真人通知無法寄出")
        return False

    msg = _build_message(to, tenant.name if tenant else "未知品牌",
                         reason, question, transcript)
    try:
        await asyncio.to_thread(_send_sync, msg)
        logger.info("轉真人通知已寄出 → %s（品牌 %s）", to,
                    tenant.slug if tenant else "?")
        return True
    except Exception:
        # 客戶已經收到回覆了，寄信失敗是我們內部的問題，不能影響對話
        logger.exception("轉真人通知寄送失敗 → %s", to)
        return False
