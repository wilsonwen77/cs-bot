#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日健康檢查：跑一次就回答「系統現在健康嗎」。

八段線的最後一段是觀測。系統早就有 app/observability.py 的 SQL、用量台帳
與背景排程，但沒有任何東西會主動告訴人「現在健康嗎」——這支腳本補這一段。

設計原則：
  1. 唯讀。連線後立刻 `SET default_transaction_read_only = on`，
     這支腳本永遠不該改到任何一列資料。
     入口自測（訊號 B）送的請求也一樣：全部在應用程式的驗證關卡就被擋下，
     走不到會寫資料庫的程式——tests/test_daily_health_check.py 用「一寫就丟例外」的替身證明這件事。
  2. 不要因為單一檢查失敗就整支掛掉。每項查詢各自 try，查不到就標
     「無法確認」，其餘照跑完。半份報告遠勝於一個 traceback。
  3. 每個異常都要說「這代表什麼、該做什麼」。只給數字的報告沒人會看。

用法：
    python scripts/daily_health_check.py            人看的繁中報告
    python scripts/daily_health_check.py --json     給排程與告警用的 JSON

離開碼（排程據此判斷）：
    0 = 健康、1 = 有需要注意的事（含無法確認）、2 = 有嚴重問題
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import sys
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.service_hours import (  # noqa: E402
    PRESENCE_TTL_SECONDS,
    TAIPEI,
    is_human_service_open,
)
from app.taiwan_calendar import load_cache as load_taiwan_calendar_cache  # noqa: E402
# 缺口雜訊清單與後台共用同一份，避免兩邊各自演化又都自稱正確。
from app.admin import GAP_NOISE_REASONS  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------- 判定等級
OK = "ok"
WARN = "warn"
CRIT = "crit"
UNKNOWN = "unknown"

# 離開碼直接等於嚴重度，排程不需要再翻譯一次。
SEVERITY = {OK: 0, UNKNOWN: 1, WARN: 1, CRIT: 2}
LABEL = {OK: "正常", WARN: "要注意", CRIT: "嚴重", UNKNOWN: "無法確認"}

# 門檻集中在這裡，測試才能明確指到某一條線。
BACKLOG_WARN_COUNT = 10          # 未結案工單超過這個數量就該看一眼
BACKLOG_WARN_HOURS = 24          # 最久的一張等超過一天
BACKLOG_CRIT_HOURS = 72          # 等超過三天，等同於沒人在處理
CLAIM_RATE_WARN = 0.5            # 接手率低於一半代表流程沒被使用
ERROR_RATE_WARN = 0.05           # AI 呼叫失敗率 5%
ERROR_RATE_CRIT = 0.20           # 失敗率 20%，顧客會明顯感覺到
# 零流量（訊號 A）：看「最後一則顧客訊息之後，過了幾個**服務時數**」，不看現在幾點。
# 舊判準是「台北 ≥12 點且今天 0 段」，但排程 08:30 跑——09-02～09-18 的 17 份排程報告
# 一次都沒觸發過（2026-09-18 實查）；而且要求近 7 天 >0，入口壞超過一週警告就自己消失。
#
# 為什麼數服務時數而不是牆上時鐘（2026-09-18 正式庫唯讀統計，近 30 天顧客訊息之間的空檔）：
# 週末本來就會空 45.7h（09-12 週六 12:51→09-14 週一 10:33）、51.9h（08-22 週六→08-24 週一）。
# 牆鐘門檻要放過週末就得拉到 72h 以上，平日安靜兩整天也叫不出來；
# 數服務時數（app.service_hours：週一到五 09–18、午休與國定假日不算）時，週末是 0，
# 「一整個上班日沒有任何一則顧客訊息」＝ 8 服務時數，就是這條線。
# 以 08-20～09-18 每天 08:30 回放（_coord/traffic-signal/replay-signal-a.log）：會亮的是
# 08-20／08-21（08-14 之後六天沒人）、09-05～09-08（09-04 週五 04:15 之後整整一個上班日以上）、
# 09-18（09-16 12:33 之後，09-17 週四整天沒人）；兩個週末後的週一早上都不亮。舊判準這 30 天一次都沒亮。
QUIET_SERVICE_HOURS = 8.0
BASELINE_DAYS = 30               # 回看這麼多天找最後一則顧客訊息；找不到＝「近 30 天完全無訊息」
_SERVICE_STEP = timedelta(minutes=10)

# 訊號 A 只數「顧客形狀」的訊息（intent ut-traffic-customer-shape-20260918 §4r2；設計 _coord/test-traffic/design.md）。
# 2026-09-18 唯讀實測：近 60 天網頁對話 3,769 段裡，只有 7 段是現行聊天視窗產生的 session；
# 其餘是腳本（ut-skill-smoke-*、ut-repo-smoke-*、controller-s…、web-obs-* 冒用前綴……），
# 09-16 12:14–12:33 那批「最後的顧客」就是其中一支 smoke 腳本。不排除的話，任何一次自測都會把零流量蓋掉。
#   - 網頁：session 必須**完全**符合聊天視窗現行格式 'web-' + crypto.randomUUID()（web/widget.html）。
#     舊版 base36（08-24 以前）不列入：放寬就會讓無連字號的腳本 session 混進來；代價是沒有
#     crypto.randomUUID 的極舊瀏覽器不進訊號 A（只影響計時，不影響服務）。
#   - LINE：真的 LINE 帳號，但會員 kind='staff' 的內部人員不算（後台還沒人標 staff 前，這條不排除任何人）。
# 擋不住的（誠實列出）：用真的聊天視窗或 LINE 自測、用 uuid4 冒充 widget 的腳本——靠營運規則。
# message_diversity 反而**要看**全部流量（它就是抓腳本洗版的），所以不套這個條件。
CUSTOMER_WEB_SESSION_PATTERN = r"^web-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
CUSTOMER_STAFF_KIND = "staff"
# 用 NOT EXISTS 而不是 LEFT JOIN members：多個 LINE 官方帳號時同一個 userId 會有多列會員（sql/026），
# JOIN 會讓訊息數加倍；NOT EXISTS 則是「任一列標 staff 就整人排除，否則算一次」。
CUSTOMER_SHAPE_SQL = f"""(
    (c.channel = 'line' AND NOT EXISTS (
        SELECT 1 FROM members mb
         WHERE mb.tenant_id = c.tenant_id AND mb.channel = c.channel
           AND mb.external_user_id = c.external_user_id AND mb.kind = '{CUSTOMER_STAFF_KIND}'))
    OR (c.channel = 'web' AND c.external_user_id ~ '{CUSTOMER_WEB_SESSION_PATTERN}')
)"""


def is_customer_web_session(session_id: str) -> bool:
    """與 CUSTOMER_SHAPE_SQL 網頁那一條同一個樣式（同一個常數），給不連資料庫的檢查用。"""
    import re
    return re.fullmatch(CUSTOMER_WEB_SESSION_PATTERN, session_id or "") is not None


@dataclass
class Check:
    key: str
    title: str
    status: str
    detail: str          # 現況與這代表什麼
    advice: str = ""     # 該做什麼
    data: dict = field(default_factory=dict)


def _unknown(key: str, title: str, reason: str) -> Check:
    return Check(
        key=key, title=title, status=UNKNOWN,
        detail=f"查不到資料，無法確認（{reason}）。",
        advice="先確認資料庫連線，以及 sql/ 底下的遷移是否都套用過，再重跑一次。",
    )


