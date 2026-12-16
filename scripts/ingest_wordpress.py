"""從 WordPress 匯入知識庫。

走 WordPress 內建的 REST API（/wp-json/wp/v2/），已發布的頁面與文章不需要金鑰。
私密內容才需要 Application Password（--user / --app-password）。

為什麼抓「頁面」優先於「文章」：
    客服要的是常設資訊（運送說明、退換貨政策、常見問題），那通常是頁面；
    文章多半是時效性內容，拿來回答客服問題容易過期出錯。
    所以預設只抓頁面，要抓文章得明確指定。

用法：
    python scripts/ingest_wordpress.py https://example.com
    python scripts/ingest_wordpress.py https://example.com --types pages,posts
    python scripts/ingest_wordpress.py https://example.com --include faq,shipping,return
    python scripts/ingest_wordpress.py https://example.com --dry-run

重複執行是安全的：同一個網址的舊資料會先刪除再寫入，不會累積重複段落。
"""
from __future__ import annotations

import argparse
import asyncio
import html
import pathlib
import re
import sys

import asyncpg
import httpx

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.config import settings                       # noqa: E402
from scripts.script_db_guard import guard_script_database
from app.retrieval import embed, _to_pgvector         # noqa: E402
from scripts.ingest import split_by_length, resolve_tenant   # noqa: E402

