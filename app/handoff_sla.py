"""A 超時提醒：未結轉真人工單超過 SLA 時數，背景掃描「每張一次」提醒。

背景：日檢 judge_backlog 會算積壓，但那是每日彙總且業務 CRIT 不寄信（團隊 2026-09-18，
避免安靜的日子天天吵）。這裡補的是 helpdesk 標準的「單張工單越過 SLA 時升級提醒一次」——
per-ticket、不是每日彙總，所以不違反 9/18。

做法：找未結、建立超過 settings.sla_reminder_hours（預設 72）、且尚未提醒過的工單
（NOT EXISTS sla_reminded 事件），補一筆 sla_reminded 事件（工作台看得到＝冪等標記），
並在 settings.sla_reminder_email_enabled 開啟時寄一封提醒（團隊 2026-10-02：寄信可開關、預設關）。
寄信失敗只記 log、不回頭重試（已標記），不讓它弄掛掃描。
"""
from __future__ import annotations

import asyncio
import logging
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

from .config import settings
from .store import SLA_REMINDER_MARK

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_SEC = 1800  # 30 分鐘；超時是小時級的事，不需秒級
CODE_SLA_REMINDED = "HANDOFF_SLA_REMINDED"


def _build_email(recipient: str, h: dict) -> EmailMessage:
    sender = settings.smtp_from or settings.smtp_user
    msg = EmailMessage()
    msg["Subject"] = f"客服提醒：工單 #{h['handoff_id']} 已超時未接（約 {h['age_hours']:.0f} 小時）"
    msg["From"] = formataddr(("尋易客服系統", sender))
    msg["To"] = recipient
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1] if "@" in sender else None)
    msg["Auto-Submitted"] = "auto-generated"  # 不設 Reply-To（2026-09-01 防 spam 教訓）
    msg.set_content(
        f"工單 #{h['handoff_id']} 已超時未結約 {h['age_hours']:.0f} 小時。\n"
        f"客戶問題：{(h.get('question') or '')[:200]}\n"
        f"請至後台工作台儘快接手。\n"
    )
    return msg


def _send_email(recipient: str, h: dict) -> None:
    # 重用 notify 已驗證的寄法（465 SSL／否則 STARTTLS、cs-bot 自己的 SMTP）。
    from .notify import _send_sync
    _send_sync(_build_email(recipient, h))


async def sweep_once(store, *, hours: int | None = None, email_enabled: bool | None = None,
                     send_fn=None) -> int:
    """掃一輪：把超時未提醒的工單各標記一次 sla_reminded，寄信依開關。回標記了幾張。"""
    hours = settings.sla_reminder_hours if hours is None else hours
    email_enabled = settings.sla_reminder_email_enabled if email_enabled is None else email_enabled
    overdue = await store.find_overdue_unreminded_handoffs(hours)
    count = 0
    for h in overdue:
        # 先補冪等標記：寫成合法的 note kind（會顯示在工作台時間軸＝客服看得到），detail 帶
        # SLA_REMINDER_MARK 前綴；find_overdue 以 NOT EXISTS 此前綴排除，標了下輪就不再撈、不重複提醒。
        # 用 mark_sla_reminded（失敗會丟例外）而非 add_handoff_event（吞例外）：標記落庫成功才寄信/計數，
        # 失敗則本輪跳過、不寄、下輪自然重試——杜絕「標記沒寫進去卻寄了、下輪又寄一次」（Minor 1）。
        try:
            await store.mark_sla_reminded(
                h["handoff_id"],
                f"{SLA_REMINDER_MARK}：超時未結約 {h['age_hours']:.0f} 小時，請儘快接手")
        except Exception:
            logger.exception("%s 工單 #%s 超時標記落庫失敗，本輪跳過（不寄信、下輪重試）",
                             CODE_SLA_REMINDED, h["handoff_id"])
            continue
        if email_enabled:
            recipient = h.get("tenant_email") or settings.handoff_notify_to
            if recipient:
                try:
                    await asyncio.to_thread(send_fn or _send_email, recipient, h)
                except Exception:
                    logger.exception("%s 工單 #%s 超時提醒信寄送失敗（已標記、不重試）",
                                     CODE_SLA_REMINDED, h["handoff_id"])
        count += 1
    if count:
        logger.info("%s 標記 %d 張超時工單（寄信=%s）", CODE_SLA_REMINDED, count, email_enabled)
    return count


async def sla_reminder_loop(app, *, interval_seconds: int | None = None) -> None:
    """由 app/main.py lifespan 起。每 interval 秒掃一次。"""
    interval = settings.sla_reminder_interval_sec if interval_seconds is None else interval_seconds
    if interval <= 0:
        logger.warning("工單超時提醒未啟動（間隔設為 %s）：超時工單不會被提醒", interval)
        return
    logger.info("工單超時提醒啟動：每 %d 秒掃一次（SLA %d 小時、寄信=%s）",
                interval, settings.sla_reminder_hours, settings.sla_reminder_email_enabled)
    while True:
        try:
            await sweep_once(app.state.store)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("工單超時提醒這一輪失敗，下一輪自動重試")
        await asyncio.sleep(interval)
