-- 會員標籤：把「這個人是誰」變成查得出來的事實（2026-09-04）
--
-- 為什麼標籤要獨立兩張表，而不是在 members 上加一個 TEXT[] 或 JSONB 欄位：
--   標籤本身是有身分的東西——它有名字、有分類、有顏色、會被改名、
--   會被後台列出來讓人挑。存成陣列的話，「把『VIP』改名成『尊榮會員』」
--   要掃過每一列會員去改字串，改到一半斷線就有人叫 VIP、有人叫尊榮會員。
--   定義與貼標分開之後，改名是改一列。
--
-- 為什麼貼標關聯要獨立一張表而不是多對多的中介陣列：
--   規格 §4 的自動貼標要能回答「這個標籤是誰貼的、什麼時候貼的」。
--   之後要撤銷某條規則貼過的標，靠的就是 source 欄；
--   沒有這一欄，一條寫錯的規則貼出去的標就再也分不出來，只能人工一個個撕。
--
-- 與 022/023 的關係：本刀只新增，不動 members 與 member_events 一個欄位。
--   標籤能事後補寫並回溯套用（見 app/member_tags.apply_rule），
--   正是因為 022 當初把事件先存下來了。

-- ------------------------------------------------------------- member_tags
CREATE TABLE IF NOT EXISTS member_tags (
    id          BIGSERIAL   PRIMARY KEY,
    tenant_id   INTEGER     NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,

    -- 程式用的穩定代號。名字會被後台改，slug 不會——自動貼標規則寫的是 slug，
    -- 如果規則綁的是顯示名稱，有人在後台改個字就會讓一整條規則安靜地失效。
    slug        TEXT        NOT NULL,
    name        TEXT        NOT NULL,

    -- 規格 §4 列的九種標籤類型。刻意用 CHECK 而不是自由字串：
    -- 這個欄位只餵後台的分組顯示，寫錯的分類會讓標籤不屬於任何一組、
    -- 在畫面上等於消失。這跟 member_events.event_type 的取捨相反——
    -- 那裡漏記一種事件是永久損失，這裡分類寫錯隨時改得掉，
    -- 所以這裡值得用約束擋，那裡不值得。
    category    TEXT        NOT NULL DEFAULT 'manual'
                CHECK (category IN ('basic', 'manual', 'auto', 'system',
                                    'campaign', 'interest', 'behaviour',
                                    'support', 'risk')),

    -- 後台色票（#RRGGBB 或色名）。沒有預設值：讓後台自己決定沒設色時長什麼樣，
    -- 而不是在資料庫裡塞一個所有人都得繞過的顏色。
    color       TEXT,

    -- 與 category='system' 分開的理由：category 講的是「這個標籤在說什麼」，
    -- is_system 講的是「誰有權刪掉它」。一個活動標籤也可能由系統自動維護，
    -- 兩者不是同一個問題；合成一欄之後，後台就沒辦法既顯示「活動」分組
    -- 又擋住使用者手動刪除。
    is_system   BOOLEAN     NOT NULL DEFAULT FALSE,

    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- 品牌牆：slug 只在同一個品牌內唯一。A 品牌的 vip 與 B 品牌的 vip
    -- 是兩個毫不相干的標籤，共用一個 slug 命名空間會讓兩家客戶的分眾互相污染。
    UNIQUE (tenant_id, slug)
);

-- 後台要「依分類列出這個品牌的標籤」。UNIQUE (tenant_id, slug) 幫不上忙，
-- 因為它的第二欄是 slug 不是 category。
CREATE INDEX IF NOT EXISTS member_tags_tenant_category_idx
    ON member_tags (tenant_id, category);

-- -------------------------------------------------------- member_tag_links
CREATE TABLE IF NOT EXISTS member_tag_links (
    id         BIGSERIAL   PRIMARY KEY,
    member_id  BIGINT      NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    tag_id     BIGINT      NOT NULL REFERENCES member_tags(id) ON DELETE CASCADE,

    -- 誰貼的：'admin:12'、'rule:menu_click'、'import:2026-09'…
    -- 這是「撤銷一條規則」唯一可行的路徑，見本檔開頭。
    source     TEXT,
    tagged_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- 冪等的地基。自動貼標規則會被反覆重跑（每天補增量），
    -- 沒有這條唯一鍵的話，跑三十天就會有人身上同一個標籤有三十筆，
    -- 而「這個標籤有幾個人」會變成三十倍。
    UNIQUE (member_id, tag_id)
);

-- 兩個查詢方向都要走索引：
--   「這個人有哪些標籤」——UNIQUE (member_id, tag_id) 的索引就是這個方向的入口。
--   「這個標籤有哪些人」——反方向沒有索引就得掃整張關聯表；而這正是分眾與
--     群發預估最常問的一句，人數一多就是每次群發前都全表掃一次。
CREATE INDEX IF NOT EXISTS member_tag_links_tag_member_idx
    ON member_tag_links (tag_id, member_id);
