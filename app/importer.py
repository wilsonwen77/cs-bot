"""後台的知識庫匯入。

存在理由：加完品牌還要下命令列才能灌內容，等於「品牌可持續增加」這個設計目標
只做了一半——只有會用終端機的人能加品牌。

設計取捨：
  - **重用 scripts/ 裡既有的切塊與抓取邏輯**，不重寫一份。
    切塊規則若在兩個地方各寫一次，遲早會分歧，
    到時候「命令列匯入的」與「後台匯入的」會切出不同的段落，
    而這種不一致極難察覺——檢索結果會莫名其妙變差。
  - WordPress 匯入要跑幾十次 embedding，同步做會讓瀏覽器等到逾時，
    所以丟背景執行，用 import_jobs 記錄進度讓後台查。
  - 進度只存在記憶體：這是內部工具，重啟服務等於進度歸零可以接受，
    換來不必為了顯示進度而多開一張表。
"""
from __future__ import annotations

import asyncio
import logging
import pathlib
import sys
import time
from dataclasses import dataclass, field

import httpx

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from . import cache                                    # noqa: E402
from .retrieval import embed, _to_pgvector             # noqa: E402

logger = logging.getLogger(__name__)


@dataclass
class ImportJob:
    tenant_id: int
    source: str
    status: str = "running"          # running | done | failed
    message: str = ""
    docs: int = 0
    chunks: int = 0
    started_at: float = field(default_factory=time.monotonic)

    @property
    def elapsed(self) -> int:
        return int(time.monotonic() - self.started_at)


# 每個品牌只留最近一次的匯入結果——後台只需要知道「上次匯得怎麼樣」
JOBS: dict[int, ImportJob] = {}


async def _write_document(
    conn, tenant_id: int, title: str, source_url: str | None,
    category: str, pieces: list[str],
) -> int:
    """寫入一份文件與它的段落。回傳段落數。"""
    doc_id = await conn.fetchval(
        """
        INSERT INTO kb_documents (tenant_id, title, source_url, category)
        VALUES ($1, $2, $3, $4) RETURNING id
        """,
        tenant_id, title, source_url, category,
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
    return len(pieces)


async def import_markdown(pool, tenant_id: int, title: str, text: str) -> ImportJob:
    """把貼上的 Markdown 直接匯入。內容短，同步做即可。"""
    from scripts.ingest import split_markdown          # 延遲載入，避免啟動時耦合

    job = ImportJob(tenant_id=tenant_id, source=f"貼上內容：{title}")
    JOBS[tenant_id] = job
    try:
        sections = split_markdown(text)
        if not sections:
            job.status, job.message = "failed", "內容是空的，沒有可匯入的段落"
            return job
        pieces = [
            f"{sec}\n{body}" if sec and sec != "總覽" else body
            for sec, body in sections
        ]
        async with pool.acquire() as conn:
            async with conn.transaction():
                n = await _write_document(
                    conn, tenant_id, title or "貼上的內容", None, "manual", pieces
                )
        job.docs, job.chunks = 1, n
        job.status = "done"
        job.message = f"已匯入 1 份文件、{n} 段"
    except Exception as exc:
        logger.exception("貼上內容匯入失敗")
        job.status, job.message = "failed", f"匯入失敗：{exc}"
    return job


async def import_wordpress(
    pool, tenant_id: int, site: str, types: str = "pages",
) -> ImportJob:
    """從 WordPress 匯入。要跑幾十次 embedding，呼叫端應丟背景執行。"""
    from scripts.ingest_wordpress import (             # 延遲載入
        DEFAULT_EXCLUDE_SLUGS, fetch_items, to_chunks,
    )

    base = site.rstrip("/")
    job = ImportJob(tenant_id=tenant_id, source=base)
    JOBS[tenant_id] = job
    try:
        collected: list[dict] = []
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            for kind in [t.strip() for t in types.split(",") if t.strip()]:
                collected.extend(await fetch_items(client, base, kind))

        skipped = [
            it for it in collected
            if it.get("slug", "").lower() in DEFAULT_EXCLUDE_SLUGS
        ]
        collected = [it for it in collected if it not in skipped]

        prepared = []
        for item in collected:
            title, link, pieces = to_chunks(item)
            if pieces:
                prepared.append((title, link, pieces))

        if not prepared:
            job.status = "failed"
            job.message = "抓不到任何有內容的頁面。請確認網址正確、且該站的 REST API 未被關閉。"
            return job

        async with pool.acquire() as conn:
            # 先刪同品牌同網站的舊資料，重跑不累積重複。
            # tenant_id 條件不可省——否則會刪掉別的品牌同網域的內容。
            await conn.execute(
                "DELETE FROM kb_documents WHERE tenant_id = $1 AND source_url LIKE $2",
                tenant_id, f"{base}%",
            )
            for title, link, pieces in prepared:
                async with conn.transaction():
                    job.chunks += await _write_document(
                        conn, tenant_id, title or link, link, "wordpress", pieces
                    )
                job.docs += 1

        job.status = "done"
        job.message = (
            f"已匯入 {job.docs} 份文件、{job.chunks} 段"
            + (f"（略過 {len(skipped)} 個功能頁）" if skipped else "")
        )
    except httpx.HTTPError as exc:
        logger.exception("WordPress 匯入失敗")
        job.status, job.message = "failed", f"連線失敗：{exc}"
    except Exception as exc:
        logger.exception("WordPress 匯入失敗")
        job.status, job.message = "failed", f"匯入失敗：{exc}"
    return job


async def finish(app, tenant_id: int) -> None:
    """匯入後的收尾：重建索引 + 讓該品牌的舊快取失效。

    少了這兩步，新內容檢索不到、而舊答案還會繼續被回出去——
    後者更糟，因為它附了出處，看起來比一般錯誤更可信。
    """
    try:
        await app.state.retriever.build_bm25_index()
        await cache.bump_version(app.state.pool, tenant_id)
    except Exception:
        logger.exception("匯入後重建索引失敗")


async def run_wordpress_job(app, tenant_id: int, site: str, types: str) -> None:
    """背景任務：匯入 + 收尾。"""
    await import_wordpress(app.state.pool, tenant_id, site, types)
    await finish(app, tenant_id)


def status_of(tenant_id: int) -> ImportJob | None:
    return JOBS.get(tenant_id)
