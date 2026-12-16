"""知識庫匯入：把 FAQ / 產品文件切塊、算 embedding、寫進資料庫。

用法：
    python scripts/ingest.py data/faq.md
    python scripts/ingest.py data/          # 整個資料夾

切塊策略：優先用 Markdown 標題切，因為 FAQ 天然就是「一個標題一個問題」，
按標題切出來的段落語意最完整。標題下內容過長才再按字數切。
"""
from __future__ import annotations

import asyncio
import pathlib
import re
import sys

import asyncpg

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.config import settings          # noqa: E402
from scripts.script_db_guard import guard_script_database
from app.retrieval import embed, _to_pgvector   # noqa: E402

MAX_CHARS = 700       # 每段上限。中文一字約一 token，700 字約 700 token，適中
OVERLAP = 80          # 重疊字數，避免答案剛好被切在邊界上


def split_markdown(text: str) -> list[tuple[str, str]]:
    """回傳 [(section_title, content), ...]"""
    lines = text.splitlines()
    sections: list[tuple[str, list[str]]] = []
    current_title = "總覽"
    buffer: list[str] = []

    for line in lines:
        if re.match(r"^#{1,4}\s+", line):
            if buffer:
                sections.append((current_title, buffer))
            current_title = re.sub(r"^#{1,4}\s+", "", line).strip()
            buffer = []
        else:
            buffer.append(line)
    if buffer:
        sections.append((current_title, buffer))

    result = []
    for title, body_lines in sections:
        body = "\n".join(body_lines).strip()
        if not body:
            continue
        for piece in split_by_length(body):
            result.append((title, piece))
    return result


def split_by_length(text: str) -> list[str]:
    if len(text) <= MAX_CHARS:
        return [text]
    pieces, start = [], 0
    while start < len(text):
        end = min(start + MAX_CHARS, len(text))
        # 盡量切在句號、換行等自然邊界
        if end < len(text):
            for sep in ("\n\n", "。", "\n", ". "):
                idx = text.rfind(sep, start + MAX_CHARS // 2, end)
                if idx != -1:
                    end = idx + len(sep)
                    break
        pieces.append(text[start:end].strip())
        start = max(end - OVERLAP, end) if end >= len(text) else end - OVERLAP
    return [p for p in pieces if p]


async def resolve_tenant(conn, slug: str) -> int:
    """把品牌代稱換成 id。查不到就中止——寧可不匯入，也不要進錯品牌的知識庫。"""
    tenant_id = await conn.fetchval("SELECT id FROM tenants WHERE slug = $1", slug)
    if tenant_id is None:
        raise SystemExit(
            f"找不到品牌「{slug}」。先建立：\n"
            f"  INSERT INTO tenants (slug, name) VALUES ('{slug}', '品牌名稱');"
        )
    return tenant_id


async def ingest_file(pool, path: pathlib.Path, tenant_id: int) -> int:
    text = path.read_text(encoding="utf-8")
    chunks = split_markdown(text)
    if not chunks:
        print(f"  略過（無內容）：{path.name}")
        return 0

    async with pool.acquire() as conn:
        async with conn.transaction():
            doc_id = await conn.fetchval(
                """
                INSERT INTO kb_documents (tenant_id, title, source_url, category)
                VALUES ($1, $2, $3, $4) RETURNING id
                """,
                tenant_id, path.stem, None, path.parent.name,
            )
            for i, (section, content) in enumerate(chunks):
                full = f"{section}\n{content}" if section != "總覽" else content
                vec = await embed(full)
                await conn.execute(
                    """
                    INSERT INTO kb_chunks
                        (tenant_id, document_id, chunk_index, content, embedding, token_count)
                    VALUES ($1, $2, $3, $4, $5::vector, $6)
                    """,
                    tenant_id, doc_id, i, full, _to_pgvector(vec), len(full),
                )
    print(f"  匯入 {path.name}：{len(chunks)} 段")
    return len(chunks)


async def main() -> None:
    if len(sys.argv) < 2:
        print("用法：python scripts/ingest.py <檔案或資料夾> [品牌代稱]")
        print("      品牌代稱省略時為 default")
        sys.exit(1)

    target = pathlib.Path(sys.argv[1])
    tenant_slug = sys.argv[2] if len(sys.argv) > 2 else "default"
    files = (
        sorted(target.rglob("*.md")) if target.is_dir()
        else [target]
    )
    if not files:
        print("找不到任何 .md 檔案")
        sys.exit(1)

    guard_script_database(settings.database_url, script=__file__, writes=True)
    pool = await asyncpg.create_pool(settings.database_url)
    total = 0
    try:
        async with pool.acquire() as conn:
            tenant_id = await resolve_tenant(conn, tenant_slug)
        print(f"匯入至品牌：{tenant_slug}")
        for f in files:
            total += await ingest_file(pool, f, tenant_id)
    finally:
        await pool.close()

    print(f"\n完成，共匯入 {total} 段。")
    print("記得呼叫 POST /admin/reindex 重建 BM25 索引。")


if __name__ == "__main__":
    asyncio.run(main())
