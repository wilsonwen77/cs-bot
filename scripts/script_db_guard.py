# -*- coding: utf-8 -*-
"""手動腳本的正式庫防呆：連線前先大聲說要連哪裡，寫入型還要明確宣告。

為什麼需要（2026-09-02，六刀計畫之③，Codex 設計、主線驗證落地）：
tests/ 已全面隔離到 csbot_test（tests/db_guard.py 雙鎖），但 scripts/ 的
手動腳本仍直接吃 .env 的 DATABASE_URL——它們的正式用途本來就要打正式庫，
風險在開發情境下手滑執行。同日稍早才剛抓到「測試靜默寫 public.tenants
176 次」的事故；這道守門把「腳本打正式庫」從無聲預設變成明確宣告。

三條語意：
  * 目標庫以 _test 結尾 → 直接放行（沙盒隨便跑）。
  * 非 _test 且腳本宣告唯讀 → 印警示放行——每日健檢等排程要能無人值守。
  * 非 _test 且腳本會寫入 → 必須 CSBOT_SCRIPT_PROD_OK=1，否則拒絕（exit 非 0）。
    排程裡的正式寫入維運（如未來的 presence 清理）就在排程定義裡帶這個變數，
    那正是「明確宣告」的意思，不需要人守在旁邊。
"""
from __future__ import annotations

import os
import sys
from urllib.parse import urlsplit

PROD_OK_ENV = "CSBOT_SCRIPT_PROD_OK"


def database_name(dsn: str) -> str:
    path = urlsplit(dsn).path.lstrip("/")
    return path.split("/", 1)[0] if path else ""


def guard_script_database(dsn: str, *, script: str, writes: bool) -> None:
    name = database_name(dsn)
    label = name or "（無法判定庫名）"
    print(f"[DB-GUARD] {os.path.basename(script)} 即將連線資料庫：{label}", file=sys.stderr)

    if name and name.endswith("_test"):
        return

    if not writes:
        print(f"[DB-GUARD] 警示：目標是非 _test 資料庫；本腳本宣告唯讀，放行不擋。",
              file=sys.stderr)
        return

    if os.environ.get(PROD_OK_ENV) == "1":
        print(f"[DB-GUARD] 已收到 {PROD_OK_ENV}=1，允許寫入型腳本連正式庫。",
              file=sys.stderr)
        return

    raise SystemExit(
        f"[DB-GUARD] 拒絕執行：{os.path.basename(script)} 是寫入型腳本，"
        f"目標資料庫 {label} 不以 _test 結尾。"
        f"若這確實是正式維運，請設 {PROD_OK_ENV}=1 後重跑。")