# ---------------------------------------------------------------- 純判定
def judge_service(key: str, title: str, url: str, reachable: bool,
                  status_code: int | None, error: str | None) -> Check:
    if reachable and status_code == 200:
        return Check(key, title, OK, f"{url} 回應 200，服務活著。")
    if reachable:
        return Check(
            key, title, CRIT,
            f"{url} 回應 {status_code}，服務有起來但健康端點不正常。",
            "先用 curl 打同一個網址比對：兩邊都不是 200 就查 "
            "logs/ut-uvicorn-8000.err.log；只有這裡不是 200 通常是 Cloudflare 擋下來的。",
            {"status_code": status_code},
        )
    return Check(
        key, title, CRIT,
        f"{url} 連不上（{error}）。顧客現在很可能也進不來。",
        "確認 uvicorn 程序與 cloudflared 通道是否還在跑；"
        "本機用 bin/start-ut-cs-bot.ps1 重啟。",
        {"error": error},
    )


def judge_backlog(open_count: int, oldest_open_hours: float) -> Check:
    data = {"open": open_count, "oldest_open_hours": round(oldest_open_hours, 1)}
    if open_count == 0:
        return Check("handoff_backlog", "未結案轉真人工單", OK,
                     "目前沒有未結案的轉真人工單。", data=data)
    days = oldest_open_hours / 24.0
    detail = (f"有 {open_count} 張工單還沒結案，最久的一張已經等了 "
              f"{oldest_open_hours:.0f} 小時（約 {days:.1f} 天）。")
    if oldest_open_hours >= BACKLOG_CRIT_HOURS:
        return Check("handoff_backlog", "未結案轉真人工單", CRIT,
                     detail + " 這代表顧客提出的問題實際上沒有人在回。",
                     "到後台工作台把最舊的幾張逐一結案或回覆；"
                     "若這些是測試資料，請標記結案讓數字回到真實狀態。", data)
    if oldest_open_hours >= BACKLOG_WARN_HOURS or open_count >= BACKLOG_WARN_COUNT:
        return Check("handoff_backlog", "未結案轉真人工單", WARN,
                     detail + " 累積速度比消化速度快。",
                     "今天排一段時間清工單，別讓最舊的那張超過三天。", data)
    return Check("handoff_backlog", "未結案轉真人工單", OK, detail, data=data)


def judge_claim_rate(total: int, claimed: int) -> Check:
    if total == 0:
        return Check("handoff_claim_rate", "工單接手率", OK,
                     "還沒有任何轉真人工單，沒有接手率可以算。",
                     data={"total": 0, "claimed": 0, "rate": None})
    rate = claimed / total
    data = {"total": total, "claimed": claimed, "rate": round(rate, 3)}
    if claimed == 0:
        return Check(
            "handoff_claim_rate", "工單接手率", CRIT,
            f"{total} 張工單裡，被真人按下「接手」的有 0 張（接手率 0%）。"
            " 這代表接手這個功能上線至今從來沒有被使用過——"
            "要嘛客服不知道有這顆按鈕，要嘛按了沒有生效。",
            "先自己用客服帳號實際接手一張工單走完流程。"
            "若按了資料庫的 assigned_at 仍是空的，那是程式問題不是習慣問題。",
            data)
    if rate < CLAIM_RATE_WARN:
        return Check("handoff_claim_rate", "工單接手率", WARN,
                     f"{total} 張工單裡只有 {claimed} 張被接手（{rate:.0%}）。",
                     "一半以上的顧客沒有被指派到負責的人，確認排班與通知有沒有到位。",
                     data)
    return Check("handoff_claim_rate", "工單接手率", OK,
                 f"{total} 張工單中 {claimed} 張被接手（{rate:.0%}）。", data=data)


def judge_online_agents(online: int, busy: int, service_open: bool) -> Check:
    data = {"online": online, "busy": busy, "service_open": service_open}
    live = online + busy
    if not service_open:
        return Check("agents_online", "線上客服人數", OK,
                     f"現在不是人工服務時段（週一至週五 09:00–18:00），"
                     f"目前在線 {live} 人屬正常。", data=data)
    if live == 0:
        return Check("agents_online", "線上客服人數", WARN,
                     "現在是人工服務時段，但心跳還活著的客服是 0 人。"
                     " 顧客這時候要求轉真人會等不到人。",
                     "請客服登入後台保持工作台開著；心跳每 "
                     f"{PRESENCE_TTL_SECONDS} 秒更新一次，關掉頁面就會被視為離線。",
                     data)
    return Check("agents_online", "線上客服人數", OK,
                 f"人工服務時段中，目前 {online} 人在線、{busy} 人忙碌中。", data=data)


def judge_stale_presence(stale: int, total: int) -> Check:
    data = {"stale": stale, "total": total}
    if stale == 0:
        return Check("stale_presence", "陳舊在線紀錄", OK,
                     f"agent_presence 共 {total} 筆，沒有殘留的假在線紀錄。", data=data)
    return Check(
        "stale_presence", "陳舊在線紀錄", WARN,
        f"agent_presence 共 {total} 筆，其中 {stale} 筆狀態還寫著 online/busy，"
        f"但心跳早就超過 {PRESENCE_TTL_SECONDS} 秒沒更新了。"
        " 顧客端不會被誤導（service_status 已用 TTL 過濾），"
        "但這些殘骸會一直累積，也讓後台人數看起來比實際多。",
        "客服登出時要真的走登出流程；另外需要一個定期清理過期 presence 的動作，"
        "目前沒有任何排程在做這件事。",
        data)


QUIET_ACTIVE = "active"          # 最後一則之後還不到 QUIET_SERVICE_HOURS 個服務時數
QUIET_QUIET = "quiet"            # 已經超過
QUIET_SILENT = "silent"          # 近 BASELINE_DAYS 天一則都沒有


def service_hours_between(start: datetime, end: datetime, is_open=is_human_service_open) -> float:
    """start 到 end 之間有幾個小時是服務時間。以 10 分鐘為一格取樣（30 天也只有四千多格）。"""
    if end <= start:
        return 0.0
    minutes = 0
    t = start
    while t < end:
        if is_open(t):
            minutes += _SERVICE_STEP.total_seconds() / 60
        t += _SERVICE_STEP
    return minutes / 60.0


def quiet_state(last_customer_at: datetime | None, now: datetime,
                is_open=is_human_service_open) -> tuple[str, float | None]:
    """訊號 A：最後一則顧客訊息之後過了幾個服務時數；與現在幾點無關，08:30 也判得出來。"""
    if last_customer_at is None:
        return QUIET_SILENT, None
    service_hours = service_hours_between(last_customer_at, now, is_open)
    return (QUIET_QUIET if service_hours >= QUIET_SERVICE_HOURS else QUIET_ACTIVE), service_hours


