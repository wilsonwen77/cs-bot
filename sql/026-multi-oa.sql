-- 一個品牌可以有多個 LINE 官方帳號（2026-09-05）
--
-- 團隊：「未來會有很多客戶，多 OA 現在就要規劃進去。」
-- 現在不做的代價：等到有資料再改，就是動一張正在寫入的表。
--
-- 兩個地方擋住多 OA：
--
--   1. tenant_channels 的 UNIQUE (tenant_id, kind)——一個品牌只能有一個 line 通道。
--
--   2. members 的 UNIQUE (tenant_id, channel, external_user_id)——這條比較隱蔽。
--      LINE 的 userId 只在同一個 Provider 內一致：同一個人加了同一 Provider 底下的
--      兩個官方帳號，拿到的是**同一個 userId**。以現有的鍵，他在 A 帳號的互動
--      會被寫進 B 帳號那一列——兩個帳號的會員資料互相污染，而且事後分不開。
--      （這正是 Codex 2026-09-04 審查 A1 留下的但書。）
--
-- 解法：給每一列一個「這是哪個官方帳號」的座標。
--   channel_account_id = 0 代表「這個通路只有一個帳號」——網站永遠是 0，
--   既有的 LINE 資料也留在 0，所以這次遷移不用搬任何一列。
--   Postgres 的唯一索引把 NULL 視為互不相同，所以這裡用 0 而不是 NULL，
--   否則同一個人可以被重複建立無數次。

-- ------------------------------------------------ tenant_channels：可以有很多個
ALTER TABLE tenant_channels
    -- 後台要能分辨兩個 OA 誰是誰。沒有這欄的話畫面上只有兩行一模一樣的「line」。
    ADD COLUMN IF NOT EXISTS label TEXT;

-- 舊的唯一鍵擋住第二個 LINE 帳號。改以「同一品牌內同一個 destination 只能註冊一次」
-- 為準——destination 是 LINE 給每個官方帳號的識別，本來就是這件事的自然鍵。
ALTER TABLE tenant_channels DROP CONSTRAINT IF EXISTS tenant_channels_tenant_id_kind_key;

CREATE UNIQUE INDEX IF NOT EXISTS tenant_channels_destination_idx
    ON tenant_channels (tenant_id, kind, (credentials->>'destination'))
    WHERE credentials->>'destination' IS NOT NULL;

-- destination 是 webhook 反查品牌的鑰匙，全站不可重複：
-- 兩個品牌填到同一個 destination，訊息會被路由到錯的品牌與錯的知識庫。
CREATE UNIQUE INDEX IF NOT EXISTS tenant_channels_destination_global_idx
    ON tenant_channels ((credentials->>'destination'))
    WHERE credentials->>'destination' IS NOT NULL AND is_active;

-- 沒有 destination 的通路（web）維持「一個品牌一個」。
CREATE UNIQUE INDEX IF NOT EXISTS tenant_channels_single_kind_idx
    ON tenant_channels (tenant_id, kind)
    WHERE credentials->>'destination' IS NULL;

-- ------------------------------------------------------- members：帳號座標
ALTER TABLE members
    ADD COLUMN IF NOT EXISTS channel_account_id INTEGER NOT NULL DEFAULT 0;

-- 舊唯一鍵換成含帳號座標的版本。順序刻意是「先建新的、再拆舊的」——
-- 中間那一瞬間有兩個鍵都成立，比「有一瞬間沒有任何鍵」安全：
-- 後者會讓併發寫入建出重複會員，而重複會員是事後幾乎修不回來的。
CREATE UNIQUE INDEX IF NOT EXISTS members_identity_idx
    ON members (tenant_id, channel, channel_account_id, external_user_id);

ALTER TABLE members DROP CONSTRAINT IF EXISTS members_tenant_id_channel_external_user_id_key;

-- 事件流也帶一份帳號座標：報表要能回答「這個官方帳號這個月增加幾個好友」，
-- 而 JOIN 回 members 拿不到「事件發生當下屬於哪個帳號」——
-- 人可以換帳號（封鎖 A 後加 B），歷史事件要留在原本的帳號底下。
ALTER TABLE member_events
    ADD COLUMN IF NOT EXISTS channel_account_id INTEGER NOT NULL DEFAULT 0;

CREATE INDEX IF NOT EXISTS member_events_account_time_idx
    ON member_events (tenant_id, channel_account_id, occurred_at DESC);
