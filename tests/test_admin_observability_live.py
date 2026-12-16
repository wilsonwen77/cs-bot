"""Executable isolated-server proof for auth, privacy headers, detail and audit."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import re
import sys

import asyncpg
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))  # 找得到 db_guard
import db_guard
import live_guard

WHAT = "後台觀測頁的權限、no-store 標頭與敏感讀取稽核"


def load_env() -> None:
    for line in (Path(__file__).resolve().parents[1] / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


async def main() -> None:
    load_env()
    base = os.environ.get("OBSERVABILITY_TEST_URL", live_guard.DEFAULT_BASE)
    # 前置檢查（2026-09-09）：伺服器不在的時候，原本吐的是
    # `httpx.ConnectError: All connection attempts failed`——只說了哪裡爆炸，
    # 沒說這是一支要對著真伺服器跑的實證腳本。改成講清楚缺什麼、怎麼補。
    live_guard.require_live_server(base, WHAT, "OBSERVABILITY_TEST_URL")
    cookie = {"Cookie": "csbot_admin=" + os.environ["ADMIN_TOKEN"]}
    async with httpx.AsyncClient(timeout=20) as client:
        for path in ("/admin/conversations", "/admin/usage"):
            denied = await client.get(base + path)
            assert denied.status_code == 401, (path, denied.status_code)
        listing = await client.get(base + "/admin/conversations", headers=cookie)
        assert listing.status_code == 200
        assert listing.headers.get("cache-control") == "no-store, private"
        assert "列表不顯示訊息內容" in listing.text
        usage = await client.get(base + "/admin/usage", headers=cookie)
        assert usage.status_code == 200 and "不等於模型 API 呼叫次數" in usage.text
        match = re.search(r"/admin/conversations/(\d+)", listing.text)
        assert match, "CONVERSATION_FIXTURE_REQUIRED"
        detail = await client.get(base + match.group(0), headers=cookie)
        assert detail.status_code == 200
        assert detail.headers.get("cache-control") == "no-store, private"
        missing = await client.get(base + "/admin/conversations/9223372036854775807", headers=cookie)
        assert missing.status_code == 404
    # 走 db_guard：庫名保證以 _test 結尾。被驗的隔離伺服器也必須跑在同一個
    # 測試庫上（啟動時把 DATABASE_URL 指到 <庫名>_test），否則稽核查詢會查錯庫。
    dsn = db_guard.database_url()
    if not dsn:
        raise SystemExit("找不到資料庫設定：請設 DATABASE_URL 或 CSBOT_TEST_DATABASE_URL。")
    conn = await asyncpg.connect(dsn)
    try:
        await live_guard.require_tables(conn, ("admin_audit_logs",), WHAT)
        audited = await conn.fetchval("""SELECT EXISTS(
          SELECT 1 FROM admin_audit_logs
           WHERE action='GET' AND path=$1 AND status_code=200
             AND created_at > NOW()-INTERVAL '2 minutes')""", match.group(0))
        assert audited, "SENSITIVE_GET_AUDIT_REQUIRED"
    finally:
        await conn.close()
    print("LIVE_PASS auth=deny detail=allow headers=no-store audit=written")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    asyncio.run(main())