def judge_traffic(conversations_today: int, customer_messages_today: int,
                  last_customer_at: datetime | None, customer_messages_baseline: int,
                  now: datetime, entry_checks: list[Check], is_open=is_human_service_open, *,
                  excluded_today: int = 0, excluded_baseline: int = 0) -> Check:
    """零流量合判：訊號 A（多久沒有顧客訊息）× 訊號 B（入口自測）。

    A 安靜＋B 全通 → 要注意：門是開的，可能真的沒人，也可能 LINE 那一端關了（我方看不到）。
    A 安靜＋B 有不通 → 嚴重：入口壞了，這很可能就是沒有對話的原因。
    A 有流量 → 正常（入口自測各自另列一行，不在這裡重複判）。

    這裡的「顧客訊息」只數顧客形狀（CUSTOMER_SHAPE_SQL）。被排除的則數一定寫進報告，
    排除不准是安靜的：看報告的人要知道「今天另外有 N 則腳本／自測，沒有算進來」。
    """
    state, service_hours = quiet_state(last_customer_at, now, is_open)
    wall_hours = (max((now - last_customer_at).total_seconds() / 3600.0, 0.0)
                  if last_customer_at else None)
    data = {
        "conversations_today": conversations_today,
        "customer_messages_today": customer_messages_today,
        "last_customer_at": last_customer_at.astimezone(TAIPEI).isoformat() if last_customer_at else None,
        "hours_since_last_customer_message": round(wall_hours, 1) if wall_hours is not None else None,
        "service_hours_since_last_customer_message": (round(service_hours, 1)
                                                      if service_hours is not None else None),
        f"customer_messages_{BASELINE_DAYS}d": customer_messages_baseline,
        "quiet_state": state,
        "quiet_service_hours_threshold": QUIET_SERVICE_HOURS,
        "excluded_messages_today": excluded_today,
        f"excluded_messages_{BASELINE_DAYS}d": excluded_baseline,
    }
    detail = f"今天（台北時間）有 {conversations_today} 段對話、{customer_messages_today} 則顧客訊息；"
    if state == QUIET_SILENT:
        detail += f"近 {BASELINE_DAYS} 天沒有任何一則顧客訊息。"
    else:
        detail += (f"最後一則顧客訊息在 {last_customer_at.astimezone(TAIPEI):%m-%d %H:%M}"
                   f"（{wall_hours:.0f} 小時前，其中服務時間 {service_hours:.1f} 小時），"
                   f"近 {BASELINE_DAYS} 天共 {customer_messages_baseline} 則。")
    detail += (f" 另有今天 {excluded_today} 則、近 {BASELINE_DAYS} 天 {excluded_baseline} 則"
               "不是顧客形狀（測試腳本、自測、舊格式的網頁 session、標為 staff 的內部 LINE），沒有算進來。")
    if state == QUIET_ACTIVE:
        return Check("traffic", "顧客流量與入口", OK, detail, data=data)

    failing = [c for c in entry_checks if c.status == CRIT]
    unsure = [c for c in entry_checks if c.status in (WARN, UNKNOWN)]
    data["entry_failing"] = [c.key for c in failing]
    data["entry_unsure"] = [c.key for c in unsure]
    quiet = (f"服務時間裡已經超過 {QUIET_SERVICE_HOURS:.0f} 小時（約一整個上班日）沒有任何顧客訊息。"
             if state == QUIET_QUIET
             else "整整一個月沒有訊息，不是正常的淡季。")
    if failing:
        return Check("traffic", "顧客流量與入口", CRIT,
                     detail + " " + quiet + " 入口自測有不通的："
                     + "、".join(c.title for c in failing) + "——這很可能就是沒有對話的原因。",
                     "先看底下入口自測那幾行寫的是哪一段不通，照那一行的建議處理。",
                     data)
    if unsure or not entry_checks:
        return Check("traffic", "顧客流量與入口", WARN,
                     detail + " " + quiet + " 入口自測沒辦法完整確認"
                     + ("（" + "、".join(c.title for c in unsure) + "）" if unsure else "（沒有執行）")
                     + "，所以分不出是沒人傳還是入口壞了。",
                     "實際打開聊天視窗或從 LINE 傳一句話，確認有收到回覆。",
                     data)
    return Check("traffic", "顧客流量與入口", WARN,
                 detail + " " + quiet + " 入口自測全部通過：門是開的。"
                 "比較可能是真的沒人傳，也可能是 LINE 那一端被關掉或改了網址（我方看不到）。",
                 "到 LINE Official Account Manager 確認 webhook 網址與「使用 webhook」開關；"
                 "並實際從 LINE 傳一句話看有沒有回覆。",
                 data)


# ---------------------------------------------------------------- 入口自測（訊號 B）
# 全部是「不寫任何資料」的請求：在應用程式的驗證關卡就被擋下，還沒走到會寫資料庫的程式。
# 每一個都要**狀態碼與內容標記一起比**——Cloudflare 擋下來也是 403，只看狀態碼會把
# 「被擋在門外」誤判成「門鎖正常」。
# 禁止改成「合法內容配假品牌」打 /api/chat：那條路今天不寫資料只是因為程式順序剛好如此，
# 而且寫資料的自測會蓋掉它要監測的東西（2026-09-18 13:35 一次寫入的自測，讓 15:04 的
# 報告把整整兩天的零流量判成正常）。
ENTRY_USER_AGENT = "Mozilla/5.0 (compatible; ut-cs-bot-entry-probe/1.0)"
ENTRY_INVALID_SIGNATURE = "ut-cs-bot-entry-probe-deliberately-invalid-signature"
LINE_SIGNATURE_REJECTED = "signature verification failed"
WIDGET_MARKER = "csbot-minimize"
EMBED_MARKER = "__csbotEmbedLoaded"
ENTRY_PROBE_KEYS = ("entry_tunnel", "entry_line_webhook", "entry_web_chat", "entry_widget", "entry_embed_js")


def entry_probe_requests(line_destination: str | None, tenant_slug: str | None,
                         nonce: str | None = None) -> list[dict]:
    """五個入口探針的原樣請求。測試用同一份去打 app，證明它們真的不寫資料。

    nonce：GET 探針的網址帶一個每次不同的 probe= 參數，加上 no-cache 標頭。
    Cloudflare 預設以完整網址當快取鍵——不帶的話，邊緣快取的舊回應（例如重啟中
    /health/tunnel 的 tenants_loaded 還是舊值、或舊版 embed.js）會讓探針空綠（Grok 審查 Minor 3）。"""
    json_headers = {"Content-Type": "application/json"}
    fresh = {"Cache-Control": "no-cache", "Pragma": "no-cache"}

    def get(path: str) -> str:
        if not nonce:
            return path
        return f"{path}{'&' if '?' in path else '?'}probe={nonce}"

    return [
        {"key": "entry_tunnel", "title": "入口自測：應用程式啟動完成",
         "method": "GET", "path": get("/health/tunnel"), "body": None, "headers": fresh},
        {"key": "entry_line_webhook", "title": "入口自測：LINE 收訊入口",
         "method": "POST", "path": "/webhook/line",
         "body": (json.dumps({"destination": line_destination, "events": []}).encode("utf-8")
                  if line_destination else None),
         "headers": {**json_headers, "X-Line-Signature": ENTRY_INVALID_SIGNATURE},
         "skip_reason": None if line_destination else "資料庫裡找不到任何啟用中的 LINE 通道 destination"},
        {"key": "entry_web_chat", "title": "入口自測：網頁聊天入口",
         "method": "POST", "path": "/api/chat", "body": b"{}", "headers": json_headers},
        {"key": "entry_widget", "title": "入口自測：聊天視窗頁面",
         "method": "GET", "path": get("/widget" + (f"?tenant={tenant_slug}" if tenant_slug else "")),
         "body": None, "headers": fresh},
        {"key": "entry_embed_js", "title": "入口自測：網站嵌入腳本",
         "method": "GET", "path": get("/embed.js"), "body": None, "headers": fresh},
    ]


