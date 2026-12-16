-- 客服在線狀態與工單接手權；全部為加法式遷移，可重複執行。
BEGIN;

CREATE TABLE IF NOT EXISTS agent_presence (
    session_id    UUID        NOT NULL,
    tenant_id     INT         NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    display_name  TEXT        NOT NULL DEFAULT '客服人員',
    status        TEXT        NOT NULL CHECK (status IN ('online', 'busy', 'offline')),
    logged_in_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (session_id, tenant_id)
);

CREATE INDEX IF NOT EXISTS idx_agent_presence_available
    ON agent_presence (tenant_id, status, last_seen_at DESC);

ALTER TABLE handoffs ADD COLUMN IF NOT EXISTS assigned_session_id UUID;
ALTER TABLE handoffs ADD COLUMN IF NOT EXISTS assigned_agent_name TEXT;
ALTER TABLE handoffs ADD COLUMN IF NOT EXISTS assigned_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_handoffs_open_assignment
    ON handoffs (assigned_session_id, created_at DESC)
    WHERE resolved_at IS NULL;

COMMIT;
