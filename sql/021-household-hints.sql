-- 021：歸戶線索（七刀之刀 F・保守版）
--
-- 團隊 裁示：手機/email 相同→同一人；市話或機構名稱→只能判
-- 「統一機構夥伴」、需再向顧客確認身分；品牌牆絕對（歸戶不跨 tenant）。
--
-- 設計：零合併寫入——「同一人」是查詢時算出來的顯示關聯，不動任何列。
-- Codex 規劃審：自動合併一定會錯、沒有 undo 就不做 aggressive merge。

ALTER TABLE customer_profiles
    ADD COLUMN IF NOT EXISTS kind             TEXT,   -- person | org_partner
    ADD COLUMN IF NOT EXISTS contact_landline TEXT;
