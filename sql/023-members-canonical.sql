-- members 升為顧客身分的唯一主表（2026-09-04，團隊 採納 Codex 審查建議）
--
-- 背景：022 建 members 時刻意不放姓名／電話，理由是「兩張可寫的個資主表
-- 必然 split-brain」。Codex 審查給的是另一個方向——不要迴避重疊，要收斂：
-- members 當 canonical，customer_profiles 降為相容層。團隊 拍板採納。
--
-- 為什麼這樣比較好：迴避重疊的版本雖然沒有雙寫問題，但「一個顧客」被拆成
-- 兩張表各存一半，任何要同時看身分與生命週期的查詢都得 JOIN，而分眾正是
-- 這種查詢。收斂之後只有一個地方是真相。
--
-- 遷移策略（非破壞性、可回滾）：
--   1. 把 customer_profiles 的欄位加到 members。
--   2. 把既有資料搬過去（既有列以 customer_profiles 為準，因為它才是舊真相）。
--   3. customer_profiles 表**保留不動**——不 DROP、不改。它變成休眠的歷史紀錄，
--      程式不再讀寫它（app/customer_profiles.py 的函式內部改指向 members，
--      對外介面一字不改，所以 admin.py 不必動）。
--      要回滾只需把那些函式改回去，資料還在原處。

ALTER TABLE members
    ADD COLUMN IF NOT EXISTS display_name        TEXT,
    ADD COLUMN IF NOT EXISTS picture_url         TEXT,
    -- LINE Get Profile 的快取時間戳。與 joined_at 分開：一個是「他何時成為
    -- 我們的人」，一個是「我們何時去問過 LINE 他長什麼樣」，語義不同。
    ADD COLUMN IF NOT EXISTS profile_fetched_at  TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS contact_phone       TEXT,
    ADD COLUMN IF NOT EXISTS contact_email       TEXT,
    ADD COLUMN IF NOT EXISTS contact_landline    TEXT,
    -- person | org_partner（刀 F 的歸戶線索：市話或機構名稱只能判「機構夥伴」）
    ADD COLUMN IF NOT EXISTS kind                TEXT,
    ADD COLUMN IF NOT EXISTS contact_at          TIMESTAMPTZ;

-- 同戶偵測要靠電話／email 對撞，沒有索引會全表掃。
CREATE INDEX IF NOT EXISTS members_contact_phone_idx
    ON members (tenant_id, contact_phone) WHERE contact_phone IS NOT NULL;
CREATE INDEX IF NOT EXISTS members_contact_email_idx
    ON members (tenant_id, contact_email) WHERE contact_email IS NOT NULL;

-- 搬既有資料。可重複執行：已經搬過的列，COALESCE 讓 members 既有值優先
-- （members 若已被新流程寫過，那是更新的真相，不該被舊快取蓋回去）。
INSERT INTO members (tenant_id, channel, external_user_id,
                     display_name, picture_url, profile_fetched_at,
                     contact_phone, contact_email, contact_landline, kind, contact_at,
                     joined_at, last_seen_at)
SELECT p.tenant_id, p.channel, p.external_user_id,
       p.display_name, p.picture_url, p.fetched_at,
       p.contact_phone, p.contact_email, p.contact_landline, p.kind, p.contact_at,
       -- 舊資料沒有加入時間，用「我們第一次看到他」當保守下界，
       -- 而不是用 NOW() 假裝他今天才來。
       COALESCE(p.contact_at, p.fetched_at, NOW()),
       COALESCE(p.contact_at, p.fetched_at, NOW())
  FROM customer_profiles p
ON CONFLICT (tenant_id, channel, external_user_id) DO UPDATE SET
    display_name       = COALESCE(members.display_name,       EXCLUDED.display_name),
    picture_url        = COALESCE(members.picture_url,        EXCLUDED.picture_url),
    profile_fetched_at = COALESCE(members.profile_fetched_at, EXCLUDED.profile_fetched_at),
    contact_phone      = COALESCE(members.contact_phone,      EXCLUDED.contact_phone),
    contact_email      = COALESCE(members.contact_email,      EXCLUDED.contact_email),
    contact_landline   = COALESCE(members.contact_landline,   EXCLUDED.contact_landline),
    kind               = COALESCE(members.kind,               EXCLUDED.kind),
    contact_at         = COALESCE(members.contact_at,         EXCLUDED.contact_at),
    updated_at         = NOW();
