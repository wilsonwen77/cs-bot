-- 顧客旅程自動化 v0（2026-09-04）
--
-- 前面幾刀已經把零件都做完了：分眾（sql/024＋app/segments）挑得出人、
-- 訊息組得出來、群發送得出去、疲勞控制擋得住。唯一缺的是
-- **「時候到了自動觸發」** 這一層——現在每一則主動訊息都要有人按送出，
-- 而「加了好友三小時後關心一句」這種事沒有人會記得按。
--
-- 這一刀只做規格第二階段列的十幾種節點裡的三條旅程，而且是同一個形狀：
--     welcome   新好友加入 N 小時後，若期間沒有互動過，送一則歡迎／引導
--     followup  留過聯絡方式（電話或 Email）但 N 天沒有互動
--     winback   N 天沒有任何互動
-- 三條都是「某個時間點開始沉默了 N 久，我們主動說一句話」。刻意不做
-- 流程圖式的多節點分支：那需要一個狀態機直譯器，而在還沒有任何一條旅程
-- 真的跑過之前，直譯器只會是猜測。三條寫死的旅程跑順了，形狀才看得出來。
--
-- ⚠️ 這張表最重要的一行是 journey_enrollments 的 UNIQUE (journey_id, member_id)。
--    群發是人按下去的，按錯了有人知道；旅程是自動的，沒有人看著。
--    少了這條唯一鍵，一個排程重跑、一次 enroll 的交易重試、一段寫錯的
--    「誰算到期」條件，都會變成同一個人被同一條旅程連續打招呼。
--    而被打擾到封鎖是不可逆的——顧客不會自己加回來。
--    程式那一層（app/journeys.py）也有判斷，但那一層會被改；這一條不會。

-- ---------------------------------------------------------------- journeys
CREATE TABLE IF NOT EXISTS journeys (
    id                 BIGSERIAL   PRIMARY KEY,
    tenant_id          INTEGER     NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,

    -- 程式與排程器用的穩定代號；名字會被後台改，slug 不會
    -- （理由與 sql/024 的 member_tags.slug 相同）。
    slug               TEXT        NOT NULL,
    name               TEXT        NOT NULL,

    -- 三條旅程各自的觸發語義寫死在程式裡（app/journeys.py 的 _kind_base 與
    -- 錨點查詢），這一欄是它們的鑰匙。用 CHECK 而不是自由字串：
    -- 打錯字的 kind 會讓一條旅程永遠挑不到任何人，而「0 人」看起來
    -- 跟「真的沒人符合」一模一樣，錯了不會有人發現。
    kind               TEXT        NOT NULL
                       CHECK (kind IN ('welcome', 'followup', 'winback')),

    -- draft：還在寫，挑得到人但送不出去。
    -- active：排程器會送。
    -- paused：暫停送，但既有的排入紀錄留著——這是「先停下來再想」的按鈕，
    --         刪掉旅程會連「誰已經收過」一起刪掉，那才是災難的開始。
    status             TEXT        NOT NULL DEFAULT 'draft'
                       CHECK (status IN ('draft', 'active', 'paused')),

    -- 用哪一個官方帳號發（sql/026）。與群發同樣的理由：一個品牌可以有多個 OA，
    -- 「用哪個帳號說話」決定顧客看到的是誰，不能等到送出那一刻才決定。
    channel_account_id INTEGER     NOT NULL DEFAULT 0,

    -- 觸發條件之一：從「沉默的起點」算起要等多久。
    -- 用小時而不是天：新好友歡迎的合理間隔是幾小時（等太久就不叫歡迎了），
    -- 而喚回是幾十天；同一個單位才能讓排程器只問一個問題。
    -- 天數的旅程就寫 720，多打兩個字換掉一整欄的單位歧義。
    delay_hours        INTEGER     NOT NULL DEFAULT 24 CHECK (delay_hours >= 0),

    -- 額外分眾條件（app/segments.Criteria 的欄位子集）。
    -- 每一條旅程的**基本**條件由 kind 決定並且蓋不掉（品牌牆、排除封鎖、
    -- 留資與否），這裡只能再加限縮，例如「只發給有 vip 標籤的人」。
    criteria           JSONB       NOT NULL DEFAULT '{}'::jsonb,

    -- 要送的 LINE 訊息物件陣列，形狀與 broadcast_campaigns.messages 相同。
    messages           JSONB       NOT NULL,

    created_by         TEXT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- 「什麼時候開始自動送的」。旅程出事時第一個要問的是
    -- 「它是從哪一刻開始跑的」，沒有這一欄只能去翻日誌。
    activated_at       TIMESTAMPTZ,

    -- 品牌牆：slug 只在同一品牌內唯一，兩家客戶都可以有自己的 'welcome'。
    UNIQUE (tenant_id, slug)
);

