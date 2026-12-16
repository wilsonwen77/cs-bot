-- 020：工單 AI 摘要（七刀之刀 E，團隊 核准；模型＝本機千問，零 API 費）
--
-- summary_model 一定要記：摘要是機器寫的，讀的人要知道是哪一顆模型的
-- 哪一天的話；品質閘沒過就三欄都空著——寧缺勿錯。

ALTER TABLE handoffs
    ADD COLUMN IF NOT EXISTS summary       TEXT,
    ADD COLUMN IF NOT EXISTS summary_at    TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS summary_model TEXT;
