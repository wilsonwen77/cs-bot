-- Additive, non-blocking indexes for tenant-scoped conversation browsing.
-- CONCURRENTLY avoids holding a write-blocking table lock on the live chat path.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_conversations_tenant_updated
    ON conversations(tenant_id, updated_at DESC, id DESC);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_conversations_tenant_id
    ON conversations(tenant_id, id DESC);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_messages_conversation_created_id
    ON messages(conversation_id, created_at, id);
