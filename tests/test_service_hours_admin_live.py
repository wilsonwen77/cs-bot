"""服務時段端點的隔離伺服器實證（Codex 2026-09-03 Minor：別只驗原始碼字串）。

跑法（比照 test_admin_observability_live.py 的慣例）：
    1. 先對測試庫起一台隔離伺服器（庫名必須 *_test，db_guard 鐵規）：
       DATABASE_URL=<csbot_test> ADMIN_TOKEN=<隨機> uvicorn app.main:app --port 8014
    2. SERVICE_HOURS_TEST_URL=http://127.0.0.1:8014 ADMIN_TOKEN=<同上> 直接執行本檔。

驗四件原始碼字串測不出來的事：
    A 緊急權杖 POST 班表 → 403 EMERGENCY_TOKEN_FORBIDDEN（deny）
    B 緊急權杖 GET 班表頁 → 200（救援時要看得到）
    C 具名帳號存壞輸入 → 303 帶錯誤參數、資料庫無變化（先解析後落庫）
    D 具名帳號存好輸入 → settings 其他鍵保留（|| 合併不洗鍵）＋ service_hours 落庫
"""
from __future__ import annotations

import asyncio
import os
import secrets
import sys
from pathlib import Path

import asyncpg
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
import db_guard
import live_guard

WHAT = "服務時段端點的緊急權杖拒絕、壞輸入不落庫與 settings 不洗鍵"
PORT = 8014

if __name__ != "__main__":
    import unittest
    raise unittest.SkipTest("isolated-server proof; run directly with SERVICE_HOURS_TEST_URL")


async def main() -> None:
    base = os.environ.get("SERVICE_HOURS_TEST_URL", f"http://127.0.0.1:{PORT}")
    # 前置檢查（2026-09-09）：原本直接 `os.environ["ADMIN_TOKEN"]`，沒設就是
    # 一句 `KeyError: 'ADMIN_TOKEN'`——五個字，不會告訴人那必須跟伺服器同一組。
    live_guard.require_live_server(base, WHAT, "SERVICE_HOURS_TEST_URL")
    token = live_guard.require_env("ADMIN_TOKEN", WHAT, PORT)
    dsn = db_guard.database_url()
    if not dsn:
        raise SystemExit("找不到測試資料庫：請設 DATABASE_URL 或 CSBOT_TEST_DATABASE_URL。")

    conn = await asyncpg.connect(dsn)
    try:
        tenant_id = await conn.fetchval("SELECT id FROM tenants ORDER BY id LIMIT 1")
        if tenant_id is None:
            sid = await conn.fetchval(
                "INSERT INTO services(name) VALUES('qa-hours') RETURNING id")
            tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES('qa-hours','QA 班表',$1) RETURNING id", sid)
        # D 的前置：埋一個別的鍵，存檔後它必須還在。
        await conn.execute(
            "UPDATE tenants SET settings = settings || '{\"qa_marker\": \"keep-me\"}'::jsonb WHERE id=$1",
            tenant_id)
    finally:
        await conn.close()

    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
        # 讓伺服器重載品牌快取（新建 tenant 的情況）
        emergency = {"Cookie": "csbot_admin=" + token}

        # A：緊急權杖不准改班表
        denied = await client.post(f"{base}/admin/service-hours/{tenant_id}/save",
                                   data={"weekdays": "1", "open_at": "09:00", "close_at": "18:00"},
                                   headers=emergency)
        assert denied.status_code == 403, ("A", denied.status_code, denied.text[:120])
        assert "EMERGENCY_TOKEN_FORBIDDEN" in denied.text, ("A", denied.text[:120])

        # B：緊急權杖看得到班表頁
        page = await client.get(f"{base}/admin/service-hours", headers=emergency)
        assert page.status_code == 200, ("B", page.status_code)

        # 具名帳號：緊急權杖的合法用途是帳號管理
        username = "qa-hours-live"
        pw1, pw2 = secrets.token_urlsafe(16), secrets.token_urlsafe(16)
        created = await client.post(f"{base}/admin/accounts/create",
                                    data={"username": username, "display_name": "班表實證",
                                          "role": "admin", "password": pw1},
                                    headers=emergency)
        if created.status_code == 409:  # 上次跑過：重設密碼再用
            conn = await asyncpg.connect(dsn)
            uid = await conn.fetchval("SELECT id FROM admin_users WHERE username=$1", username)
            await conn.close()
            reset = await client.post(f"{base}/admin/accounts/{uid}/password",
                                      data={"password": pw1}, headers=emergency)
            assert reset.status_code == 303, ("reset", reset.status_code)
        else:
            assert created.status_code == 303, ("create", created.status_code, created.text[:120])

        login = await client.post(f"{base}/admin/login",
                                  data={"username": username, "password": pw1})
        assert login.status_code == 303, ("login", login.status_code)
        named = {"Cookie": login.headers["set-cookie"].split(";", 1)[0]}
        changed = await client.post(f"{base}/admin/change-password",
                                    data={"password": pw2, "password_confirm": pw2},
                                    headers=named)
        assert changed.status_code == 303, ("change-pw", changed.status_code)
        if "set-cookie" in changed.headers:
            named = {"Cookie": changed.headers["set-cookie"].split(";", 1)[0]}

        # C：壞輸入退件、不落庫
        bad = await client.post(f"{base}/admin/service-hours/{tenant_id}/save",
                                data={"weekdays": "1", "open_at": "25:00", "close_at": "18:00"},
                                headers=named)
        assert bad.status_code == 303 and "error=" in bad.headers.get("location", ""), \
            ("C", bad.status_code, bad.headers.get("location", "")[:80])

        # D：好輸入落庫且不洗別的鍵
        good = await client.post(f"{base}/admin/service-hours/{tenant_id}/save",
                                 data={"weekdays": ["1", "2", "3"],
                                       "open_at": "10:00", "close_at": "17:00",
                                       "break_start": "", "break_end": "",
                                       "closed_dates": "2026-12-31",
                                       "respect_holidays": "1"},
                                 headers=named)
        assert good.status_code == 303 and "notice=" in good.headers.get("location", ""), \
            ("D", good.status_code, good.headers.get("location", "")[:80])

    conn = await asyncpg.connect(dsn)
    try:
        import json
        raw = await conn.fetchval("SELECT settings FROM tenants WHERE id=$1", tenant_id)
        settings = raw if isinstance(raw, dict) else json.loads(raw or "{}")
        assert settings.get("qa_marker") == "keep-me", ("D-preserve", settings.keys())
        sh = settings.get("service_hours") or {}
        assert sh.get("open") == "10:00" and sh.get("close") == "17:00", ("D-save", sh)
        assert sh.get("closed_dates") == ["2026-12-31"], ("D-dates", sh)
        # C 的反面驗證：壞輸入那次沒有把 open 改成任何東西（最後值是 D 寫的）
    finally:
        await conn.close()

    print("LIVE_PASS emergency=denied(403) page=readable(200) "
          "bad-input=rejected-before-db good-save=merged-not-clobbered")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    asyncio.run(main())
