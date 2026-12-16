-- 018：轉真人去重與催促計數（團隊 2026-09-03 核准七刀之刀 A）
--
-- 實據：同一位顧客一天內可以按出 3 張工單（Uf29be4ffc…，2026-09-03 實查），
-- 每張都寄一封通知——客服信箱被炸，隊列被同一個人佔三格。
-- 改法：同身份（tenant×channel×external_user_id）已有未結單時不再建新單，
-- 在原單上累計催促次數；通知按節流規則寄。
--
-- escalation_count 從 1 起算：第一張單本身就是第一次發起。

ALTER TABLE handoffs
    ADD COLUMN IF NOT EXISTS escalation_count  INT NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS last_escalated_at TIMESTAMPTZ;
