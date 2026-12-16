-- 客服機器人資料庫 schema
-- 需求：PostgreSQL 14+ 與 pgvector 擴充
--   CREATE EXTENSION IF NOT EXISTS vector;

CREATE EXTENSION IF NOT EXISTS vector;

-- ---------------------------------------------------------------
-- 知識庫：一份繁中為主的知識庫，靠跨語言 embedding 服務中英雙語
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS kb_documents (
    id          BIGSERIAL PRIMARY KEY,
    title       TEXT        NOT NULL,
    source_url  TEXT,                         -- 原始出處，回覆時可附給客戶
    category    TEXT,                         -- 退換貨 / 物流 / 付款 ...
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 切塊後的段落，檢索的最小單位
CREATE TABLE IF NOT EXISTS kb_chunks (
    id           BIGSERIAL PRIMARY KEY,
    document_id  BIGINT      NOT NULL REFERENCES kb_documents(id) ON DELETE CASCADE,
    chunk_index  INT         NOT NULL,
    content      TEXT        NOT NULL,
    -- embedding 維度需與所選模型一致；BGE-M3 = 1024，Qwen3-VL-2B = 2048
    embedding    vector(1024),
    token_count  INT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (document_id, chunk_index)
);

-- HNSW 索引：cosine 距離。知識庫小於百萬筆時 m=16 / ef_construction=64 足夠
CREATE INDEX IF NOT EXISTS idx_kb_chunks_embedding
    ON kb_chunks USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

CREATE INDEX IF NOT EXISTS idx_kb_chunks_document ON kb_chunks(document_id);

-- ---------------------------------------------------------------
-- 對話：網站與 LINE 共用同一張表，靠 (channel, external_user_id) 區分
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS conversations (
    id                BIGSERIAL PRIMARY KEY,
    channel           TEXT        NOT NULL,        -- 'line' | 'web'
    external_user_id  TEXT        NOT NULL,        -- LINE userId 或 web session id
    preferred_lang    TEXT        NOT NULL DEFAULT 'zh-TW',  -- 'zh-TW' | 'en'
    status            TEXT        NOT NULL DEFAULT 'bot',    -- 'bot' | 'handoff' | 'closed'
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (channel, external_user_id)
);

CREATE TABLE IF NOT EXISTS messages (
    id               BIGSERIAL PRIMARY KEY,
    conversation_id  BIGINT      NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role             TEXT        NOT NULL,        -- 'user' | 'assistant' | 'system'
    content          TEXT        NOT NULL,
    -- 可觀測性：每一輪的檢索與判斷結果都留檔，這是日後優化知識庫的唯一依據
    top_score        REAL,                        -- 重排序後最高分
    cited_chunk_ids  BIGINT[],                    -- 實際引用的段落
    model_used       TEXT,                        -- 'flash' | 'pro'
    handoff_reason   TEXT,                        -- 轉真人原因，NULL 表示沒轉
    latency_ms       INT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, created_at);

-- 轉真人佇列：客服人員的待辦清單
CREATE TABLE IF NOT EXISTS handoffs (
    id               BIGSERIAL PRIMARY KEY,
    conversation_id  BIGINT      NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    reason           TEXT        NOT NULL,
    transcript       TEXT        NOT NULL,        -- 完整對話脈絡，客服不用叫客戶重講
    lang             TEXT        NOT NULL,
    resolved_at      TIMESTAMPTZ,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_handoffs_open ON handoffs(created_at) WHERE resolved_at IS NULL;

-- ---------------------------------------------------------------
-- 檢索缺口分析：被轉真人的問題就是知識庫的缺口
-- ---------------------------------------------------------------
-- 注意：handoff_reason 與 top_score 記在「機器人的回覆」上，
-- 但我們想看的是「客戶問了什麼」，所以要往前找最近一則使用者訊息。
CREATE OR REPLACE VIEW v_knowledge_gaps AS
SELECT
    u.content            AS user_question,
    a.top_score,
    a.handoff_reason,
    c.preferred_lang,
    a.created_at
FROM messages a
JOIN conversations c ON c.id = a.conversation_id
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