def entry_verdict(key: str, raw: dict) -> tuple[str, str]:
    """單一探針、單一目標的判定。raw＝{reachable, status_code, body, error}。回（等級, 一句話）。"""
    if raw.get("skipped"):
        return UNKNOWN, f"沒有執行：{raw['skipped']}"
    if not raw.get("reachable"):
        return CRIT, f"連不上（{raw.get('error')}）"
    code = raw.get("status_code")
    body = raw.get("body") or ""
    parsed = None
    try:
        parsed = json.loads(body)
    except ValueError:
        pass
    if code in (404, 405):
        return CRIT, f"回 {code}：這個入口的路由不見了"
    if key == "entry_tunnel":
        loaded = parsed.get("tenants_loaded") if isinstance(parsed, dict) else None
        if code == 200 and isinstance(loaded, int) and loaded > 0:
            return OK, f"回 200，已載入 {loaded} 個品牌"
        if code == 200:
            return CRIT, "回 200 但品牌註冊表是空的：應用程式沒有啟動完成"
        return CRIT, f"回 {code}，不是預期的 200"
    if key == "entry_line_webhook":
        detail = parsed.get("detail") if isinstance(parsed, dict) else None
        if code == 403 and detail == LINE_SIGNATURE_REJECTED:
            return OK, "回 403 且是驗簽拒絕：路由在、品牌的 LINE 設定有載入、驗簽會擋假簽章"
        if code == 200:
            return CRIT, "回 200：沒有正確簽章的請求竟然被收下——驗簽失效，這是安全問題"
        if code == 403 and detail == "unknown destination":
            return CRIT, "回 403 unknown destination：這個品牌的 LINE 設定沒有載入"
        if code == 400:
            return UNKNOWN, "回 400：探針自己送的內容沒被當成 JSON，探針要修，不代表入口壞"
        if code == 403:
            return CRIT, "回 403 但不是我方的驗簽訊息：很可能被 Cloudflare 擋下，LINE 也會被擋"
        return CRIT, f"回 {code}，不是預期的 403 驗簽拒絕"
    if key == "entry_web_chat":
        if code == 422 and isinstance(parsed, dict):
            fields = {str((item.get("loc") or [None])[-1]) for item in parsed.get("detail") or []
                      if isinstance(item, dict)}
            if {"session_id", "message"} <= fields:
                return OK, "回 422 且指出缺 session_id、message：路由與請求格式檢查都在"
            return WARN, f"回 422 但缺欄清單變了（{sorted(fields)}）：請求格式改過，探針要跟著更新"
        if code == 200:
            return CRIT, "回 200：空的請求竟然被接受"
        return CRIT, f"回 {code}，不是預期的 422"
    marker = WIDGET_MARKER if key == "entry_widget" else EMBED_MARKER
    if code == 200 and marker in body:
        return OK, "回 200 且內容是我們的檔案"
    if code == 200:
        return CRIT, f"回 200 但內容裡找不到「{marker}」：送出去的不是我們的檔案（可能被快取或頁面替換）"
    return CRIT, f"回 {code}，不是預期的 200"


def judge_entry_probe(key: str, title: str, results: dict[str, dict]) -> Check:
    """同一個探針打每個目標（本機、公開網址）；最壞的那個決定等級。"""
    order = [OK, UNKNOWN, WARN, CRIT]
    verdicts = {target: entry_verdict(key, raw) for target, raw in results.items()}
    data = {target: {"status": status, "status_code": results[target].get("status_code")}
            for target, (status, _text) in verdicts.items()}
    if not verdicts:
        return Check(key, title, UNKNOWN, "沒有任何目標可以測。", data=data)
    status = max((s for s, _t in verdicts.values()), key=order.index)
    detail = "；".join(f"{target}：{text}" for target, (_s, text) in verdicts.items())
    advice = ""
    if status == CRIT:
        local_ok = verdicts.get("本機", (OK, ""))[0] == OK
        advice = ("只有公開網址不通：查 Cloudflare 規則與 cloudflared 通道。" if local_ok and len(verdicts) > 1
                  else "本機就不通：查 logs/ut-uvicorn-8000.err.log 與最近一次部署。")
    return Check(key, title, status, detail, advice, data)


def judge_message_diversity(top_text: str, top_count: int, total: int) -> Check:
    """同一句話灌爆流量＝有機器在打顧客端點。

    2026-08-26 到 09-01，隧道守門狗每分鐘打一次顧客聊天端點來證明隧道還活著，
    每打一次就生一段對話。累積下來「選單」這兩個字重複了 8,723 次，
    佔全部顧客訊息的 84%，全庫 12,835 段對話裡有 9,382 段是它產生的。
    後果不是佔空間，是**所有統計都失真**——今日對話量、轉真人比例、
    知識缺口排行，每一個數字都被稀釋到看不出真相。而且沒有任何地方會叫。

    守門狗已改成打 /health/tunnel（commit 28b6db4）。這條檢查不是為了那支腳本，
    是為了下一支：任何人再把監控指向顧客端點，隔天就會在報告上看到。
    門檻取 40%：真實客服流量裡最常見的問法（「請轉人工」「產品」）
    在清乾淨後也只佔個位數百分比，40% 不可能是人打出來的。
    """
    share = (top_count / total * 100) if total else 0.0
    data = {"top_text": top_text[:40], "top_count": top_count,
            "total": total, "share_pct": round(share, 1)}
    if total < 50:
        return Check("message_diversity", "訊息多樣性", OK,
                     f"今天只有 {total} 則打進顧客端點的訊息（不分真人或腳本），樣本太少不做判斷。", data=data)
    # 這裡的「訊息」是全部流量（all_messages_today），刻意和訊號 A 的「顧客訊息」（只數顧客形狀）用不同的詞：
    # 洗版當天兩行數字會差很多（例如 2 對 200），用同一個詞會讓人以為其中一個算錯。
    if share >= 40:
        return Check("message_diversity", "訊息多樣性", CRIT,
                     f"「{top_text[:20]}」這一句佔了今天打進顧客端點的訊息的 {share:.0f}%"
                     f"（{top_count}/{total} 則）。這個比例不是人打得出來的，"
                     f"幾乎確定有監控或測試腳本正在打顧客聊天端點。",
                     "找出打這句話的來源，把它改成打 /health/tunnel；"
                     "健康檢查不該產生對話紀錄。舊資料要清掉，否則統計會一直失真。",
                     data)
    if share >= 20:
        return Check("message_diversity", "訊息多樣性", WARN,
                     f"「{top_text[:20]}」佔今天打進顧客端點的訊息的 {share:.0f}%"
                     f"（{top_count}/{total} 則），比一般分布集中。",
                     "確認是活動導流還是有腳本在打。", data)
    return Check("message_diversity", "訊息多樣性", OK,
                 f"最常見的一句佔 {share:.0f}%，分布正常。", data=data)


