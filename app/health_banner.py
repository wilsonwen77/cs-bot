"""把每日健檢的結果搬到有人會看的地方。

## 為什麼需要這一支

`UT-CSBot-Daily-Health-Check` 每天 08:30 正常執行、正常寫報告，
輸出進 `.tmp-deploy-logs/health/`。2026-09-07 盤點發現：**連續六天非綠，
沒有任何一條抵達人**。09-05 那天它報過「正式站 /health 連不上、
demo.example.com 回 502、資料庫拒絕連線」——顧客很可能真的進不來，沒有人知道。

排程沒有壞。壞的是回報迴路：另一端沒有人。所以這一支不做任何檢查，
它只做一件事——把已經算好的結論放到後台總覽上。

## 三種狀態，不是兩種

最容易犯的錯是只分「有問題／沒問題」，那會讓**健檢自己死掉**變成無聲：
沒有人跑健檢，畫面上什麼都不顯示，看起來跟「一切正常」一模一樣。

所以這裡分三種：

    ok        今天跑過，沒有問題        → 不顯示（不要製造噪音）
    warn/crit 今天跑過，有問題          → 顯示，紅或黃
    stale     報告太舊，或根本讀不到    → **顯示**，而且說的是「健檢沒有在跑」

第三種是這一支存在的主要理由。`STALE_AFTER_HOURS = 36` 給一天一次的排程留了
一次補跑的餘裕；超過就是真的沒跑，不是剛好還沒到時間。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import pathlib

logger = logging.getLogger(__name__)

REPORT_PATH = pathlib.Path(".tmp-deploy-logs/health/health-latest.json")

# 一天一次的排程，超過 36 小時沒有新報告就是它自己也沒在跑了。
STALE_AFTER_HOURS = 36

_LEVELS = {"ok": 0, "warn": 1, "crit": 2}


@dataclass(frozen=True)
class HealthBanner:
    level: str          # "warn" | "crit" | "stale"
    headline: str
    lines: tuple[str, ...]
    generated_at: str | None


def _parse_time(raw) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def summarise(report: dict | None, *, now: datetime,
              stale_after_hours: int = STALE_AFTER_HOURS) -> HealthBanner | None:
    """把一份健檢報告變成一段給人看的話。全綠且新鮮就回 None（不顯示）。

    `report` 是 None 代表讀不到檔案——那不是「沒問題」，是「不知道有沒有問題」，
    所以回的是 stale 而不是 None。這個區別就是這一支存在的理由。
    """
    if not isinstance(report, dict):
        return HealthBanner(
            "stale", "每日健檢沒有留下任何報告",
            ("排程 UT-CSBot-Daily-Health-Check 應該每天 08:30 寫一份報告，"
             "現在讀不到。先確認那個排程還活著——健檢自己停掉的時候，"
             "畫面上會跟「一切正常」長得一模一樣。",),
            None)

    generated = _parse_time(report.get("generated_at"))
    if generated is None or now - generated > timedelta(hours=stale_after_hours):
        when = report.get("generated_at") or "（報告裡沒有時間）"
        return HealthBanner(
            "stale", "每日健檢已經太久沒有跑了",
            (f"最後一份報告的時間是 {when}，超過 {stale_after_hours} 小時。"
             "這不是「沒有問題」，是「沒有人在檢查」。",),
            report.get("generated_at"))

    overall = report.get("overall") or {}
    status = str(overall.get("status") or "").lower()
    if _LEVELS.get(status, 0) < 1:
        return None

    bad = [c for c in (report.get("checks") or [])
           if _LEVELS.get(str(c.get("status") or "").lower(), 0) >= 1]
    bad.sort(key=lambda c: -_LEVELS.get(str(c.get("status") or "").lower(), 0))
    lines = tuple(
        f"[{str(c.get('status')).upper()}] "
        + str(c.get("detail") or c.get("message") or c.get("name") or "").strip()
        for c in bad
    ) or ("報告說有問題，但沒有列出是哪一項——請直接看報告檔。",)

    counts = overall.get("counts") or {}
    headline = (f"每日健檢有 {counts.get('crit', 0)} 項嚴重、{counts.get('warn', 0)} 項警告"
                if counts else "每日健檢發現問題")
    return HealthBanner(status, headline, lines, report.get("generated_at"))


def read_latest(root: pathlib.Path | None = None) -> dict | None:
    """讀最新一份報告。讀不到就回 None——由 summarise 決定那代表什麼。

    這裡吞掉所有例外是刻意的：健檢的報告壞了不該讓整個後台總覽開不起來。
    但吞掉之後回的是 None，而 None 會變成 stale 橫幅，**不是沉默**。
    """
    path = (root or pathlib.Path(".")) / REPORT_PATH
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("HEALTH_REPORT_UNREADABLE 讀不到每日健檢報告 %s：%s", path, exc)
        return None
