"""切片2 文件匯入待審區：核可／退回的資料庫行為 (ut-doc-ingest-docling-20261209).

這在驗什麼、為什麼重要：

app/kb_ingest_publish.py 是「人工核可才上線」這條紅線的落地點。Docling worker
把文件解析後寫進 kb_ingest_candidates（待審表），顧客端的 retrieval / BM25
都不讀這張表，所以核可前的內容不會外洩。本檔驗四件事：

  1. **核可才進庫**：publish 之前 kb_chunks 沒有這份內容（isolation / deny）；
     publish 之後逐段搬進 kb_documents + kb_chunks（allow）。
  2. **預覽即上線**：搬進去的 embedding 與 staging 完全相同（不重算、不漂移）。
  3. **退回不進庫**：reject 標記 rejected，kb_chunks 保持空（deny）。
  4. **半份不進庫**：有段落缺 embedding 時整批拒絕上線（mutation / 守門）。

全部在真 PostgreSQL 的隔離 schema 上跑，跑完 DROP SCHEMA CASCADE；
沒有資料庫時走 tests/db_guard.py 的共用閘門。
"""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import db_isolated_schema  # noqa: E402
from app import kb_ingest_publish  # noqa: E402

WHAT = "文件匯入待審區的核可／退回：核可才進庫、embedding 不漂移、退回與半份不進庫，"


def _vec(seed: float) -> str:
    """造一個確定性的 1024 維向量字面值，格式對齊 app/retrieval._to_pgvector。"""
    return "[" + ",".join(f"{(seed + i * 1e-4):.6f}" for i in range(1024)) + "]"


class DocIngestPublishDB(db_isolated_schema.IsolatedSchemaTestCase):
    WHAT = WHAT
    PREFIX = "docingest"
    EXTRA_MIGRATIONS = ("043-kb-ingest-candidates.sql",)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            service_id = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"ing-{stamp}", f"匯入測試服務 {stamp}")
            self.tenant = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"ing-{stamp}", "匯入測試品牌", service_id)

    async def _insert_candidate(self, batch_id, idx, content, *,
                                with_embedding=True, seed=0.01):
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO kb_ingest_candidates
                    (tenant_id, batch_id, source_file, title, category,
                     chunk_index, content, embedding, token_count, status)
                VALUES ($1,$2,$3,$4,$5,$6,$7,
                        CASE WHEN $9 THEN $8::public.vector ELSE NULL END,
                        $10,'pending')
                """,
                self.tenant, batch_id, "測試.pdf", "測試文件", "doc-import",
                idx, content, _vec(seed), with_embedding, len(content))

    async def _kb_chunk_count(self):
        return await self.pool.fetchval(
            "SELECT COUNT(*) FROM kb_chunks WHERE tenant_id=$1", self.tenant)

    async def test_publish_moves_and_preserves_embedding(self):
        batch = uuid.uuid4()
        await self._insert_candidate(batch, 0, "第一段內容", seed=0.02)
        await self._insert_candidate(batch, 1, "第二段內容", seed=0.05)

        # deny/isolation：核可前 kb_chunks 沒有這份內容。
        self.assertEqual(await self._kb_chunk_count(), 0)

        result = await kb_ingest_publish.publish_batch(
            self.pool, tenant_id=self.tenant, batch_id=batch)
        self.assertEqual(result["chunks"], 2)

        # allow：兩段都進了 kb_chunks，且順序與內容一致。
        rows = await self.pool.fetch(
            "SELECT chunk_index, content FROM kb_chunks WHERE tenant_id=$1 ORDER BY chunk_index",
            self.tenant)
        self.assertEqual([r["content"] for r in rows], ["第一段內容", "第二段內容"])

        # 預覽即上線：kb_chunks 的 embedding 與 staging 完全相同。
        staged = await self.pool.fetch(
            "SELECT chunk_index, embedding::text AS e FROM kb_ingest_candidates"
            " WHERE batch_id=$1 ORDER BY chunk_index", batch)
        live = await self.pool.fetch(
            "SELECT c.chunk_index, c.embedding::text AS e FROM kb_chunks c"
            " WHERE c.tenant_id=$1 ORDER BY c.chunk_index", self.tenant)
        self.assertEqual([r["e"] for r in staged], [r["e"] for r in live])

        # staging 標記 approved。
        statuses = await self.pool.fetch(
            "SELECT DISTINCT status FROM kb_ingest_candidates WHERE batch_id=$1", batch)
        self.assertEqual([r["status"] for r in statuses], ["approved"])

    async def test_reject_keeps_kb_empty(self):
        batch = uuid.uuid4()
        await self._insert_candidate(batch, 0, "要被退回的內容")
        result = await kb_ingest_publish.reject_batch(
            self.pool, tenant_id=self.tenant, batch_id=batch)
        self.assertEqual(result["rejected"], 1)
        self.assertEqual(await self._kb_chunk_count(), 0)
        status = await self.pool.fetchval(
            "SELECT status FROM kb_ingest_candidates WHERE batch_id=$1", batch)
        self.assertEqual(status, "rejected")

    async def test_missing_embedding_refused(self):
        batch = uuid.uuid4()
        await self._insert_candidate(batch, 0, "有向量的段", with_embedding=True)
        await self._insert_candidate(batch, 1, "缺向量的段", with_embedding=False)
        with self.assertRaises(kb_ingest_publish.IngestPublishError):
            await kb_ingest_publish.publish_batch(
                self.pool, tenant_id=self.tenant, batch_id=batch)
        # 守門：整批都不進庫，不留半份。
        self.assertEqual(await self._kb_chunk_count(), 0)

    async def test_unknown_batch_refused(self):
        with self.assertRaises(kb_ingest_publish.IngestPublishError):
            await kb_ingest_publish.publish_batch(
                self.pool, tenant_id=self.tenant, batch_id=uuid.uuid4())

    async def test_concurrent_publish_only_one_wins(self):
        # M3：真正的並發（兩個呼叫同時搶同一批）。FOR UPDATE 應讓其一成功、
        # 另一個在鎖釋放後看到沒有 pending 而拋錯，kb_chunks 只留一份、不重複上線。
        import asyncio
        batch = uuid.uuid4()
        await self._insert_candidate(batch, 0, "併發只能上一次")
        results = await asyncio.gather(
            kb_ingest_publish.publish_batch(self.pool, tenant_id=self.tenant, batch_id=batch),
            kb_ingest_publish.publish_batch(self.pool, tenant_id=self.tenant, batch_id=batch),
            return_exceptions=True,
        )
        ok = [r for r in results if isinstance(r, dict)]
        errs = [r for r in results if isinstance(r, kb_ingest_publish.IngestPublishError)]
        self.assertEqual(len(ok), 1, f"應只有一個成功，得到 {results}")
        self.assertEqual(len(errs), 1, f"另一個應拋 IngestPublishError，得到 {results}")
        self.assertEqual(await self._kb_chunk_count(), 1)

    async def test_double_publish_refused(self):
        batch = uuid.uuid4()
        await self._insert_candidate(batch, 0, "只能上線一次")
        await kb_ingest_publish.publish_batch(
            self.pool, tenant_id=self.tenant, batch_id=batch)
        # 二次核可：已 approved、沒有 pending，應拒絕（不會再加一份）。
        with self.assertRaises(kb_ingest_publish.IngestPublishError):
            await kb_ingest_publish.publish_batch(
                self.pool, tenant_id=self.tenant, batch_id=batch)
        self.assertEqual(await self._kb_chunk_count(), 1)


if __name__ == "__main__":
    import unittest
    unittest.main()