def judge_provider_errors(total: int, failed: int, stuck_pending: int) -> Check:
    data = {"total_24h": total, "failed_24h": failed, "stuck_pending": stuck_pending}
    if total == 0:
        return Check("provider_errors", "近 24 小時 AI 呼叫", OK,
                     "近 24 小時沒有 AI 呼叫紀錄，沒有錯誤可看。", data=data)
    rate = failed / total
    data["failure_rate"] = round(rate, 3)
    detail = f"近 24 小時 {total} 次 AI 呼叫，失敗 {failed} 次（{rate:.1%}）。"
    if stuck_pending:
        detail += f" 另有 {stuck_pending} 筆超過一小時仍停在 pending。"
    if rate >= ERROR_RATE_CRIT:
        return Check("provider_errors", "近 24 小時 AI 呼叫", CRIT,
                     detail + " 這個比例顧客一定感覺得到，五次裡有一次答不出來。",
                     "查 provider_usage_events 的 error_code 分佈；"
                     "timeout/rate_limit 是額度或網路，auth 是金鑰過期。", data)
    if rate >= ERROR_RATE_WARN or stuck_pending:
        return Check("provider_errors", "近 24 小時 AI 呼叫", WARN,
                     detail,
                     "看一下 error_code 集中在哪一種；停在 pending 的通常是程序中途被砍。",
                     data)
    return Check("provider_errors", "近 24 小時 AI 呼叫", OK, detail, data=data)


def judge_member_core(members_total: int, events_24h: int, writable: bool,
                      error: str = "") -> Check:
    """會員地基是否還活著。

    Codex 2026-09-04 審查 C3：members 的寫入掛在顧客訊息的旁路上，
    失敗一律吞掉只留 warning——那是為了不讓統計擋住顧客回覆，取捨是對的。
    但代價是「遷移沒套、表被改壞、權限掉了」會安靜到沒人發現，
    而會員資料是補不回來的：今天沒記下的來源與封鎖，明天問誰都問不到。
    所以熱路徑照樣降級，這裡負責大聲喊。

    查的是「寫得進去嗎」而不只是「表在不在」：一張存在但沒有寫入權限的表，
    對這條旁路來說跟不存在一模一樣。
    """
    data = {"members": members_total, "events_24h": events_24h, "writable": writable}
    if not writable:
        return Check("member_core", "會員資料地基", CRIT,
                     f"members 表無法寫入（{error or '原因不明'}）。"
                     "顧客照常收得到回覆，但從現在起每一位新好友的來源、"
                     "封鎖與互動紀錄都在靜靜遺失——這些事後補不回來。",
                     "先確認 sql/022 與 sql/023 都套用過，再檢查資料庫使用者對 "
                     "members／member_events 的寫入權限。", data)
    if members_total == 0:
        return Check("member_core", "會員資料地基", WARN,
                     "會員表可以寫，但一筆會員都沒有。",
                     "若系統剛上線這是正常的；若已經有對話進來，"
                     "代表 store 的接線掉了，查 get_or_create_conversation。", data)
    return Check("member_core", "會員資料地基", OK,
                 f"會員表可寫，目前 {members_total} 位會員、"
                 f"近 24 小時 {events_24h} 筆互動事件。", data=data)


def judge_gap_metric(raw: int, focus: int, noise: int, leak: int) -> Check:
    """缺口量表的測謊：raw ＝ focus ＋ 雜訊，且 focus 內不得有雜訊滲漏。

    2026-09-03 這張表說過一次謊——「474 條知識缺口」裡第一名其實是照設計
    轉接的「請轉人工」。降噪修好之後，這裡每天問它同一個問題：
    你的帳還平嗎（scripts/sample_gap_metric.py 是同一組查詢的手動版）。
    """
    data = {"raw": raw, "focus": focus, "noise": noise, "leak": leak}
    if raw != focus + noise or leak:
        return Check("gap_metric", "知識缺口量表", CRIT,
                     f"缺口量表對不上帳：raw {raw} ≠ focus {focus} ＋ 雜訊 {noise}"
                     f"（focus 內滲漏 {leak} 筆）。後台看到的缺口數字現在不可信。",
                     "比對 app/admin.py 的 GAP_NOISE_REASONS 與 /admin/gaps 的 WHERE 條件；"
                     "兩邊必須用同一份清單。", data)
    return Check("gap_metric", "知識缺口量表", OK,
                 f"缺口量表帳平：raw {raw} ＝ 真缺口 {focus} ＋ 轉接雜訊 {noise}，無滲漏。",
                 data=data)


def judge_llm_error_handoffs(count_24h: int) -> Check:
    """llm_error 轉真人哨兵。

    2026-08-25 曾單日爆 48 筆（DeepSeek 事故），之後歸零。體檢裁定不立案、
    只留哨兵（docs/SYSTEM-HEALTH-CHECK-20260903.md §六⑤）：再爆就要當天知道，
    而不是像上次一樣一週後在缺口解剖裡才看見。
    """
    data = {"llm_error_24h": count_24h}
    if count_24h == 0:
        return Check("llm_error_handoffs", "LLM 事故轉真人", OK,
                     "近 24 小時沒有因 LLM 錯誤而轉真人的對話。", data=data)
    if count_24h <= 5:
        return Check("llm_error_handoffs", "LLM 事故轉真人", WARN,
                     f"近 24 小時有 {count_24h} 次對話因 LLM 錯誤轉真人。",
                     "偶發可先觀察；連兩天出現就查 provider_usage_events 的 error_code。",
                     data)
    return Check("llm_error_handoffs", "LLM 事故轉真人", CRIT,
                 f"近 24 小時有 {count_24h} 次對話因 LLM 錯誤轉真人——"
                 "上次這個數字破五就是 8/25 的 48 筆事故。",
                 "查雲端 LLM 帳戶額度與金鑰；顧客此刻正被整批轉真人。",
                 data)


def judge_jobs(active: int, blocked: int, stalled: int, failed_24h: int) -> Check:
    data = {"active": active, "blocked_manual": blocked,
            "stalled": stalled, "failed_24h": failed_24h}
    detail = f"背景匯入／發布工作：進行中 {active}、近 24 小時失敗 {failed_24h}。"
    if blocked or stalled:
        return Check("background_jobs", "背景工作", WARN,
                     detail + f" 其中 {blocked} 個等待人工處理、{stalled} 個租約已過期卡住。",
                     "到後台背景工作頁把 blocked_manual 的處理掉；"
                     "租約過期的會由 recover_expired 回收，若一直不動代表 worker 沒在跑。",
                     data)
    return Check("background_jobs", "背景工作", OK, detail, data=data)


def judge_calendar_cache(cache: dict[int, dict[str, str]], now: datetime) -> Check:
    local_now = now.astimezone(TAIPEI)
    current_year = local_now.year
    next_year = current_year + 1
    has_current_year = bool(cache.get(current_year))
    has_next_year = bool(cache.get(next_year))
    year_end_escalation = local_now.month >= 10
    data = {
        "current_year": current_year,
        "next_year": next_year,
        "has_current_year": has_current_year,
        "has_next_year": has_next_year,
        "year_end_escalation": year_end_escalation,
    }

    if has_current_year and has_next_year:
        return Check(
            "taiwan_calendar_cache", "行政院行事曆快取", OK,
            f"{current_year} 與 {next_year} 年的國定假日資料都已存在。",
            data=data,
        )

    if not has_current_year:
        missing = f"{current_year} 年"
        if not has_next_year:
            missing += f"、{next_year} 年"
        return Check(
            "taiwan_calendar_cache", "行政院行事曆快取", CRIT,
            f"缺少 {missing} 的國定假日快取；客服上班時間可能把國定假日誤判成照常上班。",
            "確認 annual_sync_loop 是否有啟動，並手動補齊 data/taiwan-holidays.json 後重跑健康檢查。",
            data,
        )

    # 10–12 月距離跨年只剩三個月內；若次年資料仍缺，排班誠實性很快會進入實際風險期。
    status = CRIT if year_end_escalation else WARN
    return Check(
        "taiwan_calendar_cache", "行政院行事曆快取", status,
        f"缺少 {next_year} 年的國定假日快取；跨年後客服上班時間可能把國定假日誤判成照常上班。",
        "確認 annual_sync_loop 是否有在背景續期；若已進入 10–12 月，請不要等自動排程，直接補齊次年行事曆。",
        data,
    )


