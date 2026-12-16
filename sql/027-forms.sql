-- 表單引擎：問卷、投票、活動報名、預約客服拜訪是同一張表（2026-09-04）
--
-- 為什麼四個需求做成一套而不是四套：
--   團隊 列的四件事拆開來看是四個功能，攤平來看是同一組動詞——
--   出一份題目、收一份回答、可能有名額、完成後貼個標。
--   差別只在題型組合與要不要限額：
--     問卷  = 多題、無名額
--     投票  = 單題單選、無名額（統計是重點）
--     報名  = 少數題、有名額（候補是重點）
--     預約  = 日期＋時間題、名額就是時段容量
--   做成四張表的代價不是「多寫三倍程式」，而是「同一個 bug 要修四次」，
--   而且四套的統計、匯出、貼標、品牌牆會各自長歪。
--   所以這一刀只建一套引擎，四個需求變成 kind 欄位上的四個值與四種範本。
--
-- 為什麼題目要獨立一張表而不是塞進 forms 的一個 JSONB：
--   統計要能問「這一題各選項幾票」。題目埋在 JSONB 裡的話，
--   每次統計都要在應用層把整份表單展開、再靠陣列位置對齊答案——
--   而只要有人在表單開放後插入一題，位置就全錯，且錯得很安靜。
--   題目有自己的 id 之後，答案是用 id 對齊的，插題不會動到既有答案。
--
-- 為什麼回覆的答案反而用 JSONB：
--   跟題目相反，答案是「一次寫入、整份讀出」的東西，沒有人會問
--   「所有表單裡選了 A 的答案有哪些」——統計永遠先限定在一份表單內。
--   拆成 form_answers 一列一題的話，每收一份問卷就是 N 次 INSERT，
--   而換來的查詢彈性沒有人要用。
--
-- 與 022／024 的關係：本刀只新增三張表，不動 members、member_events、
--   member_tags 任何一個欄位。完成後自動貼標是呼叫 024 的既有路徑
--   （見 app/forms.submit），不是在這裡新增第二套貼標機制。

-- ------------------------------------------------------------------ forms
CREATE TABLE IF NOT EXISTS forms (
    id          BIGSERIAL   PRIMARY KEY,
    tenant_id   INTEGER     NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,

    -- 程式與短網址用的穩定代號。理由同 member_tags.slug：標題會被後台改，
    -- 而「這個 QR code 指向哪份表單」若綁在標題上，改個字就整批失效。
    slug        TEXT        NOT NULL,
    title       TEXT        NOT NULL,

    -- 四種範本。用 CHECK 而不是自由字串：kind 決定後台顯示哪一種統計畫面
    -- （投票看長條圖、報名看名單），寫錯的 kind 會讓表單掉進一個不存在的畫面。
    -- 這跟 member_events.event_type 刻意不設約束的取捨相反——那裡會一直長出
    -- 新型別且漏記是永久損失，這裡四種是有限集合且隨時改得掉。
    kind        TEXT        NOT NULL
                CHECK (kind IN ('survey', 'poll', 'signup', 'appointment')),

    -- draft 是預設值，而且是刻意的：表單建好的當下題目還沒加完，
    -- 這時若已經能收件，先看到連結的人會送出一份只有半套題目的回覆，
    -- 而那份回覆之後永遠分不出來是「答錯」還是「當時就沒那一題」。
    status      TEXT        NOT NULL DEFAULT 'draft'
                CHECK (status IN ('draft', 'open', 'closed')),

    -- 開放與截止都可為空＝不設限。時間存 TIMESTAMPTZ 而不是本地時間：
    -- 「活動報名到 23:59 截止」在跨時區的後台操作者眼裡必須是同一個瞬間。
    opens_at    TIMESTAMPTZ,
    closes_at   TIMESTAMPTZ,

    -- 名額上限。NULL＝無上限（問卷與投票的常態）。
    -- 額滿之後的行為是「進候補」不是「拒收」，理由見 form_responses.status。
    capacity    INTEGER     CHECK (capacity IS NULL OR capacity > 0),

    -- 完成後要貼的標籤 slug（member_tags.slug）。刻意存 slug 而不是 tag_id：
    -- 表單範本要能複製到另一個品牌，而 tag_id 是跨不了品牌的；
    -- slug 在每個品牌裡各自解析成該品牌自己的標籤。
    -- 代價是這裡沒有外鍵、打錯字要到提交時才會發現——所以 app/forms.submit
    -- 把貼標失敗放進回傳值裡，而不是安靜吞掉。
    completion_tag_slug TEXT,

    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- 截止早於開放的表單永遠不會開，而且沒有任何錯誤訊息會提到這件事。
    CHECK (opens_at IS NULL OR closes_at IS NULL OR closes_at > opens_at),

    -- 品牌牆：slug 只在品牌內唯一。兩家客戶都會有一份叫 'satisfaction' 的問卷，
    -- 共用命名空間會讓第二家建不起來，或更糟——收到第一家的回覆。
    UNIQUE (tenant_id, slug)
);

