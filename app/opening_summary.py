# -*- coding: utf-8 -*-
"""開工摘要：跨進服務時間的那一刻，把夜裡累積的工單彙整寄給客服。

為什麼（2026-09-03 來單鈴工程）：非服務時間的留言承諾「客服上班後會回覆」，
但沒有任何機制在上班那一刻推動這件事——之前 44 張工單積壓 29 天的根本原因。

設計要點：
  * 邊界觸發：背景迴圈每分鐘看一次班表，「前一輪關、這一輪開」才寄
    ——午休回來（13:00）也是一次邊界。
  * 每品牌每天最多一封；無未結工單不寄（零打擾）。
  * 防重狀態存 data/opening_summary_state.json（PROJECT_ROOT 錨定，
    不跟 cwd 飄；Codex 原設計用相對路徑，主線審核時修正）。
  * 迴圈任何一輪炸掉只記 log，下一分鐘重來（照 annual_sync_loop 的哲學）。
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from pathlib import Path

from .config import PROJECT_ROOT
from .notify import notify_opening_handoff_summary
from .service_hours import TAIPEI, is_human_service_open

logger = logging.getLogger(__name__)

STATE_PATH = PROJECT_ROOT / "data" / "opening_summary_state.json"


def load_state(path: Path = None) -> dict:
    path = path or STATE_PATH
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception:
        logger.exception("開工摘要狀態檔讀取失敗，以空狀態繼續")
        return {}


def save_state(state: dict, path: Path = None) -> None:
    path = path or STATE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _has_contact(transcript: str | None) -> bool:
    text = transcript or ""
    return any(token in text for token in ("聯絡方式：", "Email：", "電話：", "顧客留下資料"))


def _first_summary_line(transcript: str | None) -> str:
    for line in (transcript or "").splitlines():
        line = line.strip()
        if line and not line.startswith("【系統】"):
            return line[:80]
    return "無摘要"


async def _tenant_rows(pool, tenant_id: int):
    async with pool.acquire() as conn:
        totals = await conn.fetchrow(
            """
            SELECT count(*) AS open_count,
                   min(h.created_at) AS oldest_created_at
              FROM handoffs h
              JOIN conversations c ON c.id = h.conversation_id
             WHERE c.tenant_id = $1
               AND h.resolved_at IS NULL
            """,
            tenant_id,
        )
        recent = await conn.fetch(
            """
            SELECT h.created_at, h.transcript
              FROM handoffs h
              JOIN conversations c ON c.id = h.conversation_id
             WHERE c.tenant_id = $1
               AND h.resolved_at IS NULL
               AND h.created_at >= NOW() - INTERVAL '12 hours'
             ORDER BY h.created_at ASC, h.id ASC
            """,
            tenant_id,
        )
    return totals, recent


async def send_opening_summaries_once(app, now: datetime | None = None,
                                      state_path: Path = None) -> None:
    now = now or datetime.now(TAIPEI)
    state = load_state(state_path)
    sent_today = state.setdefault("sent", {})
    changed = False

    for tenant in app.state.tenants.all():
        day_key = now.astimezone(TAIPEI).date().isoformat()
        state_key = f"{tenant.slug}:{day_key}"
        if sent_today.get(state_key):
            continue

        totals, recent = await _tenant_rows(app.state.pool, tenant.id)
        open_count = int(totals["open_count"] or 0) if totals else 0
        if open_count == 0:
            continue

        oldest = totals["oldest_created_at"]
        wait_minutes = (int((now.astimezone(TAIPEI) - oldest.astimezone(TAIPEI)).total_seconds() // 60)
                        if oldest else 0)
        rows = [
            {
                "created_at": r["created_at"],
                "summary": _first_summary_line(r["transcript"]),
                "has_contact": _has_contact(r["transcript"]),
            }
            for r in recent
        ]

        ok = await notify_opening_handoff_summary(
            tenant, open_count=open_count,
            oldest_wait_minutes=wait_minutes, rows=rows)
        if ok:
            sent_today[state_key] = datetime.now(TAIPEI).isoformat()
            changed = True

    if changed:
        save_state(state, state_path)


async def opening_summary_loop(app, sleep_seconds: int = 60) -> None:
    was_open = False
    while True:
        try:
            now = datetime.now(TAIPEI)
            any_open = any(is_human_service_open(now, tenant)
                           for tenant in app.state.tenants.all())
            if any_open and not was_open:
                await send_opening_summaries_once(app, now)
            was_open = any_open
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("開工摘要背景迴圈失敗，下一輪自動重試")
        await asyncio.sleep(sleep_seconds)