# 這些區塊對客服沒有價值，反而會污染檢索結果
_DROP_BLOCKS = re.compile(
    r"<(script|style|nav|footer|form|noscript)[^>]*>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)
_TAG = re.compile(r"<[^>]+>")
_BLANKS = re.compile(r"\n{3,}")

# WooCommerce 的功能頁沒有可回答的內容（購物車、結帳、會員中心都是動態區塊），
# 匯進去只會污染檢索結果，讓「我要結帳」這種問句撈到一堆空殼頁面。
DEFAULT_EXCLUDE_SLUGS = {
    "cart", "shopping-cart", "checkout", "my-account", "shop",
    "wishlist", "order-tracking", "lost-password",
}


def html_to_text(raw: str) -> str:
    """把 WordPress 的 HTML 內容轉成純文字。

    不引入 BeautifulSoup —— WordPress 的 rendered content 結構單純，
    正則足夠且少一個相依套件（見 R32 最小代碼紀律）。
    """
    text = _DROP_BLOCKS.sub(" ", raw)
    # 區塊標籤換成換行，避免段落被黏成一整行
    text = re.sub(r"</(p|div|li|h[1-6]|tr|blockquote)>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = _TAG.sub("", text)
    text = html.unescape(text)
    text = "\n".join(line.strip() for line in text.splitlines())
    return _BLANKS.sub("\n\n", text).strip()


async def fetch_items(
    client: httpx.AsyncClient, base: str, kind: str, per_page: int = 100
) -> list[dict]:
    """分頁抓完某個內容型別。WordPress 單次上限 100 筆。"""
    items, page = [], 1
    while True:
        resp = await client.get(
            f"{base}/wp-json/wp/v2/{kind}",
            params={"per_page": per_page, "page": page, "status": "publish",
                    "_fields": "id,link,title,content,slug,modified"},
        )
        if resp.status_code == 400 and page > 1:
            break                      # WordPress 超出頁數時回 400，屬正常結束
        resp.raise_for_status()
        batch = resp.json()
        if not batch:
            break
        items.extend(batch)
        total_pages = int(resp.headers.get("X-WP-TotalPages", page))
        if page >= total_pages:
            break
        page += 1
    return items


def to_chunks(item: dict) -> tuple[str, str, list[str]]:
    """回傳 (標題, 網址, 段落列表)"""
    title = html.unescape(item.get("title", {}).get("rendered", "")).strip()
    body = html_to_text(item.get("content", {}).get("rendered", ""))
    link = item.get("link", "")
    if not body:
        return title, link, []
    # 標題併進每一段：切塊後段落仍需自帶主題，否則語意不完整
    pieces = split_by_length(body)
    return title, link, [f"{title}\n{p}" if title else p for p in pieces]


async def ingest(args) -> None:
    base = args.site.rstrip("/")
    includes = [s.strip().lower() for s in args.include.split(",") if s.strip()] if args.include else []

    auth = (args.user, args.app_password) if args.user and args.app_password else None
    async with httpx.AsyncClient(timeout=30, auth=auth, follow_redirects=True) as client:
        collected: list[dict] = []
        for kind in [t.strip() for t in args.types.split(",") if t.strip()]:
            try:
                found = await fetch_items(client, base, kind)
            except httpx.HTTPError as exc:
                print(f"  ⚠ 抓取 {kind} 失敗：{exc}")
                continue
            print(f"  {kind}：取得 {len(found)} 筆")
            collected.extend(found)

    excludes = DEFAULT_EXCLUDE_SLUGS | {
        s.strip().lower() for s in args.exclude.split(",") if s.strip()
    }
    skipped = [it for it in collected if it.get("slug", "").lower() in excludes]
    if skipped:
        collected = [it for it in collected if it.get("slug", "").lower() not in excludes]
        print(f"  排除功能頁 {len(skipped)} 筆：{', '.join(s.get('slug','') for s in skipped)}")

    if includes:
        before = len(collected)
        collected = [
            it for it in collected
            if any(k in (it.get("slug", "") + it.get("title", {}).get("rendered", "")).lower()
                   for k in includes)
        ]
        print(f"  依關鍵字篩選：{before} → {len(collected)} 筆")

    if not collected:
        print("沒有任何內容可匯入。")
        return

    prepared = []
    for item in collected:
        title, link, pieces = to_chunks(item)
        if pieces:
            prepared.append((title, link, pieces))

    total_chunks = sum(len(p) for _, _, p in prepared)
    print(f"\n準備匯入 {len(prepared)} 篇、共 {total_chunks} 段")

    if args.dry_run:
        for title, link, pieces in prepared[:10]:
            print(f"  [{len(pieces)} 段] {title}  ←  {link}")
        if len(prepared) > 10:
            print(f"  …其餘 {len(prepared) - 10} 篇略")
        print("\n（--dry-run：未寫入資料庫）")
        return

    guard_script_database(settings.database_url, script=__file__, writes=True)
    pool = await asyncpg.create_pool(settings.database_url)
    try:
        async with pool.acquire() as conn:
            tenant_id = await resolve_tenant(conn, args.tenant)
            print(f"  匯入至品牌：{args.tenant}")

            # 先清掉「這個品牌的」這個網站的舊資料。
            # 一定要同時比對 tenant_id——否則會刪掉別的品牌同網域的資料。
            deleted = await conn.fetchval(
                "DELETE FROM kb_documents WHERE tenant_id = $2 AND source_url LIKE $1 RETURNING 1",
                f"{base}%", tenant_id,
            )
            if deleted:
                print(f"  已清除本品牌下本站的舊資料")

            for title, link, pieces in prepared:
                async with conn.transaction():
                    doc_id = await conn.fetchval(
                        """
                        INSERT INTO kb_documents (tenant_id, title, source_url, category)
                        VALUES ($1, $2, $3, $4) RETURNING id
                        """,
                        tenant_id, title or link, link, "wordpress",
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
                print(f"  ✓ {title}（{len(pieces)} 段）")
    finally:
        await pool.close()

    print(f"\n完成，共匯入 {total_chunks} 段。")
    print("記得呼叫 POST /admin/reindex 重建 BM25 索引。")


def parse_args():
    p = argparse.ArgumentParser(description="從 WordPress 匯入客服知識庫")
    p.add_argument("site", help="WordPress 網址，例如 https://example.com")
    p.add_argument("--tenant", default="default",
                   help="要匯入哪個品牌的知識庫（品牌代稱）")
    p.add_argument("--types", default="pages",
                   help="要抓的內容型別，逗號分隔。預設 pages，可加 posts")
    p.add_argument("--include", default="",
                   help="只匯入標題或代稱含這些關鍵字的內容，逗號分隔")
    p.add_argument("--exclude", default="",
                   help="額外排除的頁面代稱，逗號分隔（購物車等功能頁已預設排除）")
    p.add_argument("--user", default="", help="WordPress 帳號（抓私密內容才需要）")
    p.add_argument("--app-password", default="", help="WordPress 應用程式密碼")
    p.add_argument("--dry-run", action="store_true", help="只顯示會匯入什麼，不寫入")
    return p.parse_args()


if __name__ == "__main__":
    asyncio.run(ingest(parse_args()))