-- 排程器的第一句話是「這個品牌有哪些正在跑的旅程」。
CREATE INDEX IF NOT EXISTS journeys_tenant_status_idx
    ON journeys (tenant_id, status);

-- ------------------------------------------------------- journey_enrollments
-- 「某個人被排進某條旅程，預計什麼時候送」。
--
-- 為什麼要有這張表，而不是每次排程都重新算一次「誰現在符合條件」：
--   重算的做法沒有記憶。顧客符合條件的那段期間裡，排程每跑一次就送一次；
--   而「他上次收到這條旅程是什麼時候、後來為什麼沒送」也全都答不出來。
--   排入是一個事件，事件要留痕——這與 sql/022 開頭的理由是同一個。
CREATE TABLE IF NOT EXISTS journey_enrollments (
    id          BIGSERIAL   PRIMARY KEY,
    journey_id  BIGINT      NOT NULL REFERENCES journeys(id) ON DELETE CASCADE,
    member_id   BIGINT      NOT NULL REFERENCES members(id) ON DELETE CASCADE,

    -- pending   排好了，還沒到期或還沒跑到
    -- sent      已經送出（或已經佔住這一格，見下面 sent_at 的說明）
    -- skipped   疲勞控制／不打擾時段擋下來
    -- cancelled 排入之後顧客自己來互動了，這條旅程的前提不成立了
    -- failed    真的送了但 LINE 那頭回失敗
    status      TEXT        NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'sent', 'skipped', 'cancelled', 'failed')),

    -- 這段沉默是從哪一刻開始算的：welcome 是 follow 的時間，
    -- followup／winback 是排入當下的 last_seen_at。
    --
    -- 為什麼要存它，而不是只存 due_at：到期要送的那一刻，我們必須回答
    -- 「他在這中間有沒有自己來講話」。沒有錨點就只能拿 enrolled_at 去比，
    -- 而 enrolled_at 晚於錨點——中間那段互動會被漏掉，於是一個剛剛才跟
    -- 客服聊完的人，會在十分鐘後收到一則「好久不見」。
    -- 順帶一提，有了它，due_at 是怎麼算出來的也就查得出來（= 錨點 + 延遲）。
    anchor_at   TIMESTAMPTZ NOT NULL,
    due_at      TIMESTAMPTZ NOT NULL,
    enrolled_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    sent_at     TIMESTAMPTZ,

    -- 被跳過／取消／失敗的原因。之後「為什麼他沒收到」這個問題一定會被問，
    -- 而這一欄是唯一答得出來的地方（沿用 broadcast_deliveries.reason 的理由）。
    reason      TEXT,

    -- 本檔開頭那一條。同一條旅程對同一個人只跑一次，這是資料庫層的保證，
    -- 不是程式層的約定。
    UNIQUE (journey_id, member_id)
);

-- 排程器每分鐘問的那一句：「有哪些到期了？」
-- 部分索引：絕大多數排入紀錄都已經送完或取消了，掃全表是浪費，
-- 而這張表會隨著會員數 × 旅程數成長，是全庫最會長大的表之一。
CREATE INDEX IF NOT EXISTS journey_enrollments_due_idx
    ON journey_enrollments (due_at)
    WHERE status = 'pending';

-- 一人一頁的時間軸要問「這個人被排進哪些旅程」。
-- UNIQUE (journey_id, member_id) 的索引第一欄是 journey_id，幫不上這個方向。
CREATE INDEX IF NOT EXISTS journey_enrollments_member_idx
    ON journey_enrollments (member_id);

-- 增量欄位：CREATE TABLE IF NOT EXISTS 對已存在的表不補欄位，
-- 所以之後每次替這兩張表加欄都要在這裡補一行，讓早一步建過表的環境跟得上
-- （做法沿用 sql/022 結尾）。目前兩張表都是本刀新建，先留這個位置。