# ---------------------------------------------------------------- 組裝
def build_checks(*, now: datetime, services: list[dict], db: dict,
                 calendar_cache: dict[int, dict[str, str]] | None = None,
                 entry: dict[str, dict[str, dict]] | None = None) -> list[Check]:
    """把原始數字組成報告。純函式，測試不需要資料庫也不需要網路。"""
    checks = [judge_service(s["key"], s["title"], s["url"], s["reachable"],
                            s.get("status_code"), s.get("error"))
              for s in services]

    if db.get("connected"):
        checks.append(Check("database", "資料庫連線", OK,
                            "以唯讀交易連上資料庫成功。"))
    else:
        checks.append(Check(
            "database", "資料庫連線", CRIT,
            f"連不上資料庫（{db.get('error')}）。所有營運數字都無法確認。",
            "確認 PostgreSQL 服務與 .env 的 DATABASE_URL；連不上時機器人也答不了任何問題。",
            {"error": db.get("error")}))

    if calendar_cache is None:
        calendar_cache = load_taiwan_calendar_cache()
    checks.append(judge_calendar_cache(calendar_cache, now))

    def row(key: str):
        value = db.get(key)
        if isinstance(value, dict) and "error" not in value:
            return value, None
        reason = (value or {}).get("error") if isinstance(value, dict) else None
        return None, reason or db.get("error") or "查詢未執行"

    handoffs, err = row("handoffs")
    if handoffs:
        checks.append(judge_backlog(handoffs["open_count"], handoffs["oldest_open_hours"]))
        checks.append(judge_claim_rate(handoffs["total"], handoffs["claimed"]))
    else:
        checks.append(_unknown("handoff_backlog", "未結案轉真人工單", err))
        checks.append(_unknown("handoff_claim_rate", "工單接手率", err))

    presence, err = row("presence")
    if presence:
        checks.append(judge_online_agents(presence["online"], presence["busy"],
                                          is_human_service_open(now)))
        checks.append(judge_stale_presence(presence["stale"], presence["total"]))
    else:
        checks.append(_unknown("agents_online", "線上客服人數", err))
        checks.append(_unknown("stale_presence", "陳舊在線紀錄", err))

    # 入口自測：每一個探針一定產出一行。沒跑（--skip-http、蒐集時出錯）也要有一行「無法確認」，
    # 不能整行消失——少跑一項不可以長得跟全部通過一樣。
    titles = {r["key"]: r["title"] for r in entry_probe_requests("-", "-")}
    entry_checks = []
    for key in ENTRY_PROBE_KEYS:
        results = (entry or {}).get(key)
        if not results:
            entry_checks.append(Check(key, titles[key], UNKNOWN,
                                      "入口自測沒有執行，這一項無法確認。",
                                      "確認健檢不是用 --skip-http 跑的；看報告產生時有沒有錯誤訊息。"))
        else:
            entry_checks.append(judge_entry_probe(key, titles[key], results))

    traffic, err = row("traffic")
    if traffic:
        checks.append(judge_traffic(traffic["conversations_today"],
                                    traffic["customer_messages_today"],
                                    traffic.get("last_customer_at"),
                                    traffic.get("customer_messages_baseline") or 0,
                                    now, entry_checks,
                                    excluded_today=traffic["all_messages_today"] - traffic["customer_messages_today"],
                                    excluded_baseline=(traffic["all_messages_baseline"]
                                                       - (traffic.get("customer_messages_baseline") or 0))))
        # 分母是全部流量，不是顧客形狀：這條要抓的正是被訊號 A 排除掉的那些腳本。
        checks.append(judge_message_diversity(
            traffic.get("top_message") or "",
            traffic.get("top_message_count") or 0,
            traffic["all_messages_today"]))
    else:
        checks.append(_unknown("traffic", "顧客流量與入口", err))
        checks.append(_unknown("message_diversity", "訊息多樣性", err))
    checks.extend(entry_checks)

    provider, err = row("provider")
    if provider:
        checks.append(judge_provider_errors(provider["total"], provider["failed"],
                                            provider["stuck_pending"]))
    else:
        checks.append(_unknown("provider_errors", "近 24 小時 AI 呼叫", err))

    member, err = row("member_core")
    if member:
        checks.append(judge_member_core(member["members_total"], member["events_24h"],
                                        writable=bool(db.get("member_core_writable")),
                                        error=str(db.get("member_core_write_error") or "")))
    else:
        checks.append(_unknown("member_core", "會員資料地基", err))

    gap, err = row("gap_metric")
    if gap:
        checks.append(judge_gap_metric(gap["raw"], gap["focus"], gap["noise"], gap["leak"]))
    else:
        checks.append(_unknown("gap_metric", "知識缺口量表", err))

    llm_errors, err = row("llm_errors")
    if llm_errors:
        checks.append(judge_llm_error_handoffs(llm_errors["count_24h"]))
    else:
        checks.append(_unknown("llm_error_handoffs", "LLM 事故轉真人", err))

    jobs, err = row("jobs")
    if jobs:
        checks.append(judge_jobs(jobs["active"], jobs["blocked"],
                                 jobs["stalled"], jobs["failed_24h"]))
    elif err and "background_provider_jobs" in err and "does not exist" in err:
        # 背景匯入功能 2026-09-01 由 團隊 拍板封存（保留、不接上、不套 migration），
        # 資料表不存在是「決策的結果」不是故障。天天對它報「無法確認」＝假訊號
        # 淹沒真問題（docs/ARCHIVED-BACKGROUND-IMPORT-20260901.md；2026-09-03 修）。
        # 只認「查無此表」這一種錯誤；連線失敗、權限錯誤等仍然走無法確認。
        checks.append(Check(
            "background_jobs", "背景工作", OK,
            "背景匯入功能已封存（2026-09-01 團隊 拍板保留不接上），"
            "資料表不存在屬預期，不是故障。",
            "若日後決定啟用：先套 sql/013 migration，本檢查會自動恢復實測。"))
    else:
        checks.append(_unknown("background_jobs", "背景工作", err))

    return checks


def overall_status(checks: list[Check]) -> str:
    # unknown 與 warn 同樣是離開碼 1，但總結字樣取 warn，因為它比較有訊息量。
    order = [OK, UNKNOWN, WARN, CRIT]
    return max((c.status for c in checks), key=order.index, default=OK)


def exit_code(checks: list[Check]) -> int:
    return max((SEVERITY[c.status] for c in checks), default=0)


def to_payload(checks: list[Check], now: datetime) -> dict:
    counts = {status: 0 for status in (OK, WARN, CRIT, UNKNOWN)}
    for check in checks:
        counts[check.status] += 1
    return {
        "generated_at": now.astimezone(TAIPEI).isoformat(),
        "overall": {
            "status": overall_status(checks),
            "exit_code": exit_code(checks),
            "counts": counts,
        },
        "checks": [asdict(c) for c in checks],
    }


