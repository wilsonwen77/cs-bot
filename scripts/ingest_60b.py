"""從 60B 旗艦系統匯入站務頁到客服知識庫。

60B 的 `site_pages` 表每個站台有四種站務頁：about（關於我們）、membership（會員）、
privacy（隱私權）、copyright（著作權）——正好是客服最常被問的四類問題。

為什麼走 docker exec 而不是直接連資料庫：
    60B 的 PostgreSQL 容器沒有對主機開埠（只有容器內部 5432），
    這是正確的安全設定，不該為了匯入資料而打開它。
    用 docker exec 讀取是唯讀、不改動 60B 任何設定的做法。

用法：
    python scripts/ingest_60b.py --site-id 2 --tenant 60b-news
    python scripts/ingest_60b.py --site-id 2 --tenant 60b-news --dry-run
    python scripts/ingest_60b.py --list          # 先看有哪些站台

重複執行是安全的：同一個站台的舊資料會先刪除再寫入。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import subprocess
import sys

import asyncpg

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.config import settings                              # noqa: E402
from scripts.script_db_guard import guard_script_database
from app.retrieval import embed, _to_pgvector                # noqa: E402
from scripts.ingest import split_by_length, resolve_tenant   # noqa: E402
from scripts.ingest_wordpress import html_to_text            # noqa: E402

KIND_ZH = {
    "about": "關於我們",
    "membership": "會員說明",
    "privacy": "隱私權政策",
    "copyright": "著作權聲明",
}


def query_60b(container: str, sql: str) -> list[dict]:
    """在 60B 的資料庫容器裡跑唯讀查詢，取回 JSON。"""
    wrapped = f"SELECT coalesce(json_agg(t), '[]'::json) FROM ({sql}) t;"
    proc = subprocess.run(
        ["docker", "exec", container, "psql", "-U", "flagship", "-d", "flagship",
         "-t", "-A", "-c", wrapped],
        capture_output=True, text=True, encoding="utf-8",
    )
    if proc.returncode != 0:
        raise SystemExit(
            f"查詢 60B 資料庫失敗（容器 {container}）：\n{proc.stderr.strip()}\n"
            f"請確認容器名稱正確且正在執行：docker ps --filter name={container}"
        )
    return json.loads(proc.stdout.strip() or "[]")


def list_sites(container: str) -> None:
    rows = query_60b(container, """
        SELECT s.id, coalesce(s.country_code,'-') AS country,
               coalesce(s.language,'-') AS lang, coalesce(s.status,'-') AS status,
               (SELECT count(*) FROM site_pages p WHERE p.site_id = s.id) AS pages
          FROM flagship_sites s
         WHERE EXISTS (SELECT 1 FROM site_pages p WHERE p.site_id = s.id)
         ORDER BY s.id
    """)
    print(f"{'站台':>6} {'國別':>6} {'語言':>8} {'狀態':>8} {'站務頁':>6}")
    print("─" * 42)
    for r in rows:
        print(f"{r['id']:>6} {r['country']:>6} {r['lang']:>8} {r['status']:>8} {r['pages']:>6}")


async def ingest(args) -> None:
    pages = query_60b(args.container, f"""
        SELECT p.id, p.kind, p.title, p.body,
               s.country_code, s.language
          FROM site_pages p
          JOIN flagship_sites s ON s.id = p.site_id
         WHERE p.site_id = {int(args.site_id)}
         ORDER BY p.kind
    """)
    if not pages:
        raise SystemExit(f"站台 {args.site_id} 沒有任何站務頁。先用 --list 看有哪些站台。")

    prepared = []
    for p in pages:
        title = (p.get("title") or KIND_ZH.get(p["kind"], p["kind"])).strip()
        body = html_to_text(p.get("body") or "")
        if not body:
            print(f"  略過（無內容）：{title}")
            continue
        pieces = [f"{title}\n{x}" for x in split_by_length(body)]
        prepared.append((title, p["kind"], pieces))

    total = sum(len(x[2]) for x in prepared)
    print(f"\n站台 {args.site_id}（{pages[0].get('country_code')}／{pages[0].get('language')}）"
          f"：{len(prepared)} 頁、{total} 段")

    if args.dry_run:
        for title, kind, pieces in prepared:
            print(f"  [{len(pieces)} 段] {kind}：{title}")
        print("\n（--dry-run：未寫入資料庫）")
        return

    # source_url 用一個穩定可辨識的識別碼，讓重跑時能精準刪除本站台的舊資料
    marker = f"60b://site/{args.site_id}/"

    guard_script_database(settings.database_url, script=__file__, writes=True)
    pool = await asyncpg.create_pool(settings.database_url)
    try:
        async with pool.acquire() as conn:
            tenant_id = await resolve_tenant(conn, args.tenant)
            print(f"  匯入至品牌：{args.tenant}")

            deleted = await conn.fetchval(
                "DELETE FROM kb_documents WHERE tenant_id = $2 AND source_url LIKE $1 RETURNING 1",
                f"{marker}%", tenant_id,
            )
            if deleted:
                print("  已清除本站台的舊資料")

            for title, kind, pieces in prepared:
                async with conn.transaction():
                    doc_id = await conn.fetchval(
                        """
                        INSERT INTO kb_documents (tenant_id, title, source_url, category)
                        VALUES ($1, $2, $3, $4) RETURNING id
                        """,
                        tenant_id, title, f"{marker}{kind}", "60b",
                    )
                    for i, content in enumerate(pieces):
                        vec = await embed(content)
                        await conn.execute(
                            """
                            INSERT INTO kb_chunks
                                (tenant_id, document_id, chunk_index, content, embedding, token_count)
                            VALUES ($1, $2, $3, $4, $5::vector, $6)
                            """,
                            tenant_id, doc_id, i, content, _to_pgvector(vec), len(content),
                        )
                print(f"  ✓ {kind}：{title}（{len(pieces)} 段）")
    finally:
        await pool.close()

    print(f"\n完成，共匯入 {total} 段。")
    print("記得重建索引（後台按鈕，或帶 X-Admin-Token 呼叫 /admin/reindex）。")


def parse_args():
    p = argparse.ArgumentParser(description="從 60B 匯入站務頁到客服知識庫")
    p.add_argument("--site-id", type=int, help="要匯入哪個站台")
    p.add_argument("--tenant", default="60b-news", help="匯入到哪個客服品牌")
    p.add_argument("--container", default="flagship60b-db-1", help="60B 資料庫容器名稱")
    p.add_argument("--list", action="store_true", help="列出有站務頁的站台")
    p.add_argument("--dry-run", action="store_true", help="只顯示會匯入什麼，不寫入")
    return p.parse_args()


if __name__ == "__main__":
    a = parse_args()
    if a.list:
        list_sites(a.container)
    elif a.site_id is None:
        raise SystemExit("請指定 --site-id，或用 --list 先看有哪些站台。")
    else:
        asyncio.run(ingest(a))
