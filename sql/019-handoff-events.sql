-- 019：工單事件流（七刀之刀 B，團隊 2026-09-03 核准）
--
-- 存在理由：「誰處理過」目前只有 assigned_agent_name 一個欄位——只記最後
-- 一個人；回覆、注記、催促、結案原因全部混在 transcript 文字裡，
-- 報表與回放都變成字串考古。事件流是 append-only 的稽核紀錄，
-- 一列一動作：誰、何時、做了什麼。
--
-- 顧客訊息刻意不進這張表：messages 已經是它們的家，渲染時間軸時合併即可，
-- 落兩份只會漂移。
--
-- resolution_status：結案不只是「結了」，還要記「怎麼結的」——
-- solved（已解決）/ no_response（顧客未回應）/ duplicate（重複單）/
-- transferred（轉出）/ needs_followup（待追蹤）。

CREATE TABLE IF NOT EXISTS handoff_events (
    id          BIGSERIAL PRIMARY KEY,
    handoff_id  BIGINT NOT NULL REFERENCES handoffs(id) ON DELETE CASCADE,
    at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    actor       TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN
                  ('created','claim','reply','note','reassign','escalate','resolve')),
    detail      TEXT
);

CREATE INDEX IF NOT EXISTS handoff_events_handoff_at_idx
    ON handoff_events(handoff_id, at);

ALTER TABLE handoffs
    ADD COLUMN IF NOT EXISTS resolution_status TEXT;
