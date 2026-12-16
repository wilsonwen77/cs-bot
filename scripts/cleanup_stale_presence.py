#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""清掉心跳過期、狀態卻還寫著 online/busy 的 agent_presence 殘骸。

為什麼需要這支：客服關掉分頁、瀏覽器當掉、機器直接休眠時，登出流程不會跑到，
那一列就會永遠停在 online。顧客端不會被誤導（service_hours.service_status
查詢時已用 PRESENCE_TTL_SECONDS 過濾），但後台的「線上客服人數」會愈算愈多，
每日健康檢查也會一直報 WARN。目前沒有任何排程在做這件事。

三個硬約束（都是刻意的，不要順手改掉）：
  1. 預設 dry-run。不加 --apply 就絕對不會寫入任何一列。
  2. 只改 status，不刪紀錄，也不動 last_seen_at。誰在什麼時候上線過是歷史；
     last_seen_at 是「真的最後一次看到他」的證據，蓋掉就查不出他是何時斷的。
  3. 判定門檻直接取 app.service_hours.PRESENCE_TTL_SECONDS，不自己寫死秒數。
     顧客端與清理端用同一條線，才不會一邊算在線、一邊算離線。

TTL 只有 30 秒，實測過真的還在線的客服會因為心跳晚幾秒而短暫落入陳舊名單。
這件事的最壞後果是有界且自癒的：被誤標 offline 的人下一次心跳時，
app/store.py 的 heartbeat_agent 會用 UPSERT 把 status 寫回 online，
所以最多只是後台人數少算一個心跳週期，不會把人永久踢下線。
即使如此，排程要不要帶 --apply 仍應由人決定，不要預設自動寫入。

用法：
    python scripts/cleanup_stale_presence.py           只列出會改哪幾筆（不寫入）
    python scripts/cleanup_stale_presence.py --apply   實際標成 offline
    python scripts/cleanup_stale_presence.py --json    輸出 JSON 給排程使用

離開碼：0 = 正常結束（含 dry-run）、1 = 資料庫不可用
"""
from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import re
import sys
from datetime import datetime, timedelta

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.service_hours import PRESENCE_TTL_SECONDS, TAIPEI  # noqa: E402

# stdout 與 stderr 都要固定 UTF-8：中文 Windows 主控台預設 cp950，
# 錯誤訊息含中文時會直接丟 UnicodeEncodeError，把「資料庫連不上」變成看不懂的當機。
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# 只有這兩種狀態會宣稱「這個人現在能接手」，也只有它們需要被清。
LIVE_STATUSES = ("online", "busy")

SELECT_SQL = """
    SELECT session_id, tenant_id, display_name, status, last_seen_at
      FROM agent_presence
     ORDER BY last_seen_at
"""

# 逐列帶條件更新：SELECT 與 UPDATE 之間若那個人剛好重新上線（心跳更新），
# last_seen_at 條件就不成立，這一列不會被誤標離線。
UPDATE_SQL = """
    UPDATE agent_presence
       SET status = 'offline'
     WHERE session_id = $1
       AND tenant_id = $2
       AND status IN ('online', 'busy')
       AND last_seen_at < $3
