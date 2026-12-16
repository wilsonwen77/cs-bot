-- 041：工單事件、在線狀態、接手人記「人員 ID」，不只記顯示名稱（刀 B，團隊 2026-09-11「上面全要修」）
--
-- 存在理由：agent_presence.display_name、handoffs.assigned_agent_name、handoff_events.actor
-- 都是登入者當時的顯示名稱。兩個人同名（或改過名字）時，「我的帳號」頁把別人的工作
-- 算進自己頭上、工單上追不到是誰接的（Codex 異質審查 2026-09-10 指出）。
--
-- 三個欄位都是**可空的附加欄位**：舊資料沒有 ID，讀的人用名字後備（app/admin.py 的
-- my_account 先比 ID、再比名字）。不回填——舊資料的名字對應不到唯一的人，硬填會填錯。
-- 緊急救援權杖（EMERGENCY_ADMIN_TOKEN）沒有帳號列，user_id 留 NULL 是正確的。
--
-- 不加外鍵：admin_users 的列可能被停用但不會刪；而事件是稽核紀錄，人被刪了紀錄也要留著。

ALTER TABLE agent_presence ADD COLUMN IF NOT EXISTS user_id INTEGER;
ALTER TABLE handoffs       ADD COLUMN IF NOT EXISTS assigned_user_id INTEGER;
ALTER TABLE handoff_events ADD COLUMN IF NOT EXISTS actor_user_id INTEGER;

-- 「我的帳號」頁的查法：這個人在這些品牌的事件、手上的工單。
CREATE INDEX IF NOT EXISTS handoff_events_actor_user_idx ON handoff_events (actor_user_id, at DESC);
CREATE INDEX IF NOT EXISTS handoffs_assigned_user_idx ON handoffs (assigned_user_id) WHERE resolved_at IS NULL;
