-- 內部知識修訂：提案、審核、發布與可撤回版本。
BEGIN;
CREATE TABLE IF NOT EXISTS knowledge_change_requests (
    id                    BIGSERIAL PRIMARY KEY,
    serial                TEXT UNIQUE,
    tenant_id             INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    target_chunk_id       BIGINT REFERENCES kb_chunks(id) ON DELETE RESTRICT,
    target_content_hash   TEXT,
    question              TEXT NOT NULL,
    proposed_answer       TEXT NOT NULL,
    reason                TEXT NOT NULL DEFAULT '',
    status                TEXT NOT NULL DEFAULT 'pending'
                              CHECK (status IN ('pending','published','rejected','rolled_back')),
    proposer_user_id      BIGINT REFERENCES admin_users(id) ON DELETE SET NULL,
    proposer_username     TEXT NOT NULL,
    reviewer_user_id      BIGINT REFERENCES admin_users(id) ON DELETE SET NULL,
    reviewer_username     TEXT,
    review_note           TEXT NOT NULL DEFAULT '',
    previous_content      TEXT,
    previous_embedding    vector(1024),
    previous_token_count  INTEGER,
    published_content     TEXT,
    published_embedding   vector(1024),
    published_token_count INTEGER,
    published_content_hash TEXT,
    published_chunk_id    BIGINT REFERENCES kb_chunks(id) ON DELETE SET NULL,
    published_document_id BIGINT REFERENCES kb_documents(id) ON DELETE SET NULL,
    published_version     INTEGER,
    rolled_back_version   INTEGER,
    rollback_user_id      BIGINT REFERENCES admin_users(id) ON DELETE SET NULL,
    rollback_username     TEXT,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    reviewed_at           TIMESTAMPTZ,
    published_at          TIMESTAMPTZ,
    rolled_back_at        TIMESTAMPTZ
);
ALTER TABLE knowledge_change_requests ADD COLUMN IF NOT EXISTS target_content_hash TEXT;
ALTER TABLE knowledge_change_requests ADD COLUMN IF NOT EXISTS published_content_hash TEXT;
ALTER TABLE knowledge_change_requests ADD COLUMN IF NOT EXISTS published_chunk_id BIGINT REFERENCES kb_chunks(id) ON DELETE SET NULL;
ALTER TABLE knowledge_change_requests ADD COLUMN IF NOT EXISTS published_version INTEGER;
ALTER TABLE knowledge_change_requests ADD COLUMN IF NOT EXISTS rolled_back_version INTEGER;
ALTER TABLE knowledge_change_requests ADD COLUMN IF NOT EXISTS rollback_user_id BIGINT REFERENCES admin_users(id) ON DELETE SET NULL;
ALTER TABLE knowledge_change_requests ADD COLUMN IF NOT EXISTS rollback_username TEXT;
ALTER TABLE knowledge_change_requests ADD COLUMN IF NOT EXISTS previous_embedding vector(1024);
ALTER TABLE knowledge_change_requests ADD COLUMN IF NOT EXISTS previous_token_count INTEGER;
ALTER TABLE knowledge_change_requests ADD COLUMN IF NOT EXISTS published_embedding vector(1024);
ALTER TABLE knowledge_change_requests ADD COLUMN IF NOT EXISTS published_token_count INTEGER;
CREATE INDEX IF NOT EXISTS idx_knowledge_changes_tenant_recent
    ON knowledge_change_requests(tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_knowledge_changes_pending
    ON knowledge_change_requests(created_at) WHERE status='pending';
COMMIT;
