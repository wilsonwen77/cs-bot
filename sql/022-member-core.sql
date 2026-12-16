-- 會員核心：會員生命週期與事件流（2026-09-04）
--
-- 為什麼現在做這張表：
--   規格（LINE 品牌會員營運平台草案 §3、§4）要的東西可以分成兩類——
--   「欄位與事件」現在不記就永遠補不回來，「功能」任何時候加都來得及。
--   一位好友從哪個 QR code 進來、哪一天封鎖的、什麼時候同意了哪一版條款，
--   這些是**當下才存在的事實**；而「依來源分眾」這個功能兩年後做也一樣好用，
--   只要來源當初有記。所以這一刀只建地基，不建任何功能。
--
-- 為什麼事件流要獨立一張表：
--   規格 §4 列的十一個「自動貼標條件」（點擊選單、完成問卷、領優惠券、
--   從特定 QR 加入……）其實全部都是事件，不是功能。事件先存下來，
--   貼標規則之後補，而且可以**回溯套用到過去的事件**——反過來不行。
--
-- ⚠️ 與 customer_profiles 的分工（Codex 2026-09-04 審查 Major 3）：
--   customer_profiles（016/017/021）已經用同一組鍵存
--   display_name／picture_url／contact_phone／contact_email／kind／landline。
--   本表**刻意不重複那些欄位**——兩張可寫的個資主表必然 split-brain：
--   客服存了電話，會員表卻是空的，之後誰也說不清哪一份才對。
--   members 只存 customer_profiles 沒有的東西：來源、封鎖、活躍、同意版本。
--   要顯示姓名時 JOIN 過去（兩表同鍵，join 便宜）。
--   長期是否讓 members 吸收 customer_profiles 成為唯一主表，是另一個決定，
--   需要與 customer_profiles 的作者協調，不在本刀範圍。
--
-- 本刀也不開訂單／點數／等級／金額欄位——團隊 尚未確認訂單資料源，
-- 現在設計等於猜；需要時走 custom_fields 或另開 migration。

-- ---------------------------------------------------------------- members
CREATE TABLE IF NOT EXISTS members (
    id                BIGSERIAL   PRIMARY KEY,
    tenant_id         INTEGER     NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    channel           TEXT        NOT NULL,        -- 'line' | 'web'
    external_user_id  TEXT        NOT NULL,        -- LINE userId 或 web session id

    -- 來源與生命週期：這幾欄事後永遠算不出來，所以第一天就要有
    joined_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    join_source       TEXT,                        -- QR/廣告/官網…的來源參數原文
    is_blocked        BOOLEAN     NOT NULL DEFAULT FALSE,  -- unfollow 是瞬間事件
    blocked_at        TIMESTAMPTZ,
    -- 旗標的最後一次變更時間。背景任務完成順序不保證等於事件發生順序，
    -- 所以封鎖狀態只接受「比目前這筆更新的事件」——否則遲到的 unfollow
    -- 會把已經回來的人再標成封鎖（Codex 審查 Major 4）。
    block_state_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- 活躍判定：產業計價單位是「月活躍聯絡人」，所以它是一等公民不是附屬欄位
    last_seen_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- 合規：同意版本要在「同意的當下」記，事後補等於重新取得同意
    consent_version   TEXT,
    consent_at        TIMESTAMPTZ,

    custom_fields     JSONB       NOT NULL DEFAULT '{}'::jsonb,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- 規格 §3 的警語：LINE User ID 只在同一 Provider 內一致，
    -- 跨 Provider 多品牌合併不能只靠它。所以唯一鍵帶上 tenant 與 channel。
    -- Codex 審查 A1 的但書：若同一 tenant 之後要接多個 LINE Provider／OA，
    -- 這組鍵表達不了 Provider 邊界，屆時要補 provider_id 欄再擴唯一鍵。
    UNIQUE (tenant_id, channel, external_user_id)
);

-- 後台之後會用「這個品牌最近有互動的人」當預設清單，先把索引備好。
CREATE INDEX IF NOT EXISTS members_tenant_last_seen_idx
    ON members (tenant_id, last_seen_at DESC);
-- 分眾會問「還沒封鎖的人有誰」，部分索引比全表掃描省得多。
CREATE INDEX IF NOT EXISTS members_active_idx
    ON members (tenant_id) WHERE NOT is_blocked;

-- ---------------------------------------------------------- member_events
CREATE TABLE IF NOT EXISTS member_events (
    id           BIGSERIAL   PRIMARY KEY,
    member_id    BIGINT      NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    tenant_id    INTEGER     NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    channel      TEXT        NOT NULL,
    -- 'follow' | 'unfollow' | 'message' | 'menu_click' | 'form_submit' | ...
    -- 刻意不用 enum：新事件型別會一直長出來，改 enum 要 migration，
    -- 而漏記一種事件的代價遠大於欄位少一層約束。
    event_type   TEXT        NOT NULL,
    source       TEXT,                            -- 來源參數（QR 代碼、活動代號…）
    payload      JSONB       NOT NULL DEFAULT '{}'::jsonb,
    occurred_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 增量欄位：CREATE TABLE IF NOT EXISTS 對已存在的表不會補欄位，
-- 所以之後每次替 members 加欄都要在這裡補一行，讓早一步建過表的環境跟得上。
ALTER TABLE members
    ADD COLUMN IF NOT EXISTS block_state_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

-- 貼標規則之後要回溯掃描「某人做過什麼」，這是最主要的查詢形狀。
CREATE INDEX IF NOT EXISTS member_events_member_time_idx
    ON member_events (member_id, occurred_at DESC);
-- 統計會問「這個品牌這段期間有多少 follow」。
CREATE INDEX IF NOT EXISTS member_events_tenant_type_time_idx
    ON member_events (tenant_id, event_type, occurred_at DESC);
