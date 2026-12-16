-- 043-kb-ingest-candidates.sql
-- 切片2：Docling 文件匯入待審區（taskId: ut-doc-ingest-docling-20261209）
--
-- 目的：丟進來的文件解析後，chunk + embedding 先存這張「待審表」，
--       人工在後台核可後，才由 app/kb_ingest_publish.py 搬進 kb_documents/kb_chunks。
--
-- 紅線：app/retrieval.py 的向量召回與 BM25 建索引都不讀這張表，
--       因此待審內容在核可前絕對不會被顧客檢索到。
--
-- 套用：psql -f sql/043-kb-ingest-candidates.sql（pgvector 擴充已由 schema.sql 建立）

CREATE TABLE IF NOT EXISTS kb_ingest_candidates (
    id           BIGSERIAL PRIMARY KEY,
    tenant_id    INT          NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    batch_id     UUID         NOT NULL,
    source_file  TEXT         NOT NULL,
    title        TEXT         NOT NULL,
    category     TEXT         NOT NULL DEFAULT 'doc-import',
    chunk_index  INT          NOT NULL,
    content      TEXT         NOT NULL,
    -- 維度需與 kb_chunks 一致（BGE-M3 = 1024）
    embedding    vector(1024),
    token_count  INT,
    status       TEXT         NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'approved', 'rejected')),
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    reviewed_at  TIMESTAMPTZ,
    UNIQUE (batch_id, chunk_index)
);

CREATE INDEX IF NOT EXISTS idx_kb_ingest_candidates_tenant_status
    ON kb_ingest_candidates(tenant_id, status);

CREATE INDEX IF NOT EXISTS idx_kb_ingest_candidates_batch
    ON kb_ingest_candidates(batch_id);
