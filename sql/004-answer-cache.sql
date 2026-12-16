-- 語意快取 + 知識庫版本號
--
-- 目的：常見問題（運費、退貨、付款…）佔客服流量的大宗，且答案長期不變。
--       每一次都跑「檢索 → 重排序 → LLM 生成 → 六道閘門」既慢又要付 API 費用。
--       把「已經通過全部閘門的成功回答」存起來，用問題的語意向量比對，
--       不同問法（「運費多少」「寄送要錢嗎」「多少錢免運」）可命中同一份答案。
--
-- 設計原則：
--   1. tenant_id 是安全邊界，不是分類欄位。
--      快取查詢一定要帶 tenant 過濾——跨品牌命中就是資料外洩，
--      而且比檢索層外洩更危險：快取的答案已經是成品，會被原封不動送給客戶。
--      所以這裡跟 kb_chunks 一樣把 tenant_id 直接寫在表上（不靠 JOIN 取得），
--      讓過濾條件寫在最靠近查詢的地方，無法被漏寫。
--   2. kb_version 讓知識庫更新後舊快取自動失效。
--      沒有這個欄位，改完 FAQ 之後機器人還會用舊答案回覆客戶——
--      那比答不出來更糟，因為客戶不會知道那是過期資訊。
--      失效採「比對版本號」而非「刪除」：更新知識庫只要 +1，
--      不必掃全表，也留下舊答案供事後比對（是誰在什麼版本答了什麼）。
--   3. 可重複執行。
--
-- 套用：
--   docker exec -i csbot-pg psql -U postgres -d csbot < sql/004-answer-cache.sql

BEGIN;

-- ---------------------------------------------------------------
-- 知識庫版本號：每個品牌一列
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS kb_versions (
    tenant_id   INT         PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
    version     INT         NOT NULL DEFAULT 0,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 既有品牌補上版本列，避免「查不到版本」變成要在程式裡處理的特例
INSERT INTO kb_versions (tenant_id)
SELECT id FROM tenants
ON CONFLICT (tenant_id) DO NOTHING;

-- ---------------------------------------------------------------
-- 語意快取
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS answer_cache (
    id                  BIGSERIAL   PRIMARY KEY,
    -- 安全邊界。ON DELETE CASCADE：品牌刪掉，它的快取答案不可以留下來。
    tenant_id           INT         NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    question            TEXT        NOT NULL,
    -- 維度必須與 kb_chunks.embedding 一致（BGE-M3 = 1024）。
    -- 兩者用同一個 embedding 服務算出來，換模型時要一起重建。
    question_embedding  vector(1024),
    answer              TEXT        NOT NULL,
    -- 來源網址陣列，原樣回給客戶（與 Reply.sources 同格式）
    sources             JSONB       NOT NULL DEFAULT '[]',
    -- 當初引用了哪些段落。知識庫改版後可用來判斷「這題受不受影響」
    cited_chunk_ids     BIGINT[]    NOT NULL DEFAULT '{}',
    -- 寫入當下的知識庫版本。與 kb_versions.version 不符即視同失效。
    kb_version          INT         NOT NULL DEFAULT 0,
    hit_count           INT         NOT NULL DEFAULT 0,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_used_at        TIMESTAMPTZ
);

-- 品牌過濾索引。所有查詢都必帶 tenant_id，這是最常用的條件。
CREATE INDEX IF NOT EXISTS idx_answer_cache_tenant
    ON answer_cache(tenant_id);

-- 版本失效掃描用（清理舊版本快取）
CREATE INDEX IF NOT EXISTS idx_answer_cache_tenant_version
    ON answer_cache(tenant_id, kb_version);

-- HNSW 向量索引：cosine 距離，與 kb_chunks 同參數。
-- 注意：HNSW 本身不含 tenant 條件，隔離是靠 SQL 的 WHERE tenant_id = $n 保證的，
-- 索引只負責加速。任何少了那個 WHERE 的查詢都是外洩，不可以只依賴索引。
CREATE INDEX IF NOT EXISTS idx_answer_cache_embedding
    ON answer_cache USING hnsw (question_embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- 同一品牌的同一句問法只留一份。
-- 用 md5(question) 而非 question 本身建唯一索引：問句可能很長，
-- B-tree 索引鍵有 2704 bytes 上限，長問句會直接讓寫入失敗。
CREATE UNIQUE INDEX IF NOT EXISTS idx_answer_cache_tenant_question
    ON answer_cache(tenant_id, md5(question));

COMMIT;

-- ---------------------------------------------------------------
-- 快取健檢（維運用，非程式相依）
-- ---------------------------------------------------------------
--   各品牌快取筆數、有效筆數與累積命中：
--     SELECT t.slug,
--            count(*)                                      AS 總筆數,
--            count(*) FILTER (WHERE a.kb_version = v.version) AS 有效筆數,
--            sum(a.hit_count)                              AS 累積命中
--       FROM answer_cache a
--       JOIN tenants t     ON t.id = a.tenant_id
--       JOIN kb_versions v ON v.tenant_id = a.tenant_id
--      GROUP BY t.slug;
--
--   清掉過期版本（可安全執行，資料可用 warm_cache 重建）：
--     DELETE FROM answer_cache a USING kb_versions v
--      WHERE v.tenant_id = a.tenant_id AND a.kb_version <> v.version;
