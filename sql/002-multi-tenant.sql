-- 多租戶遷移：一個核心服務多個對外品牌
--
-- 設計原則：
--   1. tenant_id 下放到 kb_chunks（不只 kb_documents）——向量檢索直接在
--      chunks 上跑，若要 JOIN 才能取得租戶，過濾就可能被漏寫，那是跨品牌外洩。
--      冗餘一個欄位換取「隔離條件寫在最靠近查詢的地方」，值得。
--   2. messages / handoffs 不加 tenant_id，經 conversation 取得即可。
--      少一個要同步的欄位，就少一種不一致的可能（R32 最小代碼）。
--   3. 可重複執行。
--
-- 套用：
--   docker exec -i csbot-pg psql -U postgres -d csbot < sql/002-multi-tenant.sql

BEGIN;

-- ---------------------------------------------------------------
-- 租戶（對外品牌）
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS tenants (
    id                   SERIAL PRIMARY KEY,
    slug                 TEXT UNIQUE NOT NULL,          -- 'fit-notes'、'60b-news'
    name                 TEXT        NOT NULL,
    default_lang         TEXT        NOT NULL DEFAULT 'zh-TW',
    -- 每個品牌的知識庫內容不同，門檻必須各自校準，不可共用一個數字。
    -- NULL 表示沿用全域預設（settings.min_relevance_score）。
    min_relevance_score  REAL,
    -- 允許嵌入聊天視窗的網域白名單。空陣列＝不限制（僅適合開發）。
    allowed_origins      TEXT[]      NOT NULL DEFAULT '{}',
    -- 品牌覆寫：額外高風險關鍵字、自訂轉真人話術等
    settings             JSONB       NOT NULL DEFAULT '{}',
    is_active            BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------
-- 通道憑證：LINE 每個品牌一組，不再放 .env
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS tenant_channels (
    id           SERIAL PRIMARY KEY,
    tenant_id    INT         NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    kind         TEXT        NOT NULL,          -- 'web' | 'line' | 'news60b'
    -- LINE：{"destination": "U...", "channel_secret": "...", "channel_token": "..."}
    -- destination 是 LINE webhook payload 裡的 bot user id，用來反查是哪個品牌
    credentials  JSONB       NOT NULL DEFAULT '{}',
    is_active    BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (tenant_id, kind)
);

-- LINE 的 destination 必須全域唯一，否則無法反查品牌
CREATE UNIQUE INDEX IF NOT EXISTS idx_tenant_channels_line_destination
    ON tenant_channels ((credentials->>'destination'))
    WHERE kind = 'line' AND credentials->>'destination' IS NOT NULL;

-- ---------------------------------------------------------------
-- 既有資料表加租戶欄位
-- ---------------------------------------------------------------
ALTER TABLE kb_documents  ADD COLUMN IF NOT EXISTS tenant_id INT REFERENCES tenants(id) ON DELETE CASCADE;
ALTER TABLE kb_chunks     ADD COLUMN IF NOT EXISTS tenant_id INT REFERENCES tenants(id) ON DELETE CASCADE;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS tenant_id INT REFERENCES tenants(id) ON DELETE CASCADE;

-- 把既有資料歸到預設租戶，避免遷移後孤兒資料
INSERT INTO tenants (slug, name)
VALUES ('default', '預設品牌')
ON CONFLICT (slug) DO NOTHING;

UPDATE kb_documents  SET tenant_id = (SELECT id FROM tenants WHERE slug = 'default') WHERE tenant_id IS NULL;
UPDATE kb_chunks     SET tenant_id = (SELECT id FROM tenants WHERE slug = 'default') WHERE tenant_id IS NULL;
UPDATE conversations SET tenant_id = (SELECT id FROM tenants WHERE slug = 'default') WHERE tenant_id IS NULL;

-- 回填完才能設 NOT NULL——這是隔離的地基，不允許 NULL 漏網
ALTER TABLE kb_documents  ALTER COLUMN tenant_id SET NOT NULL;
ALTER TABLE kb_chunks     ALTER COLUMN tenant_id SET NOT NULL;
ALTER TABLE conversations ALTER COLUMN tenant_id SET NOT NULL;

CREATE INDEX IF NOT EXISTS idx_kb_documents_tenant  ON kb_documents(tenant_id);
CREATE INDEX IF NOT EXISTS idx_kb_chunks_tenant     ON kb_chunks(tenant_id);
CREATE INDEX IF NOT EXISTS idx_conversations_tenant ON conversations(tenant_id);

-- ---------------------------------------------------------------
-- 對話唯一鍵改為含租戶
-- 原本 (channel, external_user_id) 全域唯一 → 不同品牌的同一個 LINE 使用者
-- 會被當成同一段對話，脈絡互相污染。
-- ---------------------------------------------------------------
ALTER TABLE conversations DROP CONSTRAINT IF EXISTS conversations_channel_external_user_id_key;
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'conversations_tenant_channel_user_key'
    ) THEN
        ALTER TABLE conversations
            ADD CONSTRAINT conversations_tenant_channel_user_key
            UNIQUE (tenant_id, channel, external_user_id);
    END IF;
END $$;

-- ---------------------------------------------------------------
-- 知識缺口 view 加上品牌欄位——多品牌後要分開看缺口，否則沒有意義
-- ---------------------------------------------------------------
-- 新增欄位會改變欄位順序，CREATE OR REPLACE 不允許，必須先刪
DROP VIEW IF EXISTS v_knowledge_gaps;
CREATE VIEW v_knowledge_gaps AS
SELECT
    t.slug               AS tenant,
    u.content            AS user_question,
    a.top_score,
    a.handoff_reason,
    c.preferred_lang,
    a.created_at
FROM messages a
JOIN conversations c ON c.id = a.conversation_id
JOIN tenants t       ON t.id = c.tenant_id
JOIN LATERAL (
    SELECT m2.content
    FROM messages m2
    WHERE m2.conversation_id = a.conversation_id
      AND m2.role = 'user'
      AND m2.id < a.id
    ORDER BY m2.id DESC
    LIMIT 1
) u ON TRUE
WHERE a.role = 'assistant'
  AND a.handoff_reason IS NOT NULL
ORDER BY a.created_at DESC;

COMMIT;
