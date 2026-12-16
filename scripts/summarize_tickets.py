#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""批次補工單摘要（刀 E）：對「沒摘要或摘要過期」的未結單跑本機千問。

用法：
    python scripts/summarize_tickets.py            最多補 10 張
    python scripts/summarize_tickets.py --limit 3  最多補 3 張

非即時、零 API 費；品質閘不過的單只記 log 不落庫。可手跑，也可交排程。
"""
from __future__ import annotations

import argparse
import asyncio
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


async def run(limit: int) -> int:
    import asyncpg
    from app.config import settings
    from app import ticket_summary

    dsn = settings.database_url.replace("postgresql+asyncpg", "postgresql")
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=2)
    try:
        ids = await ticket_summary.stale_open_handoffs(pool, limit)
        if not ids:
            print("沒有需要補摘要的未結單。")
            return 0
        done = 0
        for handoff_id in ids:
            ok = await ticket_summary.summarize_handoff(pool, handoff_id)
            print(f"  #{handoff_id}: {'摘要完成' if ok else '略過（品質閘或呼叫失敗）'}")
            done += ok
        print(f"完成 {done}/{len(ids)}。")
        return 0
    finally:
        await pool.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="批次補工單千問摘要")
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args()
    return asyncio.run(run(args.limit))


if __name__ == "__main__":
    raise SystemExit(main())
