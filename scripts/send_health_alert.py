"""健檢告警寄信：用 cs-bot 自己的 SMTP（已驗證可登入），不依賴跨專案 ~/.claude/send-mail.py。

背景：健檢告警原本呼叫 ~/.claude/scripts/send-mail.py，它讀的是別專案一份「同帳號但過期」
的密碼，實測 535 Incorrect authentication data（2026-10-01）。cs-bot 自己的 .env 有正確那組
（轉真人通知 app/notify.py 一直用它、實測 235 成功），所以健檢告警改用同一組、同一條寄法。

排程指令以 4 個位置參數呼叫（與原 send-mail.py 同簽名，install 腳本的 mail command 形狀不變）：
    send_health_alert.py <to> <subject> <body> <attachment>
寄法刻意複製 app/notify._send_sync：465 走 SMTP_SSL，其餘 STARTTLS；不加 Reply-To（2026-09-01
主機 ImunifyEmail 抓 Reply-To 當釣魚特徵的教訓）。
"""
from __future__ import annotations

import smtplib
import ssl
import sys
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path

# 讓腳本被排程器以 scripts/ 為 sys.path[0] 啟動時仍找得到 app 套件與 .env 載入邏輯。
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import settings  # noqa: E402  匯入即載入 D:/cs-bot/.env 的已驗證 SMTP


def _send_sync(msg: EmailMessage) -> None:
    # 與 app/notify._send_sync 同形：465=SSL、其餘=STARTTLS。故意不共用 import，
    # 避免把 app.notify 的匯入鏈拉進排程情境。
    context = ssl.create_default_context()
    if settings.smtp_port == 465:
        with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, context=context, timeout=20) as s:
            s.login(settings.smtp_user, settings.smtp_pass)
            s.send_message(msg)
    else:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20) as s:
            s.starttls(context=context)
            s.login(settings.smtp_user, settings.smtp_pass)
            s.send_message(msg)


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        sys.stderr.write("usage: send_health_alert.py <to> <subject> <body> [attachment]\n")
        return 2
    to, subject, body = argv[0], argv[1], argv[2]
    attachment = argv[3] if len(argv) > 3 else ""
    if not (settings.smtp_host and settings.smtp_user and settings.smtp_pass):
        sys.stderr.write("SMTP_NOT_CONFIGURED cs-bot .env 缺 SMTP_HOST/USER/PASS\n")
        return 3
    sender = settings.smtp_from or settings.smtp_user
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr(("尋易客服系統健檢", sender))
    msg["To"] = to
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1] if "@" in sender else None)
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(body)
    if attachment:
        p = Path(attachment)
        if p.exists():
            msg.add_attachment(p.read_bytes(), maintype="application", subtype="json", filename=p.name)
    _send_sync(msg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