-- 後台的預設清單是「這個品牌現在開著的表單」。
-- UNIQUE (tenant_id, slug) 幫不上忙，它的第二欄是 slug 不是 status。
CREATE INDEX IF NOT EXISTS forms_tenant_status_idx
    ON forms (tenant_id, status, created_at DESC);

-- -------------------------------------------------------- form_questions
CREATE TABLE IF NOT EXISTS form_questions (
    id        BIGSERIAL PRIMARY KEY,
    form_id   BIGINT    NOT NULL REFERENCES forms(id) ON DELETE CASCADE,

    -- 顯示順序。獨立欄位而不是靠 id 排序：後台會要求把第 5 題搬到第 2 題，
    -- 而 id 是不能改的（答案是用 id 對齊的，改 id 等於改掉所有人的答案）。
    position  INTEGER   NOT NULL,

    -- 規格 §10 列的題型。date／time 分開而不是合成 datetime：
    -- 預約拜訪問的是「哪一天」與「哪個時段」兩件事，時段常常是選項式的
    -- （上午／下午），硬塞成 datetime 會逼使用者在日曆上挑一個假的分鐘數。
    kind      TEXT      NOT NULL
              CHECK (kind IN ('single', 'multi', 'rating', 'text', 'date', 'time')),
    prompt    TEXT      NOT NULL,

    -- single/multi 存選項陣列 ["A","B"]；rating 存範圍 {"min":1,"max":5}；
    -- text/date/time 不用。用 JSONB 而不是兩個欄位：這是「只在同一題內被讀出來」
    -- 的設定資料，沒有人會跨題查詢它，拆欄位只是讓四種題型互相塞 NULL。
    options   JSONB     NOT NULL DEFAULT '[]'::jsonb,

    -- 必填。預設 FALSE：漏設必填只是少收一題答案，誤設必填會讓人卡在表單前面
    -- 直接關掉，而那個人不會回來。
    required  BOOLEAN   NOT NULL DEFAULT FALSE,

    -- 同一份表單裡順序不重複，否則「第 3 題」在畫面上會是兩題其中隨機一題。
    UNIQUE (form_id, position)
);

-- -------------------------------------------------------- form_responses
CREATE TABLE IF NOT EXISTS form_responses (
    id           BIGSERIAL   PRIMARY KEY,
    form_id      BIGINT      NOT NULL REFERENCES forms(id) ON DELETE CASCADE,
    member_id    BIGINT      NOT NULL REFERENCES members(id) ON DELETE CASCADE,

    -- {"題目id": 答案}。key 是 form_questions.id 的字串形式（JSONB 的 key 只能是字串）。
    answers      JSONB       NOT NULL DEFAULT '{}'::jsonb,

    -- 名額滿了要進候補而不是被拒絕（規格 §10 明列候補名單）。
    -- 為什麼這件事值得一個欄位而不是「額滿就退件」：
    --   退件的人不會再回來填第二次，那個報名意願就永久消失了；
    --   而活動報名的實際到場率從來不是 100%，主辦方需要的正是一份
    --   「有人取消時可以往下叫」的排隊名單。
    -- 排隊順序用 submitted_at：先來先排，這是唯一能對外解釋的順序。
    status       TEXT        NOT NULL DEFAULT 'submitted'
                 CHECK (status IN ('submitted', 'waitlisted')),

    submitted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- 一人一份。重複提交是「改答案」不是「再投一票」——
    -- 沒有這條唯一鍵，一場投票只要有人手滑點兩次就贏了，
    -- 而報名名額會被同一個人吃掉兩格。
    UNIQUE (form_id, member_id)
);

-- 「這份表單有哪些回覆」：統計與名單都走這個方向。
-- 帶上 status 是因為算名額時問的是「正取有幾個」，
-- 而候補在熱門活動裡可能比正取還多，掃過去很浪費。
-- submitted_at 收尾讓候補遞補時可以直接取最早的那幾位。
CREATE INDEX IF NOT EXISTS form_responses_form_status_idx
    ON form_responses (form_id, status, submitted_at);

-- 「這個人填過哪些」：客服開啟顧客檢視時會問這一句。
-- UNIQUE (form_id, member_id) 的索引第一欄是 form_id，幫不了這個方向。
CREATE INDEX IF NOT EXISTS form_responses_member_time_idx
    ON form_responses (member_id, submitted_at DESC);
