-- 顧客圖片的私有保存與人工檢視紀錄；原檔不置於公開靜態目錄。
BEGIN;
CREATE TABLE IF NOT EXISTS media_messages (
    id                  BIGSERIAL PRIMARY KEY,
    tenant_id           INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    conversation_id     BIGINT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    channel             TEXT NOT NULL CHECK (channel IN ('line', 'web')),
    external_message_id TEXT,
    media_type          TEXT NOT NULL CHECK (media_type = 'image'),
    content_type        TEXT,
    byte_size           BIGINT CHECK (byte_size IS NULL OR byte_size >= 0),
    storage_key         TEXT,
    status              TEXT NOT NULL DEFAULT 'received'
                            CHECK (status IN ('received', 'stored', 'failed', 'reviewed')),
    error_code          TEXT,
    reviewed_by         BIGINT REFERENCES admin_users(id) ON DELETE SET NULL,
    reviewed_at         TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (tenant_id, channel, external_message_id)
);
CREATE INDEX IF NOT EXISTS idx_media_messages_tenant_created
    ON media_messages(tenant_id, created_at DESC);
COMMIT;
