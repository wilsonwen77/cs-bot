BEGIN;
CREATE TABLE IF NOT EXISTS admin_preview_requests (
    id UUID PRIMARY KEY,
    actor_key TEXT NOT NULL,
    actor_user_id BIGINT REFERENCES admin_users(id) ON DELETE SET NULL,
    tenant_id INT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    question_hash CHAR(64) NOT NULL,
    question_length INT NOT NULL CHECK(question_length BETWEEN 1 AND 500),
    status TEXT NOT NULL CHECK(status IN ('reserved','succeeded','failed')),
    model_used TEXT,
    latency_ms INT,
    error_code TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_admin_preview_actor_time
    ON admin_preview_requests(actor_key,created_at DESC);
CREATE INDEX IF NOT EXISTS idx_admin_preview_tenant_time
    ON admin_preview_requests(tenant_id,created_at DESC);
COMMIT;