def render_text(payload: dict) -> str:
    overall = payload["overall"]
    counts = overall["counts"]
    lines = [
        "UT／尋易 客服系統健康檢查",
        f"檢查時間：{payload['generated_at']}（台北）",
        f"總結：{LABEL[overall['status']]}"
        f"（嚴重 {counts[CRIT]}、要注意 {counts[WARN]}、"
        f"無法確認 {counts[UNKNOWN]}、正常 {counts[OK]}），離開碼 {overall['exit_code']}",
        "",
    ]
    for check in payload["checks"]:
        lines.append(f"[{LABEL[check['status']]}] {check['title']}")
        lines.append(f"  現況：{check['detail']}")
        if check["advice"]:
            lines.append(f"  該做：{check['advice']}")
        lines.append("")
    lines.append("離開碼：0 = 健康、1 = 有需要注意的事、2 = 有嚴重問題")
    return "\n".join(lines)


# ---------------------------------------------------------------- 蒐集
def probe_http(url: str, timeout: float) -> dict:
    # 帶一般瀏覽器 User-Agent：Cloudflare 會把 Python-urllib 當機器人擋成 403，
    # 那會讓監測腳本自己製造出一個不存在的故障。
    request = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; ut-cs-bot-health-check/1.0)",
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return {"reachable": True, "status_code": resp.status}
    except urllib.error.HTTPError as exc:
        return {"reachable": True, "status_code": exc.code}
    except Exception as exc:  # 連不上／逾時／TLS 都算打不到
        return {"reachable": False, "error": f"{type(exc).__name__}: {exc}"}


# 內容要讀夠長：第一版只讀 4 KB，而 widget.html 的標記在第 6,498 位元組——
# 2026-09-18 隔離實跑時，本機與公開網址的聊天視窗都被誤判成「不是我們的檔案」。
ENTRY_BODY_LIMIT = 256 * 1024


def probe_entry(base: str, req: dict, timeout: float) -> dict:
    """送一個入口探針的原樣請求，連同回應內容（前 ENTRY_BODY_LIMIT 位元組）一起回來——判定要比內容，不只比狀態碼。"""
    if req.get("skip_reason"):
        return {"skipped": req["skip_reason"]}
    request = urllib.request.Request(base + req["path"], data=req["body"], method=req["method"],
                                     headers={"User-Agent": ENTRY_USER_AGENT, **req["headers"]})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return {"reachable": True, "status_code": resp.status,
                    "body": resp.read(ENTRY_BODY_LIMIT).decode("utf-8", errors="replace")}
    except urllib.error.HTTPError as exc:
        return {"reachable": True, "status_code": exc.code,
                "body": exc.read(ENTRY_BODY_LIMIT).decode("utf-8", errors="replace")}
    except Exception as exc:  # 連不上／逾時／TLS 都算打不到
        return {"reachable": False, "error": f"{type(exc).__name__}: {exc}"}


PUBLIC_LABEL = "公開網址"


def entry_targets(base_url: str | None, public_base_url: str) -> list[tuple[str, str | None]]:
    """入口自測要打哪些目標。顧客走的是公開網址，所以一定要有「公開網址」這一格：
    沒設 PUBLIC_BASE_URL 時它是 None（→ 無法確認），不能整格消失——只打本機、五行全綠，
    Cloudflare 或隧道掛了也看不出來（Grok 審查 Minor 1）。--base-url 指定單一網址時照指定的打。"""
    if base_url:
        return [("指定網址", base_url.rstrip("/"))]
    public = (public_base_url or "").rstrip("/")
    usable = public if public and not public.startswith("http://127.0.0.1") else None
    return [("本機", "http://127.0.0.1:8000"), (PUBLIC_LABEL, usable)]


def collect_entry(targets: list[tuple[str, str | None]], line_destination: str | None,
                  tenant_slug: str | None, timeout: float,
                  nonce: str | None = None) -> dict[str, dict[str, dict]]:
    """每個探針 × 每個目標各打一次。單一探針出錯只影響它自己那一格，記成「無法確認」。"""
    out: dict[str, dict[str, dict]] = {}
    for req in entry_probe_requests(line_destination, tenant_slug, nonce):
        out[req["key"]] = {}
        for label, base in targets:
            if base is None:
                out[req["key"]][label] = {"skipped": "沒有設定 PUBLIC_BASE_URL，顧客實際走的公開網址沒有測"}
                continue
            try:
                out[req["key"]][label] = probe_entry(base, req, timeout)
            except Exception as exc:  # noqa: BLE001 — 探針自己壞掉不准變成 OK，也不准讓整份報告消失
                out[req["key"]][label] = {"skipped": f"探針執行出錯：{type(exc).__name__}: {exc}"}
    return out


QUERIES = {
    "handoffs": """
        SELECT count(*)::int AS total,
               count(*) FILTER (WHERE resolved_at IS NULL)::int AS open_count,
               count(*) FILTER (WHERE assigned_at IS NOT NULL)::int AS claimed,
               COALESCE(EXTRACT(EPOCH FROM (
                   NOW() - min(created_at) FILTER (WHERE resolved_at IS NULL)
               )) / 3600.0, 0)::float8 AS oldest_open_hours
          FROM handoffs
    """,
    "presence": """
        SELECT count(*)::int AS total,
               count(*) FILTER (WHERE status = 'online'
                   AND last_seen_at >= NOW() - ($1::int * INTERVAL '1 second'))::int AS online,
               count(*) FILTER (WHERE status = 'busy'
                   AND last_seen_at >= NOW() - ($1::int * INTERVAL '1 second'))::int AS busy,
               count(*) FILTER (WHERE status IN ('online', 'busy')
                   AND last_seen_at < NOW() - ($1::int * INTERVAL '1 second'))::int AS stale
          FROM agent_presence
    """,
    # 訊號 A 的計數只數顧客形狀（CUSTOMER_SHAPE_SQL）；all_* 是不分形狀的總數：
    # 報告用它列出「被排除幾則」（排除不准是安靜的），message_diversity 用它當分母。
    "traffic": f"""
        SELECT (SELECT count(*) FROM conversations c
                 WHERE c.created_at >= $1 AND {CUSTOMER_SHAPE_SQL})::int AS conversations_today,
               (SELECT count(*) FROM messages m JOIN conversations c ON c.id = m.conversation_id
                 WHERE m.role = 'user' AND m.created_at >= $1 AND {CUSTOMER_SHAPE_SQL})::int
                   AS customer_messages_today,
               (SELECT count(*) FROM messages
                 WHERE role = 'user' AND created_at >= $1)::int AS all_messages_today,
               -- 訊號 A：最後一則顧客形狀的訊息（只回看 $2＝BASELINE_DAYS 天；找不到就是 NULL＝整段靜默）。
               (SELECT max(m.created_at) FROM messages m JOIN conversations c ON c.id = m.conversation_id
                 WHERE m.role = 'user' AND m.created_at >= $2 AND {CUSTOMER_SHAPE_SQL}) AS last_customer_at,
               (SELECT count(*) FROM messages m JOIN conversations c ON c.id = m.conversation_id
                 WHERE m.role = 'user' AND m.created_at >= $2 AND {CUSTOMER_SHAPE_SQL})::int
                   AS customer_messages_baseline,
               (SELECT count(*) FROM messages
                 WHERE role = 'user' AND created_at >= $2)::int AS all_messages_baseline,
               -- 今天出現最多次的那一句顧客訊息，以及它出現幾次。**不套顧客形狀**：
               -- 用來抓「有腳本在打顧客端點」——那種流量的特徵就是同一句洗版，過濾掉就永遠看不見。
               COALESCE((SELECT content FROM messages
                          WHERE role = 'user' AND created_at >= $1
                          GROUP BY content ORDER BY count(*) DESC LIMIT 1), '')
                   AS top_message,
               COALESCE((SELECT count(*) FROM messages
                          WHERE role = 'user' AND created_at >= $1
                          GROUP BY content ORDER BY count(*) DESC LIMIT 1), 0)::int
                   AS top_message_count
    """,
    "provider": """
        SELECT count(*)::int AS total,
               count(*) FILTER (WHERE status = 'failed')::int AS failed,
               count(*) FILTER (WHERE status = 'pending'
                   AND started_at < NOW() - INTERVAL '1 hour')::int AS stuck_pending
          FROM provider_usage_events
         WHERE started_at >= NOW() - INTERVAL '24 hours'
    """,
    "member_core": """
        SELECT (SELECT count(*) FROM members)::int AS members_total,
               (SELECT count(*) FROM member_events
                 WHERE occurred_at >= NOW() - INTERVAL '24 hours')::int AS events_24h
    """,
    "gap_metric": """
        SELECT count(*)::int AS raw,
               count(*) FILTER (WHERE NOT (handoff_reason = ANY($1)))::int AS focus,
               count(*) FILTER (WHERE handoff_reason = ANY($1))::int AS noise,
               0::int AS leak
          FROM v_knowledge_gaps
    """,
    "llm_errors": """
        SELECT count(*)::int AS count_24h
          FROM messages
         WHERE role = 'assistant' AND handoff_reason = 'llm_error'
           AND created_at >= NOW() - INTERVAL '24 hours'
    """,
    "jobs": """
        SELECT count(*) FILTER (WHERE status IN ('queued','running','retry_wait'))::int AS active,
               count(*) FILTER (WHERE status = 'blocked_manual')::int AS blocked,
               count(*) FILTER (WHERE status = 'running'
                   AND lease_expires_at < NOW())::int AS stalled,
               count(*) FILTER (WHERE status = 'failed'
                   AND finished_at >= NOW() - INTERVAL '24 hours')::int AS failed_24h
          FROM background_provider_jobs
    """,
    # 入口自測要用的兩個識別值。只取 destination，不取 channel_secret／token——
    # 探針本來就要送錯的簽章，健檢不需要、也不該讀到任何憑證。
    "entrance": """
        SELECT (SELECT c.credentials->>'destination'
                  FROM tenant_channels c JOIN tenants t ON t.id = c.tenant_id
                 WHERE c.is_active AND t.is_active AND c.kind = 'line'
                   AND COALESCE(c.credentials->>'destination', '') <> ''
                 ORDER BY c.id LIMIT 1) AS line_destination,
               (SELECT slug FROM tenants WHERE is_active ORDER BY id LIMIT 1) AS tenant_slug
    """,
}


