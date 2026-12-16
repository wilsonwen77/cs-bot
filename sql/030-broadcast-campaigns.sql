-- 群發活動（2026-09-05）
--
-- 一檔群發從草稿到送完的完整生命週期都留在這一列裡：
-- 誰建的、發給哪一群（存條件不是存名單）、內容是什麼、誰審的、
-- 送出去幾筆失敗幾筆。
--
-- 為什麼存「條件」而不是「名單」：名單會過期。從按下建立到真的送出中間，
-- 有人封鎖了、有人剛加進來。存條件的話，送出那一刻重新解析，
-- 發給的才是當下真的符合的人；存名單則是發給「上週符合的人」，
-- 而其中有些人已經明確表示不想再收到訊息了。
--
-- 為什麼要 approved_by 與 approved_at：群發送出去收不回來。
-- 出事時第一個要問的是「誰按的、什麼時候按的」，這兩欄就是答案。
-- 規格 §7 的「發送前審核」真正的價值也不是流程儀式，而是讓「寫內容」與
-- 「按送出」變成兩次分開的動作——同一個人隔十分鐘再看一次自己寫的東西，
-- 是最便宜的品管。

CREATE TABLE IF NOT EXISTS broadcast_campaigns (
    id                 BIGSERIAL   PRIMARY KEY,
    tenant_id          INTEGER     NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    -- 用哪一個官方帳號發。一個品牌可以有多個 OA（sql/026），
    -- 而「用哪個帳號發」會決定顧客看到的是誰，不能事後才想。
    channel_account_id INTEGER     NOT NULL DEFAULT 0,
    name               TEXT        NOT NULL,
    -- draft | approved | sending | sent | failed | cancelled
    status             TEXT        NOT NULL DEFAULT 'draft',
    criteria           JSONB       NOT NULL,
    messages           JSONB       NOT NULL,

    created_by         TEXT        NOT NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    approved_by        TEXT,
    approved_at        TIMESTAMPTZ,
    started_at         TIMESTAMPTZ,
    finished_at        TIMESTAMPTZ,

    sent_count         INTEGER     NOT NULL DEFAULT 0,
    failed_count       INTEGER     NOT NULL DEFAULT 0,
    last_error         TEXT,

    -- 排程用。NULL＝人工按送出。
    scheduled_at       TIMESTAMPTZ
);

-- 後台清單一定是「這個品牌最近的活動」。
CREATE INDEX IF NOT EXISTS broadcast_campaigns_tenant_time_idx
    ON broadcast_campaigns (tenant_id, created_at DESC);

-- 排程器要問「有哪些排好時間、已審核、時候到了的」。
-- 部分索引：絕大多數活動都已經送完了，掃全表是浪費。
CREATE INDEX IF NOT EXISTS broadcast_campaigns_due_idx
    ON broadcast_campaigns (scheduled_at)
    WHERE status = 'approved' AND scheduled_at IS NOT NULL;

-- 每一次送給每一個人的結果。
--
-- 為什麼要逐筆記而不只記總數：成效漏斗的第一格是「送達」，而送達要對得到人
-- 才能接上後面的「點擊」與「轉換」。只記總數的話，我們永遠只知道
-- 「發了 200 則」，答不出「這 200 個人後來怎麼了」。
CREATE TABLE IF NOT EXISTS broadcast_deliveries (
    id           BIGSERIAL   PRIMARY KEY,
    campaign_id  BIGINT      NOT NULL REFERENCES broadcast_campaigns(id) ON DELETE CASCADE,
    member_id    BIGINT      NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    -- ok | failed | skipped（疲勞控制擋下、封鎖、不打擾時段）
    status       TEXT        NOT NULL,
    -- 被跳過時的原因要留著：這是之後回答「為什麼他沒收到」的唯一依據，
    -- 而那個問題一定會被問。
    reason       TEXT,
    delivered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- 同一檔活動對同一個人只能有一筆——重送保護的最後一道，
    -- 前面的狀態機若有漏洞，這裡會直接擋在資料庫層。
    UNIQUE (campaign_id, member_id)
);

CREATE INDEX IF NOT EXISTS broadcast_deliveries_member_time_idx
    ON broadcast_deliveries (member_id, delivered_at DESC);
