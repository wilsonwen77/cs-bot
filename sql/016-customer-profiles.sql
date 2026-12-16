-- 016：顧客個資快取（大頭照＋顯示名稱）
--
-- 存在理由：對話紀錄只有遮罩過的識別碼，客服看不出「這位是誰」。
-- LINE 的 Get Profile API 給得出顯示名稱與大頭照；打一次、存這裡，
-- 之後清單再長也不必每次渲染都去敲 LINE。
--
-- display_name / picture_url 允許 NULL：404（被封鎖、解除好友）也要記一筆
-- 「抓過了」的負快取，靠 fetched_at 控制多久後才准再試——
-- 否則同一批抓不到的帳號，每開一次頁就重敲一輪。
--
-- 個資注意：顯示名稱與頭像 URL 屬顧客個資；保存期限依全站 PII 政策（待定）。

CREATE TABLE IF NOT EXISTS customer_profiles (
    tenant_id        INT  NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    channel          TEXT NOT NULL,
    external_user_id TEXT NOT NULL,
    display_name     TEXT,
    picture_url      TEXT,
    fetched_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, channel, external_user_id)
);
