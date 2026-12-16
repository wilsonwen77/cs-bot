-- 017：顧客留過的聯絡方式，掛到顧客個資上（團隊 2026-09-03 核准）
--
-- 資料來源不是 LINE API（隱私紅線拿不到），是顧客自己在轉真人留資流程
-- 打給我們的電話／email——之前只活在工單 transcript 的文字裡，
-- 客服要回電得去翻對話。掛到 customer_profiles 之後，顧客欄直接看得到。
--
-- 只收通過驗證的值（台灣手機／email 格式）；表單提示語、示範號碼進不來。

ALTER TABLE customer_profiles
    ADD COLUMN IF NOT EXISTS contact_phone TEXT,
    ADD COLUMN IF NOT EXISTS contact_email TEXT,
    ADD COLUMN IF NOT EXISTS contact_at    TIMESTAMPTZ;
