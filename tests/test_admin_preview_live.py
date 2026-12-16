"""Live isolated/public HTTP proof for the preview endpoint."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys

import asyncpg
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 找得到 db_guard
import db_guard
import live_guard
from app.admin_preview import question_hash

WHAT = "後台預覽端點的權限、Origin 檢查、PII 阻擋與快取不落地"


def _dsn() -> str:
    """走 db_guard：庫名保證以 _test 結尾。被驗的隔離伺服器也必須跑在同一個
    測試庫上（啟動時把 DATABASE_URL 指到 <庫名>_test），否則快照與清理會打錯庫。"""
    dsn = db_guard.database_url()
    if not dsn:
        raise SystemExit("找不到資料庫設定：請設 DATABASE_URL 或 CSBOT_TEST_DATABASE_URL。")
    return dsn


def load_env() -> None:
    for line in (Path(__file__).resolve().parents[1] / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


async def snapshot():
    conn = await asyncpg.connect(_dsn())
    try:
        # 表不在的時候先把話講清楚，不要讓 asyncpg 的
        # `relation "conversations" does not exist` 當成第一句錯誤——
        # 那句話沒有回答「所以我現在要做什麼」。
        await live_guard.require_tables(
            conn, ("conversations", "messages", "handoffs", "answer_cache"), WHAT)
        return tuple(await conn.fetchrow("""SELECT
          (SELECT count(*) FROM conversations)c,(SELECT count(*) FROM messages)m,
          (SELECT count(*) FROM handoffs)h,(SELECT count(*) FROM answer_cache)a,
          (SELECT COALESCE(sum(hit_count),0) FROM answer_cache)hits"""))
    finally:
        await conn.close()


async def main() -> None:
    load_env()
    base = os.environ.get("PREVIEW_TEST_URL", live_guard.DEFAULT_BASE)
    # 前置檢查（2026-09-09）：這支原本先跑 snapshot()，於是測試庫沒套遷移時
    # 第一個錯誤是 `relation "conversations" does not exist`——讀的人得自己
    # 一路推回「喔，這是要對著已載入 fixture 的隔離伺服器跑的」。
    live_guard.require_live_server(base, WHAT, "PREVIEW_TEST_URL")
    origin = os.environ.get("PREVIEW_TEST_ORIGIN", base)
    cookie = {"Cookie": "csbot_admin=" + os.environ["ADMIN_TOKEN"]}
    tenant_id = os.environ.get("PREVIEW_TEST_TENANT_ID", "21")
    before = await snapshot()
    marker_conn = await asyncpg.connect(_dsn())
    started_at = await marker_conn.fetchval("SELECT NOW()")
    await marker_conn.close()
    async with httpx.AsyncClient(timeout=35) as client:
        denied = await client.get(base + "/admin/preview")
        assert denied.status_code == 401
        page = await client.get(base + "/admin/preview", headers=cookie)
        assert page.status_code == 200 and page.headers.get("cache-control") == "no-store, private"
        no_origin = await client.post(base + "/admin/preview", headers=cookie,
                                      data={"tenant_id": tenant_id, "question": "你好"})
        assert no_origin.status_code == 403
        wrong_origin = await client.post(base + "/admin/preview", headers={**cookie, "Origin": "https://evil.example"},
                                         data={"tenant_id": tenant_id, "question": "你好"})
        assert wrong_origin.status_code == 403
        pii = await client.post(base + "/admin/preview", headers={**cookie, "Origin": origin},
                                data={"tenant_id": tenant_id, "question": "我的身分證是A123456789"})
        assert pii.status_code == 422
        missing = await client.post(base + "/admin/preview", headers={**cookie, "Origin": origin},
                                    data={"tenant_id": "2147483647", "question": "產品"})
        assert missing.status_code == 404
        product = await client.post(base + "/admin/preview", headers={**cookie, "Origin": origin},
                                    data={"tenant_id": tenant_id, "question": "產品"})
        assert product.status_code == 200 and "顧客可選的下一步" in product.text
        handoff = await client.post(base + "/admin/preview", headers={**cookie, "Origin": origin},
                                    data={"tenant_id": tenant_id, "question": "請轉人工"})
        assert handoff.status_code == 200
        assert "繼續問智能客服" in handoff.text and "確認聯絡客服" in handoff.text
        assert "已為您轉接真人客服專員" not in handoff.text
        assert "qa://" not in product.text + handoff.text
    after = await snapshot()
    assert before == after, (before, after)
    cleanup = await asyncpg.connect(_dsn())
    try:
        await cleanup.execute("""DELETE FROM admin_preview_requests
          WHERE actor_key='emergency-admin' AND tenant_id=$1 AND created_at >= $2
            AND question_hash=ANY($3::char(64)[])""",
          int(tenant_id), started_at, [question_hash("產品"), question_hash("請轉人工")])
    finally:
        await cleanup.close()
    print("PREVIEW_LIVE_PASS auth origin pii menu handoff sources business_mutation=zero")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    asyncio.run(main())
