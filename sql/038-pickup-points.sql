-- 代購點／取貨據點（2026-09-04）
--
-- 「哪裡可以拿貨」「你們在哪」是另一個客服每天重複回答的問題。
-- 這張表讓它變成查得到的事實，並且讓顧客傳一個位置訊息就能拿到
-- 「離你最近的三個點」（app/pickup_points.nearest_points）。

CREATE TABLE IF NOT EXISTS pickup_points (
    id          BIGSERIAL   PRIMARY KEY,
    tenant_id   INTEGER     NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,

    -- 穩定代號，理由同 sql/037 product_cards.slug。
    slug        TEXT        NOT NULL,
    name        TEXT        NOT NULL CHECK (char_length(name) BETWEEN 1 AND 60),

    -- 地址是這張表最重要的一欄：座標會漏填，地址不會——顧客拿著地址
    -- 自己就找得到，拿著座標不行。所以它 NOT NULL，而座標是選填。
    address     TEXT        NOT NULL CHECK (char_length(address) BETWEEN 1 AND 200),
    phone       TEXT,

    -- ==================================================== 營業時間怎麼存（本刀的取捨）
    --
    -- 兩種存法各有致命傷：
    --   純文字（「週一至週五 09:00-18:00」）好填、好顯示、永遠不會顯示錯，
    --     但答不出「現在有沒有開」；
    --   結構化答得出來，但填起來很煩、很容易填錯，而填錯的班表會讓我們
    --     對顧客說「現在有開」然後他撲空——那比不回答糟得多。
    --
    -- 決定：**文字是主，結構化是選填的附加品，而且只用來回答「現在有沒有開」。**
    --
    --   hours_text  永遠是顯示給顧客看的那一段。它 NOT NULL 的變體是
    --               「可以留空，留空就不顯示這一行」——沒有人被迫為了填表
    --               而編一個不準的班表。
    --   hours       選填 JSONB，形狀**完全沿用 app/service_hours.py**
    --               （weekdays / open / close / breaks / closed_dates /
    --                respect_public_holidays / utc_offset_hours）。
    --               沿用而不是另立一套的理由：那個模組已經處理過午休切段、
    --               國定假日、台北時區與「設定壞掉就退回預設」，
    --               而客服班表跟門市班表本來就是同一個問題。
    --               再發明一份等於再犯一次它已經修好的每一個 bug。
    --
    -- 代價（明寫在這裡，因為它一定會發生）：兩欄可能漂移——
    -- 文字寫 09:00-18:00、JSONB 寫 10:00-19:00。此時顧客**看到的**是文字，
    -- 而「現在有沒有開」用的是 JSONB。我們選擇讓顯示端永遠只信文字，
    -- 因為那是人親手寫給顧客看的那一句；結構化只被允許回答一個是非題，
    -- 而且 hours 是 NULL 時 app/pickup_points.is_open_now 回 None
    -- （＝「不知道」），絕不猜。
    hours_text  TEXT,
    hours       JSONB,
    CONSTRAINT pickup_points_hours_is_object
        CHECK (hours IS NULL OR jsonb_typeof(hours) = 'object'),

    -- ---------------------------------------------------------------- 座標
    -- 選填：新開的點常常先有地址、過幾天才補座標。沒座標的點仍然
    -- 列得出來、搜尋得到，只是不參與「最近的幾個」排序。
    --
    -- 用 double precision 而不是 numeric：這兩個數字只拿去算距離，
    -- 不拿去對帳，而 Haversine 本來就是近似（見 app/pickup_points 的說明）。
    latitude    DOUBLE PRECISION CHECK (latitude  IS NULL OR latitude  BETWEEN  -90 AND  90),
    longitude   DOUBLE PRECISION CHECK (longitude IS NULL OR longitude BETWEEN -180 AND 180),

    -- 只填一半的座標是最危險的資料：(25.03, NULL) 會被任何「當作 0」的
    -- 程式放到幾內亞灣外海，然後它會贏得每一次「最近的點」比較——
    -- 因為那個點離所有人都一樣遠，而錯誤的答案看起來跟正確的一樣理直氣壯。
    -- 要嘛兩個都有，要嘛兩個都沒有。
    CONSTRAINT pickup_points_coords_both_or_neither
        CHECK ((latitude IS NULL) = (longitude IS NULL)),

    note        TEXT,
    sort_order  INTEGER     NOT NULL DEFAULT 100,
    -- 停用而不是刪除，理由同 sql/037：據點會臨時停業、也會再開。
    is_active   BOOLEAN     NOT NULL DEFAULT TRUE,

    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- 品牌牆，理由同 sql/037。
    UNIQUE (tenant_id, slug)
);

-- 「這個品牌還在營運的據點」是全部三種查詢（列出／關鍵字／最近）的第一步。
CREATE INDEX IF NOT EXISTS pickup_points_tenant_active_idx
    ON pickup_points (tenant_id, is_active, sort_order, id);

-- 增量欄位：做法沿用 sql/022 結尾，本刀新建，先留位置。
