-- 標籤改名與停用（2026-09-05）
--
-- 後台原本只能「建立」標籤：打錯一個字就只能再建一個，舊的永遠留在清單上。
-- 標籤清單是分眾時要一眼掃過的東西，多幾個廢棄的就多幾次選錯的機會。
--
-- ## 為什麼是停用不是刪除
--
-- 刪掉一個標籤會連帶刪掉 member_tag_links 的那些列（ON DELETE CASCADE），
-- 也就是「誰身上有這個標籤」整批消失。那些連結是分眾條件的依據，而分眾條件
-- 決定誰會收到訊息——刪錯一個標籤的後果是一批人從此收不到他們該收的活動，
-- 而且沒有任何跡象。停用只是把它從「可以挑的清單」拿掉，連結原封不動，
-- 想恢復就把 is_active 改回來。
--
-- 真的要刪除的話，正確做法是先停用一段時間、確認沒有任何規則與活動還在用它，
-- 那是另一件事，這一刀不做。
--
-- ## 為什麼不能改 slug
--
-- 這張表刻意分成 slug 與 name 兩欄，理由寫在 024 的註解裡：自動貼標規則、
-- 分眾條件、短網址的活動標記寫的都是 slug。改 slug 會讓那些規則安靜失效——
-- 不會報錯，只是從此挑不到人。所以後台只准改 name（顯示名稱），
-- 而 app/member_tags.rename_tag 的簽名裡根本沒有 slug 這個參數。
ALTER TABLE member_tags
    ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE;

-- 後台列標籤時只想看還在用的那些。條件式索引而不是整欄索引：
-- 停用的標籤是少數，而查詢永遠只問「還在用的有哪些」。
CREATE INDEX IF NOT EXISTS member_tags_tenant_active_idx
    ON member_tags (tenant_id, category)
    WHERE is_active;
