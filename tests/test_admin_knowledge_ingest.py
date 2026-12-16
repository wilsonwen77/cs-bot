"""切片2 文件匯入待審區：後台 API 的權限、預覽、核可、退回 (ut-doc-ingest-docling-20261209).

這在驗什麼、為什麼重要：

app/admin_knowledge_ingest.py 是客服／管理員實際操作「預覽→核可→上線」的入口。
本檔用真 PostgreSQL 的隔離 schema + ASGI client 驗四件事：

  1. **列表＋預覽**：待審批次列得出來，單批次切塊看得到（allow）。
  2. **核可上線**：POST approve 把內容搬進 kb_chunks、並呼叫 BM25 重建（allow）。
  3. **退回不進庫**：POST reject 標記 rejected、kb_chunks 保持空（deny）。
  4. **品牌牆＋守門**：沒權限的帳號看不到別人品牌（deny）；缺 embedding 的批次
     核可被擋（mutation）。

沒有資料庫時走 tests/db_guard.py 的共用閘門。
"""
from __future__ import annotations

import sys
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi import FastAPI  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

import db_isolated_schema  # noqa: E402
from app import admin_knowledge_ingest  # noqa: E402
from app.admin_auth import Actor  # noqa: E402

WHAT = "文件匯入待審後台的權限、預覽、核可（含重建索引）與退回，"


def _vec(seed: float) -> str:
    return "[" + ",".join(f"{(seed + i * 1e-4):.6f}" for i in range(1024)) + "]"


class _Tenant:
    def __init__(self, tid, name, slug):
        self.id, self.name, self.slug = tid, name, slug


class _Tenants:
    def __init__(self, tenants):
        self._t = tenants

    def all(self):
        return list(self._t)


class _Retriever:
    def __init__(self):
        self.reindex_calls = 0

    async def build_bm25_index(self):
        self.reindex_calls += 1


class AdminIngestAPI(db_isolated_schema.IsolatedSchemaTestCase):
    WHAT = WHAT
    PREFIX = "adminingest"
    EXTRA_MIGRATIONS = ("043-kb-ingest-candidates.sql",)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            service_id = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"ai-{stamp}", f"匯入後台測試 {stamp}")
            self.tenant = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"ai-{stamp}", "匯入後台品牌", service_id)

        self.retriever = _Retriever()
        self.app = FastAPI()
        self.app.include_router(admin_knowledge_ingest.router)
        self.app.state.pool = self.pool
        self.app.state.tenants = _Tenants([_Tenant(self.tenant, "匯入後台品牌", "ai")])
        self.app.state.retriever = self.retriever

        self.admin = Actor(1, "admin", "管理員", "admin", frozenset())
        self.outsider = Actor(2, "amy", "小美", "agent", frozenset())  # 無此品牌

    async def _insert_batch(self, *, chunks=1, with_embedding=True):
        batch = uuid.uuid4()
        async with self.pool.acquire() as conn:
            for i in range(chunks):
                await conn.execute(
                    """
                    INSERT INTO kb_ingest_candidates
                        (tenant_id, batch_id, source_file, title, category,
                         chunk_index, content, embedding, token_count, status)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,
                            CASE WHEN $9 THEN $8::public.vector ELSE NULL END,$10,'pending')
                    """,
                    self.tenant, batch, "型錄.pdf", "測試型錄", "doc-import",
                    i, f"第{i}段內容", _vec(0.01 + i * 0.01), with_embedding, 10)
        return str(batch)

    def _client(self, actor):
        patches = [
            mock.patch.object(admin_knowledge_ingest, "_authed", lambda t: bool(t)),
            mock.patch.object(admin_knowledge_ingest, "actor_from_token",
                              lambda t: actor if t else None),
        ]
        for p in patches:
            p.start()
        self.addCleanup(lambda ps=patches: [p.stop() for p in ps])
        return AsyncClient(transport=ASGITransport(app=self.app),
                           base_url="http://t", cookies={"csbot_admin": "x"})

    async def _kb_count(self):
        return await self.pool.fetchval(
            "SELECT COUNT(*) FROM kb_chunks WHERE tenant_id=$1", self.tenant)

    async def test_list_preview_approve_reindex(self):
        batch = await self._insert_batch(chunks=2)
        async with self._client(self.admin) as c:
            r = await c.get("/admin/knowledge-ingest/batches")
            self.assertEqual(r.status_code, 200)
            ids = [b["batch_id"] for b in r.json()["batches"]]
            self.assertIn(batch, ids)

            r = await c.get(f"/admin/knowledge-ingest/batches/{batch}")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(len(r.json()["chunks"]), 2)

            self.assertEqual(await self._kb_count(), 0)  # 核可前不進庫
            r = await c.post(f"/admin/knowledge-ingest/batches/{batch}/approve")
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.json()["ok"])
            self.assertEqual(r.json()["chunks"], 2)

        self.assertEqual(await self._kb_count(), 2)          # 搬進庫
        self.assertEqual(self.retriever.reindex_calls, 1)    # 重建 BM25

    async def test_reject_keeps_kb_empty(self):
        batch = await self._insert_batch(chunks=1)
        async with self._client(self.admin) as c:
            r = await c.post(f"/admin/knowledge-ingest/batches/{batch}/reject")
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.json()["ok"])
        self.assertEqual(await self._kb_count(), 0)
        status = await self.pool.fetchval(
            "SELECT status FROM kb_ingest_candidates WHERE batch_id=$1",
            uuid.UUID(batch))
        self.assertEqual(status, "rejected")

    async def test_approve_missing_embedding_refused(self):
        batch = await self._insert_batch(chunks=1, with_embedding=False)
        async with self._client(self.admin) as c:
            r = await c.post(f"/admin/knowledge-ingest/batches/{batch}/approve")
            self.assertEqual(r.status_code, 400)
        self.assertEqual(await self._kb_count(), 0)
        self.assertEqual(self.retriever.reindex_calls, 0)

    async def test_non_admin_blocked(self):
        # 匯入知識＝決定機器人對顧客說什麼，限 admin（與 knowledge-import 同）。
        # 非 admin（客服）一律擋，連列表都看不到，更不能核可。
        batch = await self._insert_batch(chunks=1)
        async with self._client(self.outsider) as c:
            r = await c.get("/admin/knowledge-ingest/batches")
            self.assertEqual(r.status_code, 401)
            r = await c.get(f"/admin/knowledge-ingest/batches/{batch}")
            self.assertEqual(r.status_code, 401)
            r = await c.post(f"/admin/knowledge-ingest/batches/{batch}/approve")
            self.assertEqual(r.status_code, 401)
        self.assertEqual(await self._kb_count(), 0)

    async def test_unauthorized_without_cookie(self):
        # 不 patch auth：沒 cookie 應被擋（頁面導登入 / API 401）。
        async with AsyncClient(transport=ASGITransport(app=self.app),
                               base_url="http://t") as c:
            r = await c.get("/admin/knowledge-ingest/batches")
            self.assertEqual(r.status_code, 401)


if __name__ == "__main__":
    import unittest
    unittest.main()
