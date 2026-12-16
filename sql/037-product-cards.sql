-- 商品介紹卡（2026-09-04）
--
-- 顧客問「你們有什麼產品」「這個多少錢」時，目前只回得出純文字。
-- LINE 的輪播（carousel）一次最多 10 張、每張有圖＋標題＋說明＋按鈕，
-- 那是介紹商品最好的形狀；缺的不是訊息組裝（app/line_messages.py 早就有了），
-- 而是**一份品牌自己說了算的商品清單**。這張表就是那份清單。
--
-- ============================================================ 這張表存在的理由
--
-- 只有一個：**價格必須有一個不是模型的來源。**
--
-- app/qwen_answer_quality.py 的 FORBIDDEN_FACT_RE 已經把
--     NT$ / $數字 / 數字元 / 數字%
-- 列為模型答案的紅線——只要生成的字裡出現價格形狀，整句話就被退掉。
-- 那條紅線擋得住「模型自己講價」，但擋不住「沒有地方查得到價格」：
-- 顧客還是會問，客服還是得一天回二十次。
--
-- 所以價格只能長在這裡。卡片組裝端（app/product_cards.py）唯一被允許的
-- 價格來源就是 price_min / price_max 這兩欄，沒填就是沒有價格可講，
-- 而不是換個說法猜一個。這一條在程式那層有測試釘著，在這裡有 CHECK 兜底。

CREATE TABLE IF NOT EXISTS product_cards (
    id           BIGSERIAL   PRIMARY KEY,
    tenant_id    INTEGER     NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,

    -- 程式與後台認人用的穩定代號；名字會被行銷改，slug 不會
    -- （理由同 sql/024 member_tags.slug、sql/031 journeys.slug）。
    slug         TEXT        NOT NULL,

    -- 卡片標題。40 是 LINE template 的 title 上限
    -- （line_messages.TEMPLATE_TITLE_MAX），不是我們訂的。
    -- 寫在資料庫是因為超長的標題會讓**整則訊息**被 LINE 退掉，
    -- 那時候顧客那頭什麼都沒有——寧可在後台存檔那一刻就存不進去。
    name         TEXT        NOT NULL CHECK (char_length(name) BETWEEN 1 AND 40),

    -- 一句話說明。LINE 的內文上限是 60（有標題或縮圖時），
    -- 但卡片上的內文是「說明 + 價格」兩段合起來算的，所以這裡放寬到 60
    -- 只當最後一道牆；真正會擋下來的是 app/product_cards.upsert_product，
    -- 它會把合成後的長度算給你看（差幾個字）。理由見該函式的說明。
    blurb        TEXT        NOT NULL CHECK (char_length(blurb) BETWEEN 1 AND 60),

    -- 卡片縮圖。LINE 只收 https，http 的圖不會報錯、它會安靜地不顯示
    -- （line_messages._check_url）。與其等顧客看到一張破圖，不如存不進來。
    image_url    TEXT        CHECK (image_url IS NULL OR image_url LIKE 'https://%'),

    -- 「看詳情」要連去哪。沒填也可以：那顆按鈕會變成 postback
    -- （點下去回到 webhook，免訊息費），詳見 app/product_cards.build_cards。
    link_url     TEXT        CHECK (link_url  IS NULL OR link_url  LIKE 'https://%'),

    -- ---------------------------------------------------------------- 價格
    -- 用 NUMERIC 不用 float：float 的 0.1 + 0.2 不等於 0.3，
    -- 而價格是會被顧客拿去對帳的數字，差一分錢就是客訴。
    --
    -- 兩欄都是 NULL＝這個商品沒有公開價。這是**合法且常見**的狀態
    -- （客製品、專案報價），不是資料沒填完。卡片這時就不出現價格那一行。
    --
    -- price_max 是選填：只填 min 表示「NT$1,280 起」，兩個都填是區間。
    price_min    NUMERIC(12, 2) CHECK (price_min IS NULL OR price_min >= 0),
    price_max    NUMERIC(12, 2) CHECK (price_max IS NULL OR price_max >= 0),

    -- 只填 max 不填 min 是一個**半個價格**：它沒有任何正確的顯示方式，
    -- 而顯示端面對半個價格時最自然的動作就是「補一個看起來合理的下限」——
    -- 那就是編造。與其相信每一個顯示端都會拒絕，不如讓它存不進來。
    CONSTRAINT product_cards_price_upper_needs_lower
        CHECK (price_max IS NULL OR price_min IS NOT NULL),
    -- 上限低於下限的區間會被渲染成「NT$1,880–1,280」，
    -- 顧客只會看到我們連自己的價目表都沒對過。
    CONSTRAINT product_cards_price_range_ordered
        CHECK (price_max IS NULL OR price_min IS NULL OR price_max >= price_min),

    -- 幣別跟著價格走。存 ISO 代碼而不是符號：'NT$' 是顯示層的事，
    -- 而顯示層會改（有一天要出日文版），代碼不會。
    currency     TEXT        NOT NULL DEFAULT 'TWD'
                 CHECK (char_length(currency) = 3),

    -- 輪播是有順序的，而順序是行銷決定的，不是 id 的先後。
    -- 留間隔（預設 100）讓人可以把新品插到中間而不必重排全部。
    sort_order   INTEGER     NOT NULL DEFAULT 100,

    -- 下架用停用而不是刪除：刪掉之後「這張卡以前發給誰過」就一起消失了，
    -- 而季節性商品下個月還會回來（同 sql/031 對 paused 的取捨）。
    is_active    BOOLEAN     NOT NULL DEFAULT TRUE,

    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- 價格改過的時間是客訴時第一個被問的東西（「我上週看到的不是這個價」）。
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- 品牌牆：slug 只在同一品牌內唯一。兩家客戶都可以有自己的 'starter-kit'，
    -- 而且那是兩個毫不相干的商品——這也是為什麼每一句查詢都得自己帶 tenant_id。
    UNIQUE (tenant_id, slug)
);

-- 卡片查詢永遠是同一句：「這個品牌上架中的商品，照排序給我前 10 個。」
-- 三個欄位一起進索引，讓那句查詢連排序都不用另外做。
CREATE INDEX IF NOT EXISTS product_cards_tenant_active_idx
    ON product_cards (tenant_id, is_active, sort_order, id);

-- 增量欄位：CREATE TABLE IF NOT EXISTS 對已存在的表不補欄位，
-- 之後每次加欄都要在這裡補一行 ALTER TABLE ... ADD COLUMN IF NOT EXISTS，
-- 讓早一步建過表的環境跟得上（做法沿用 sql/022 結尾）。本刀新建，先留位置。