async def collect_db(dsn: str, now: datetime, timeout: float) -> dict:
    """唯讀蒐集。單一查詢失敗只影響該項，不會讓整支腳本掛掉。"""
    import asyncpg  # 延後匯入：沒有資料庫驅動時仍能跑純判定與測試

    day_start = now.astimezone(TAIPEI).replace(hour=0, minute=0, second=0, microsecond=0)
    args = {
        "presence": (PRESENCE_TTL_SECONDS,),
        "traffic": (day_start, now - timedelta(days=BASELINE_DAYS)),
        "gap_metric": (list(GAP_NOISE_REASONS),),
    }
    try:
        conn = await asyncio.wait_for(asyncpg.connect(dsn), timeout)
    except Exception as exc:
        return {"connected": False, "error": f"{type(exc).__name__}: {exc}"}

    result: dict = {"connected": True}
    try:
        # 唯讀鎖：之後任何一句 INSERT/UPDATE 都會被資料庫自己擋下來。
        await conn.execute("SET default_transaction_read_only = on")
        for key, sql in QUERIES.items():
            try:
                row = await asyncio.wait_for(conn.fetchrow(sql, *args.get(key, ())), timeout)
                result[key] = dict(row)
            except Exception as exc:
                result[key] = {"error": f"{type(exc).__name__}: {exc}"}
    finally:
        await conn.close()

    # 寫入探針：上面那條連線整段唯讀，測不出「表在但寫不進去」。
    # 這支腳本的唯讀承諾靠 ROLLBACK 保住——試寫一筆再全部回滾，
    # 資料庫裡不會留下任何一列，但權限、欄位、約束的問題會當場現形。
    # 這是本檔唯一會發出寫入語句的地方，且永不 COMMIT。
    result["member_core_writable"] = False
    try:
        probe = await asyncio.wait_for(asyncpg.connect(dsn), timeout)
    except Exception as exc:
        result["member_core_write_error"] = f"{type(exc).__name__}: {exc}"
        return result
    try:
        tx = probe.transaction()
        await tx.start()
        try:
            await asyncio.wait_for(probe.execute("""
                INSERT INTO members (tenant_id, channel, external_user_id)
                SELECT id, 'healthcheck', 'probe-' || gen_random_uuid()::text
                  FROM tenants ORDER BY id LIMIT 1
            """), timeout)
            result["member_core_writable"] = True
        finally:
            await tx.rollback()
    except Exception as exc:
        result["member_core_write_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        await probe.close()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="UT 客服系統每日健康檢查（唯讀）")
    parser.add_argument("--json", action="store_true", help="輸出 JSON 給排程／告警使用")
    parser.add_argument("--base-url", default=None,
                        help="健康端點基底網址，預設同時檢查本機與 PUBLIC_BASE_URL")
    parser.add_argument("--timeout", type=float, default=8.0, help="單項檢查逾時秒數")
    parser.add_argument("--skip-http", action="store_true", help="只檢查資料庫，不打 HTTP")
    args = parser.parse_args(argv)

    from app.config import settings  # 延後匯入，讓 --help 不必載入整個設定
    from scripts.script_db_guard import guard_script_database

    now = datetime.now(TAIPEI)

    targets = []
    if not args.skip_http:
        if args.base_url:
            targets.append(("service", "服務健康端點", args.base_url.rstrip("/")))
        else:
            targets.append(("service_local", "服務本機端點", "http://127.0.0.1:8000"))
            public = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
            if public and not public.startswith("http://127.0.0.1"):
                targets.append(("service_public", "服務公開網址（顧客實際走的路）", public))

    services = [
        {"key": key, "title": title, "url": f"{base}/health",
         **probe_http(f"{base}/health", args.timeout)}
        for key, title, base in targets
    ]

    guard_script_database(settings.database_url, script=__file__, writes=False)
    db = asyncio.run(collect_db(settings.database_url, now, args.timeout))

    # 入口自測打跟健康端點同一組目標（本機＋顧客實際走的公開網址）。--skip-http 時不打，
    # 報告裡那五行會是「無法確認」而不是消失。
    entry = None
    if not args.skip_http:
        ident = db.get("entrance") if isinstance(db.get("entrance"), dict) else {}
        entry = collect_entry(entry_targets(args.base_url, os.environ.get("PUBLIC_BASE_URL", "")),
                              ident.get("line_destination"), ident.get("tenant_slug"), args.timeout,
                              nonce=now.strftime("%Y%m%d%H%M%S"))
    checks = build_checks(now=now, services=services, db=db, entry=entry)
    payload = to_payload(checks, now)

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(render_text(payload))
    return payload["overall"]["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
