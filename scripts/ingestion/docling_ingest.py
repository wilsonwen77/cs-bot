# -*- coding: utf-8 -*-
"""Docling 文件匯入 worker（taskId: ut-doc-ingest-docling-20261209）.

丟一份 PDF / DOCX / XLSX / PPTX → Docling 解析 → 切塊 → bge-m3 embed →
寫進 kb_ingest_candidates（待審表，status=pending）。

**不會**直接寫 kb_chunks：顧客端在人工核可前檢索不到任何內容。
核可／退回由 app/kb_ingest_publish.py 處理。

執行環境（刻意與正式服務隔離，避免把 torch 等帶進前線）：
    D:/cs-bot-docling-worker/.venv/Scripts/python.exe \
        D:/cs-bot/scripts/ingestion/docling_ingest.py <檔案> --tenant 21

依賴：docling、asyncpg、（讀 TEI bge-m3 用標準庫 urllib）。
設定來源：D:/cs-bot/.env 的 DATABASE_URL；TEI 端點預設 127.0.0.1:18080。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import urllib.request
import uuid
from pathlib import Path

try:  # Windows cp950 主控台中文輸出 → 強制 utf-8，避免 exit 120
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

EMBED_DIM = 1024
DEFAULT_TEI_URL = "http://127.0.0.1:18080"
MAX_TOKENS_PER_CHUNK = 500
MIN_CHARS_PER_CHUNK = 20


# ---------------- 設定 ----------------

def _load_database_url() -> str:
    env_url = os.environ.get("DATABASE_URL")
    if env_url:
        return env_url
    env_file = Path("D:/cs-bot/.env")
    if env_file.exists():
        text = env_file.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r"^\s*DATABASE_URL\s*=\s*(\S+)", text, re.MULTILINE)
        if m:
            return m.group(1).strip().strip('"').strip("'")
    raise SystemExit("找不到 DATABASE_URL（環境變數或 D:/cs-bot/.env）。")


def _tei_url() -> str:
    return os.environ.get("EMBED_BASE_URL", DEFAULT_TEI_URL).rstrip("/")


# ---------------- 解析 + 切塊 ----------------

def parse_and_chunk(file_path: str) -> list[dict]:
    """回傳 [{chunk_index, content, token_count, headings}]。"""
    p = Path(file_path)
    if not p.exists():
        raise SystemExit(f"找不到檔案：{file_path}")

    from docling.document_converter import DocumentConverter

    doc = DocumentConverter().convert(str(p)).document

    chunks: list[dict] = []
    try:
        from docling.chunking import HybridChunker

        chunker = HybridChunker(max_tokens=MAX_TOKENS_PER_CHUNK)
        for raw in chunker.chunk(doc):
            text = (raw.text or "").strip()
            if len(text) < MIN_CHARS_PER_CHUNK:
                continue
            headings = []
            meta = getattr(raw, "meta", None)
            if meta is not None:
                headings = list(getattr(meta, "headings", []) or [])
            chunks.append({
                "chunk_index": len(chunks),
                "content": text,
                "token_count": _approx_tokens(text),
                "headings": headings,
            })
    except Exception:  # HybridChunker 不可用 → 退回 markdown 段落切
        for para in [x.strip() for x in doc.export_to_markdown().split("\n\n")]:
            if len(para) < MIN_CHARS_PER_CHUNK:
                continue
            chunks.append({
                "chunk_index": len(chunks),
                "content": para,
                "token_count": _approx_tokens(para),
                "headings": [],
            })
    if not chunks:
        raise SystemExit("這份文件切不出任何內容。")
    return chunks


def _approx_tokens(text: str) -> int:
    cjk = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    return cjk + len([w for w in text.split() if w])


# ---------------- embed（複用現有 TEI bge-m3）----------------

def embed(text: str, timeout: int = 20) -> list[float]:
    req = urllib.request.Request(
        f"{_tei_url()}/embed",
        data=json.dumps({"inputs": text}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    raw = json.loads(urllib.request.urlopen(req, timeout=timeout).read())
    vec = raw[0] if isinstance(raw, list) and raw and isinstance(raw[0], list) else raw
    if not isinstance(vec, list) or len(vec) != EMBED_DIM:
        got = len(vec) if isinstance(vec, list) else type(vec).__name__
        raise SystemExit(f"embed 維度錯誤：預期 {EMBED_DIM}，得到 {got}")
    return [float(x) for x in vec]


def _to_pgvector(vec: list[float]) -> str:
    # 與 app/retrieval.py 的 _to_pgvector 同格式。
    return "[" + ",".join(f"{v:.6f}" for v in vec) + "]"


# ---------------- 寫入待審表 ----------------

async def write_staging(chunks: list[dict], *, tenant_id: int, title: str,
                        category: str, source_file: str) -> str:
    import asyncpg

    # C2 修正：所有 embed 都在交易「之外」先算完（同步網路 I/O 不可在交易內做，
    # 否則整段交易會持續數十秒到數分鐘、阻塞並占住連線）。交易只負責一次寫入。
    vectors = [_to_pgvector(embed(ch["content"])) for ch in chunks]

    batch_id = uuid.uuid4()
    dsn = _load_database_url()
    conn = await asyncpg.connect(dsn)
    try:
        # C1 修正：拒絕寫入不存在的品牌（打錯 --tenant 不該默默落到別品牌）。
        exists = await conn.fetchval(
            "SELECT 1 FROM tenants WHERE id = $1", tenant_id)
        if not exists:
            raise SystemExit(f"tenant_id={tenant_id} 不存在，拒絕寫入。請確認品牌。")
        async with conn.transaction():
            for ch, vec in zip(chunks, vectors):
                await conn.execute(
                    """
                    INSERT INTO kb_ingest_candidates
                        (tenant_id, batch_id, source_file, title, category,
                         chunk_index, content, embedding, token_count, status)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8::vector,$9,'pending')
                    """,
                    tenant_id, batch_id, source_file, title, category,
                    ch["chunk_index"], ch["content"], vec, ch["token_count"],
                )
    finally:
        await conn.close()
    return str(batch_id)


# ---------------- CLI ----------------

def main() -> int:
    ap = argparse.ArgumentParser(description="Docling 文件 → 待審知識庫")
    ap.add_argument("file", help="PDF / DOCX / XLSX / PPTX 檔案路徑")
    ap.add_argument("--tenant", type=int, required=True, help="品牌 tenant_id（UTTEC=21）")
    ap.add_argument("--title", default="", help="文件標題（預設用檔名）")
    ap.add_argument("--category", default="doc-import", help="分類標籤")
    args = ap.parse_args()

    title = args.title.strip() or Path(args.file).stem
    source_file = str(Path(args.file).resolve())

    print(f"解析中：{source_file}")
    chunks = parse_and_chunk(args.file)
    print(f"切塊：{len(chunks)} 段，開始 embed + 寫入待審表…")

    batch_id = asyncio.run(write_staging(
        chunks, tenant_id=args.tenant, title=title,
        category=args.category, source_file=source_file))

    print("=== 已寫入待審表（status=pending，顧客端尚看不到）===")
    print(f"batch_id：{batch_id}")
    print(f"段數：{len(chunks)}　品牌 tenant={args.tenant}　標題：{title}")
    print("下一步：到後台 /admin/knowledge-ingest 預覽並核可，核可後才上線。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
