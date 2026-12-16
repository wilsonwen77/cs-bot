"""切片2：文件匯入待審區的核可／退回（taskId: ut-doc-ingest-docling-20261209）.

Docling worker 把文件解析→切塊→embed 後寫進 kb_ingest_candidates（待審表）。
本模組負責人工決策後的兩條路：

- publish_batch: 把一個批次的待審段落「原封不動」搬進 kb_documents/kb_chunks。
  刻意用 INSERT ... SELECT 直接複製已存的 embedding，不重算——
  人工審的是哪些段落、哪些向量，上線的就是同一份（預覽即上線）。
- reject_batch: 標記 rejected，永不進正式庫。

紅線：kb_ingest_candidates 不被 retrieval / BM25 讀取，因此核可前的內容
顧客絕對檢索不到。既有 app/knowledge_import.py 的直接匯入路徑不受影響。

本模組不呼叫任何 provider，也不喚醒封存的 background_provider_jobs 機制。
"""
from __future__ import annotations

import logging
from uuid import UUID

logger = logging.getLogger(__name__)


class IngestPublishError(ValueError):
    """核可／退回的前置條件不成立，訊息給人看。"""


async def list_batches(pool, *, tenant_id: int | None = None) -> list[dict]:
    """列出待審批次（依 batch 聚合）。給後台列表用。"""
    where = "WHERE tenant_id = $1" if tenant_id is not None else ""
    args = [tenant_id] if tenant_id is not None else []
    rows = await pool.fetch(
        f"""
        SELECT batch_id,
               MAX(tenant_id)                         AS tenant_id,
               MAX(source_file)                       AS source_file,
               MAX(title)                             AS title,
               MAX(category)                          AS category,
               COUNT(*)                               AS chunks,
               COUNT(*) FILTER (WHERE embedding IS NULL) AS missing_embedding,
               -- 批次狀態用明確優先序（不要 MIN(status) 的字母序，會把 pending 蓋掉）：
               -- 只要還有待審段落就算 pending；全核可才 approved；否則 rejected。
               CASE
                   WHEN COUNT(*) FILTER (WHERE status = 'pending')  > 0 THEN 'pending'
                   WHEN COUNT(*) FILTER (WHERE status = 'approved') > 0 THEN 'approved'
                   ELSE 'rejected'
               END                                    AS status,
               MIN(created_at)                        AS created_at
        FROM kb_ingest_candidates
        {where}
        GROUP BY batch_id
        ORDER BY MIN(created_at) DESC
        """,
        *args,
    )
    return [dict(r) for r in rows]


async def batch_chunks(pool, *, tenant_id: int, batch_id: UUID) -> list[dict]:
    """某批次的段落內容（給預覽用，不含 embedding 本體以免過大）。"""
    rows = await pool.fetch(
        """
        SELECT chunk_index, content, token_count, status,
               (embedding IS NOT NULL) AS has_embedding
        FROM kb_ingest_candidates
        WHERE tenant_id = $1 AND batch_id = $2
        ORDER BY chunk_index
        """,
        tenant_id, batch_id,
    )
    if not rows:
        raise IngestPublishError("找不到這個批次，或它不屬於這個品牌。")
    return [dict(r) for r in rows]


async def publish_batch(pool, *, tenant_id: int, batch_id: UUID) -> dict:
    """把一個 pending 批次搬進正式知識庫。回傳 {document_id, chunks}。

    整個搬移包在一個交易裡：任一步失敗就整批不進去，不留半份知識。
    embedding 直接由 staging 複製，不重新計算。
    """
    async with pool.acquire() as conn:
        async with conn.transaction():
            # 先鎖住這個批次的列（FOR UPDATE 不能與聚合同用，所以取原始列、
            # 統計在 Python 端算），避免兩個核可同時搬同一批。
            locked = await conn.fetch(
                """
                SELECT title, category, source_file, status,
                       (embedding IS NULL) AS missing_embedding
                FROM kb_ingest_candidates
                WHERE tenant_id = $1 AND batch_id = $2
                FOR UPDATE
                """,
                tenant_id, batch_id,
            )
            if not locked:
                raise IngestPublishError("找不到這個批次，或它不屬於這個品牌。")
            pending = [r for r in locked if r["status"] == "pending"]
            if not pending:
                raise IngestPublishError("這個批次沒有待審段落（可能已核可或已退回）。")
            if any(r["missing_embedding"] for r in pending):
                raise IngestPublishError(
                    "這個批次有段落沒有向量（embedding 失敗），不能上線。"
                    "請重新匯入這份文件。")

            title = next((r["title"] for r in pending if r["title"]), None)
            category = next((r["category"] for r in pending if r["category"]), None)
            # 保留來源檔名（m3）：稽核或後台顯示文件來源時要找得到是哪份文件匯入的。
            source_file = next((r["source_file"] for r in pending if r["source_file"]), None)
            document_id = await conn.fetchval(
                "INSERT INTO kb_documents (tenant_id, title, source_url, category)"
                " VALUES ($1, $2, $3, $4) RETURNING id",
                tenant_id,
                title or "未命名文件",
                (f"file://{source_file}" if source_file else None),
                category or "doc-import",
            )
            # 直接複製 embedding（vector 對 vector），不經 Python、不重算。
            # chunk_index 在同一批次內唯一且連續，正好對上 kb_chunks 的
            # UNIQUE(document_id, chunk_index)。
            await conn.execute(
                """
                INSERT INTO kb_chunks
                    (tenant_id, document_id, chunk_index, content, embedding, token_count)
                SELECT tenant_id, $3, chunk_index, content, embedding, token_count
                FROM kb_ingest_candidates
                WHERE tenant_id = $1 AND batch_id = $2 AND status = 'pending'
                ORDER BY chunk_index
                """,
                tenant_id, batch_id, document_id,
            )
            moved = await conn.fetchval(
                """
                UPDATE kb_ingest_candidates
                SET status = 'approved', reviewed_at = NOW()
                WHERE tenant_id = $1 AND batch_id = $2 AND status = 'pending'
                """,
                tenant_id, batch_id,
            )
    count = int(str(moved).split()[-1]) if moved else len(pending)
    logger.info("文件匯入核可上線 tenant=%s batch=%s document=%s 段數=%s",
                tenant_id, batch_id, document_id, count)
    return {"document_id": document_id, "chunks": count}


async def reject_batch(pool, *, tenant_id: int, batch_id: UUID) -> dict:
    """退回一個 pending 批次：標記 rejected，不進正式庫。回傳 {rejected}。"""
    async with pool.acquire() as conn:
        result = await conn.execute(
            """
            UPDATE kb_ingest_candidates
            SET status = 'rejected', reviewed_at = NOW()
            WHERE tenant_id = $1 AND batch_id = $2 AND status = 'pending'
            """,
            tenant_id, batch_id,
        )
    rejected = int(str(result).split()[-1]) if result else 0
    if rejected == 0:
        raise IngestPublishError("這個批次沒有待審段落可退回。")
    logger.info("文件匯入退回 tenant=%s batch=%s 段數=%s", tenant_id, batch_id, rejected)
    return {"rejected": rejected}