"""


def select_stale(rows: list[dict], now: datetime,
                 ttl_seconds: int = PRESENCE_TTL_SECONDS) -> list[dict]:
    """挑出「狀態說在線、心跳卻已過期」的列。純函式，測試不需要資料庫。"""
    cutoff = now - timedelta(seconds=ttl_seconds)
    return [r for r in rows
            if r["status"] in LIVE_STATUSES and r["last_seen_at"] < cutoff]


def describe(row: dict, now: datetime) -> str:
    """一列一行，人要能直接看出「誰、哪個租戶、停在什麼狀態、多久沒心跳」。"""
    stale_hours = (now - row["last_seen_at"]).total_seconds() / 3600.0
    return (f"  session={str(row['session_id'])[:8]} tenant={row['tenant_id']} "
            f"name={row['display_name']} status={row['status']} "
            f"last_seen={row['last_seen_at'].astimezone(TAIPEI):%Y-%m-%d %H:%M} "
            f"（已過期 {stale_hours:.1f} 小時）")


def _affected(result: str) -> int:
    """asyncpg 的 execute 回傳像 'UPDATE 1'，取尾巴的數字當實際改動筆數。"""
    match = re.search(r"(\d+)$", str(result or ""))
    return int(match.group(1)) if match else 0


async def run(conn, *, now: datetime, apply: bool,
              ttl_seconds: int = PRESENCE_TTL_SECONDS) -> tuple[dict, list[dict]]:
    """核心流程。conn 只需要 fetch/execute 兩個方法，測試可餵假物件。

    回傳（給機器看的摘要, 給人看的原始陳舊列）。原始列一起回傳是為了讓
    render_text 不必再查一次資料庫。
    """
    before = [dict(r) for r in await conn.fetch(SELECT_SQL)]
    stale = select_stale(before, now, ttl_seconds)

    updated = 0
    if apply:
        cutoff = now - timedelta(seconds=ttl_seconds)
        for row in stale:
            result = await conn.execute(
                UPDATE_SQL, row["session_id"], row["tenant_id"], cutoff)
            updated += _affected(result)

    # 寫入後重查一次：筆數與剩餘陳舊數都要能被人核對，不能只信 UPDATE 的回報。
    after = [dict(r) for r in await conn.fetch(SELECT_SQL)]
    report = {
        "checked_at": now.astimezone(TAIPEI).isoformat(),
        "ttl_seconds": ttl_seconds,
        "applied": apply,
        "total_before": len(before),
        "stale_before": len(stale),
        "updated": updated,
        "total_after": len(after),
        "stale_after": len(select_stale(after, now, ttl_seconds)),
        "rows": [{"session_id": str(r["session_id"]), "tenant_id": r["tenant_id"],
                  "display_name": r["display_name"], "status": r["status"],
                  "last_seen_at": r["last_seen_at"].isoformat()} for r in stale],
    }
    return report, stale


def render_text(report: dict, now: datetime, stale_rows: list[dict]) -> str:
    mode = "實際寫入（--apply）" if report["applied"] else "試跑（不寫入任何資料）"
    lines = [
        "agent_presence 陳舊在線紀錄清理",
        f"模式：{mode}",
        f"判定：狀態為 online/busy 且心跳超過 {report['ttl_seconds']} 秒未更新",
        f"清理前：共 {report['total_before']} 筆，其中 {report['stale_before']} 筆陳舊",
    ]
    lines += [describe(r, now) for r in stale_rows]
    if report["applied"]:
        lines.append(f"實際改成 offline：{report['updated']} 筆")
    elif report["stale_before"]:
        lines.append("以上都沒有被改動。要真的清理請加 --apply。")
    lines.append(f"清理後：共 {report['total_after']} 筆"
                 f"（紀錄一筆都沒有刪），其中 {report['stale_after']} 筆仍陳舊")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把心跳過期卻仍標示 online/busy 的客服紀錄改成 offline（預設只試跑）")
    parser.add_argument("--apply", action="store_true",
                        help="實際寫入。不加這個參數絕對不會改到任何一列。")
    parser.add_argument("--json", action="store_true", help="輸出 JSON 給排程使用")
    parser.add_argument("--timeout", type=float, default=10.0, help="資料庫操作逾時秒數")
    args = parser.parse_args(argv)

    from app.config import settings  # 延後匯入，讓 --help 不必載入整個設定
    from scripts.script_db_guard import guard_script_database

    now = datetime.now(TAIPEI)

    async def _go() -> tuple[dict, list[dict]] | None:
        import asyncpg  # 延後匯入：沒有驅動時仍能跑純判定與測試
        try:
            guard_script_database(settings.database_url,
                                  script=__file__, writes=bool(args.apply))
            conn = await asyncio.wait_for(
                asyncpg.connect(settings.database_url), args.timeout)
        except Exception as exc:
            print(f"連不上資料庫（{type(exc).__name__}: {exc}），沒有做任何事。",
                  file=sys.stderr)
            return None
        try:
            return await run(conn, now=now, apply=args.apply)
        finally:
            await conn.close()

    outcome = asyncio.run(_go())
    if outcome is None:
        return 1
    report, stale_rows = outcome

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_text(report, now, stale_rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
