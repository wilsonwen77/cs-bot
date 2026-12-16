-- 回填的冪等檢查靠 member_events.source 的等值查詢（app/member_backfill.py）。
-- 沒有索引時每一筆待回填的訊息都要掃一次整張事件表——現在 220 筆感覺不出來，
-- 但事件表是 append-only 且會一直長，而回填這種事一定會被重跑。
--
-- 部分索引而不是整欄索引：只有回填的事件會用 source 做等值查找，
-- 其餘事件的 source 是 'campaign:12'、'journey:welcome' 這種標記，
-- 從來不是查詢條件。整欄索引等於為了一種查詢，讓每一次 webhook 寫入
-- 都多維護一份索引。
CREATE INDEX IF NOT EXISTS member_events_backfill_source_idx
    ON member_events (source)
    WHERE source LIKE 'backfill:%';
