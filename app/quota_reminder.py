"""B 每月群發額度提醒：每租戶本月 push 送出達門檻（預設 80%）就提醒一次，**不擋送**。

團隊 2026-10-02：每月額度只要「提醒」就好、額度可調、寄信可開關。
做法（SRE 門檻告警慣例）：每租戶本月 push 累計 vs settings.monthly_push_quota（可調），
達 settings.quota_reminder_percent（預設 80%）即提醒；每租戶每月只提醒一次（tenants.settings
的 quota_reminded_month 標記冪等）；寄信依 settings.quota_reminder_email_enabled（預設關）。
不呼叫任何送出攔截——額度是軟上限、只示警。
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import logging
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

from .config import settings
from .service_hours import TAIPEI

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_SEC = 3600  # 1 小時；月額度是慢變量
CODE_QUOTA_REMINDED = "MONTHLY_QUOTA_REMINDED"


def _build_email(recipient: str, tenant_name: str, used: int, quota: int) -> EmailMessage:
    sender = settings.smtp_from or settings.smtp_user
    msg = EmailMessage()
    msg["Subject"] = f"額度提醒：{tenant_name} 本月群發已達 {used}/{quota} 則"
    msg["From"] = formataddr(("尋易客服系統", sender))
    msg["To"] = recipient
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1] if "@" in sender else None)
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(
        f"品牌：{tenant_name}\n"
        f"本月群發（push）已送出 {used} 則，額度 {quota} 則。\n"
        f"這是提醒、不是攔截——送出不受影響。若需調整額度請改設定 MONTHLY_PUSH_QUOTA。\n"
    )
    return msg


def _send_email(recipient: str, tenant_name: str, used: int, quota: int) -> None:
    from .notify import _send_sync
    _send_sync(_build_email(recipient, tenant_name, used, quota))


def _tenant_recipient(t) -> str:
    settings_dict = getattr(t, "settings", None) or {}
    return settings_dict.get("notify_email") or settings.handoff_notify_to


async def check_once(store, tenants, *, now: _dt.datetime | None = None, quota: int | None = None,
                     percent: int | None = None, email_enabled: bool | None = None, send_fn=None) -> int:
    """掃一輪：每租戶本月 push 達門檻且本月未提醒過就提醒一次。回提醒了幾個租戶。"""
    quota = settings.monthly_push_quota if quota is None else quota
    percent = settings.quota_reminder_percent if percent is None else percent
    email_enabled = settings.quota_reminder_email_enabled if email_enabled is None else email_enabled
    now = now or _dt.datetime.now(TAIPEI)
    month = now.strftime("%Y-%m")
    threshold = quota * percent / 100.0
    reminded = 0
    for t in tenants:
        tid = t.id
        used = await store.count_monthly_pushes(tid)
        if used < threshold:
            continue
        if await store.get_quota_reminded_month(tid) == month:
            continue  # 本月已提醒過，冪等
        await store.mark_quota_reminded(tid, month)
        tenant_name = getattr(t, "name", None) or getattr(t, "slug", None) or str(tid)
        logger.warning("%s 品牌 %s 本月 push %d/%d（門檻 %d%%）；寄信=%s",
                       CODE_QUOTA_REMINDED, tenant_name, used, quota, percent, email_enabled)
        if email_enabled:
            recipient = _tenant_recipient(t)
            if recipient:
                try:
                    await asyncio.to_thread(send_fn or _send_email, recipient, tenant_name, used, quota)
                except Exception:
                    logger.exception("%s 品牌 %s 額度提醒信寄送失敗（已標記本月、不重試）",
                                     CODE_QUOTA_REMINDED, tenant_name)
        reminded += 1
    return reminded


async def quota_reminder_loop(app, *, interval_seconds: int | None = None) -> None:
    """由 app/main.py lifespan 起。每 interval 秒掃一次全租戶。"""
    interval = settings.quota_reminder_interval_sec if interval_seconds is None else interval_seconds
    if interval <= 0:
        logger.warning("每月額度提醒未啟動（間隔設為 %s）", interval)
        return
    logger.info("每月額度提醒啟動：每 %d 秒掃一次（額度 %d、門檻 %d%%、寄信=%s）",
                interval, settings.monthly_push_quota, settings.quota_reminder_percent,
                settings.quota_reminder_email_enabled)
    while True:
        try:
            tenants = list(app.state.tenants.all())
            await check_once(app.state.store, tenants)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("每月額度提醒這一輪失敗，下一輪自動重試")
        await asyncio.sleep(interval)
