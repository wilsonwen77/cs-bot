-- 圖文選單（Rich Menu）：顧客打開聊天室就看到的那塊按鈕區（2026-09-04）
--
-- 為什麼要有這張表，而不是「需要的時候去問 LINE」：
--
--   1. LINE 的 GET /richmenu/list 回的是「現在還在的選單」。被刪掉的、
--      被換下來的、上一版是誰換上去的——全部查不到。而後台真正會被問的
--      問題正是那一句：「這個選單是誰、在什麼時候換上去的？」
--      查不到就顯示不出來，顯示不出來的功能對使用者等於不存在。
--
--   2. LINE 的 richMenuId 是一串沒有意義的亂碼（richmenu-8dfd...）。
--      畫面上只有那串字的話，六個選單擺在一起沒有人分得出誰是誰，
--      而「按錯一個就是全體顧客的畫面被換掉」。名字、版型、按鈕設定
--      要留在我們這邊，那串 id 只是外鍵。
--
--   3. 那一趟 API 會失敗（token 過期、LINE 維護、網路斷）。唯一的真相來源
--      放在別人家，等於每次列表都可能空白一次，而空白看起來就像
--      「這個品牌沒有選單」——那正是最容易被誤判成故障的形狀。
--
-- ⚠️ 這張表最重要的一行是 rich_menus_one_default_idx。
--    「設為預設」是這整個功能唯一一個會立刻改變所有顧客畫面的動作，
--    而 LINE 那邊同一個官方帳號**只有一個**預設選單——後來的直接蓋掉前面的，
--    不會有任何錯誤。我們這邊若能同時有兩列 is_default，後台就會顯示
--    兩個「目前使用中」，而其中一個是假的。人會照著那個假的去做決定。
--    程式那一層（app/rich_menus.set_default）也會先把舊的清掉，
--    但那一層會被改；這條索引不會。

-- --------------------------------------------------------------- rich_menus
CREATE TABLE IF NOT EXISTS rich_menus (
    id                 BIGSERIAL   PRIMARY KEY,
    tenant_id          INTEGER     NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,

    -- 用哪一個官方帳號（sql/026-multi-oa.sql）。一個品牌可以有很多個 OA，
    -- 而每個 OA 有自己的 channel_token、自己的預設選單——「用品牌的第一個帳號」
    -- 這種寫法會把 A 帳號的選單掛到 B 帳號的顧客眼前，而且兩邊都不會報錯。
    -- 存的是 tenant_channels.id（與 members.channel_account_id 同一個座標系）；
    -- 0 保留給「這個品牌只有一個帳號」的舊資料。
    channel_account_id INTEGER     NOT NULL DEFAULT 0,

    -- 程式與 postback 用的穩定代號；名字會被後台改，slug 不會
    -- （理由與 journeys.slug、member_tags.slug 相同）。
    -- 它會被寫進每一顆按鈕的 postback data，所以改了 slug 等於改了
    -- 已經印在顧客手機上的那些按鈕會回報什麼——因此建立之後不提供修改。
    slug               TEXT        NOT NULL,
    name               TEXT        NOT NULL,

    -- 選單收起來時，底下那條橫桿上的字（LINE 限 14 字元）。
    chat_bar_text      TEXT        NOT NULL,

    -- 版型代號（app/rich_menus.SIZES 的鍵）與它換算出來的像素。
    -- 兩者都存：代號是給人看的（「大版」），像素是上傳圖片時要比對的那個數字。
    -- 只存代號的話，哪天版型定義改了，舊選單的圖片檢查會用新的尺寸去比對
    -- 一張早就上傳好的圖，然後說它不合格。
    size_key           TEXT        NOT NULL,
    width              INTEGER     NOT NULL CHECK (width > 0),
    height             INTEGER     NOT NULL CHECK (height > 0),

    -- 按鈕設定：LINE 的 areas 陣列（bounds + action）原樣存一份。
    -- 存最終送出去的形狀而不是「我們的按鈕描述」，是為了讓
    -- 「顧客現在看到的按鈕長什麼樣」有一個不必再經過一次轉換的答案。
    areas              JSONB       NOT NULL DEFAULT '[]'::jsonb,

    -- LINE 那邊的 richMenuId。NOT NULL 是刻意的：這一列只有在
    -- LINE 真的建立成功之後才會存在（app/rich_menus.create_menu 的順序），
    -- 允許 NULL 等於允許資料庫裡出現「以為建好了」的紀錄。
    line_rich_menu_id  TEXT        NOT NULL,

    -- 圖片。沒上傳過就是三個 NULL——而沒有圖片的選單 LINE 不准設為預設，
    -- 所以這一欄同時是「這個選單能不能上線」的判斷依據。
    image_uploaded_at  TIMESTAMPTZ,
    image_bytes        INTEGER,
    image_format       TEXT,

    -- 目前掛在這個官方帳號上的那一個。見檔頭那條唯一索引。
    is_default         BOOLEAN     NOT NULL DEFAULT FALSE,

    created_by         TEXT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- 刪除是「軟」的：LINE 那邊真的刪掉，我們這邊留一列並標記時間。
    -- 硬刪會把「這個選單曾經上線過、是誰換上去的」一起刪掉，而那正是
    -- 這張表存在的第一個理由。留著的代價只是幾行永遠不會再被選到的資料。
    deleted_at         TIMESTAMPTZ,

    -- 品牌牆：代號只在同一品牌內唯一（沿用 journeys 的做法）。
    -- 用部分索引而不是 UNIQUE 約束，因為刪掉的選單不該佔住代號——
    -- 「秋季主選單」被刪掉之後，還要能再建一個同名的。
    CHECK (char_length(chat_bar_text) BETWEEN 1 AND 14)
);

CREATE UNIQUE INDEX IF NOT EXISTS rich_menus_slug_idx
    ON rich_menus (tenant_id, slug) WHERE deleted_at IS NULL;

-- 同一個 richMenuId 不可能屬於兩列。撞到代表我們的紀錄與 LINE 對不上，
-- 那時候要當場炸掉，而不是安靜地多一列。
CREATE UNIQUE INDEX IF NOT EXISTS rich_menus_line_id_idx
    ON rich_menus (line_rich_menu_id);

-- 檔頭那條。一個官方帳號同時只有一個預設選單。
CREATE UNIQUE INDEX IF NOT EXISTS rich_menus_one_default_idx
    ON rich_menus (tenant_id, channel_account_id)
    WHERE is_default AND deleted_at IS NULL;

-- 後台清單的第一句話：「這個品牌的這個帳號有哪些選單」。
CREATE INDEX IF NOT EXISTS rich_menus_account_idx
    ON rich_menus (tenant_id, channel_account_id, created_at DESC);

-- --------------------------------------------------------- rich_menu_events
-- 「誰、在什麼時候、對這個選單做了什麼」。
--
-- 為什麼不是在 rich_menus 上加兩欄 default_set_at / default_set_by：
-- 那樣只留得住**最後一次**。而真正會被問的問題是
-- 「上禮拜三顧客看到的是哪一個？」——那需要一整串換上／換下的紀錄，
-- 而換下來的那一次根本不會在「目前的預設」那一列留下任何痕跡。
-- 事件要留痕，這與 sql/022（會員事件流）、sql/031（排入紀錄）是同一個道理。
CREATE TABLE IF NOT EXISTS rich_menu_events (
    id            BIGSERIAL   PRIMARY KEY,
    rich_menu_id  BIGINT      NOT NULL REFERENCES rich_menus(id) ON DELETE CASCADE,

    -- 冗餘存一份品牌，讓「這個品牌最近改過哪些選單」不必 JOIN 回去。
    -- 稽核用的查詢多半是以品牌與時間為軸，不是以某一個選單為軸。
    tenant_id     INTEGER     NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,

    -- created        建立（LINE 那邊已經回了 richMenuId）
    -- image_uploaded 上傳底圖成功
    -- set_default    換上去了——所有顧客下一次打開聊天室看到的就是它
    -- unset_default  被別人換下來（由換上去的那一次順手記，所以兩件事對得起來）
    -- deleted        從 LINE 刪掉
    -- 用 CHECK 而不是自由字串：打錯字的事件型別會讓稽核查詢少掉一整類紀錄，
    -- 而「少掉」看起來跟「本來就沒發生過」一模一樣。
    event         TEXT        NOT NULL
                  CHECK (event IN ('created', 'image_uploaded', 'set_default',
                                   'unset_default', 'deleted')),

    -- 後台操作者的帳號。NULL 代表是程式自己做的（例如換上新選單時
    -- 順手把舊的標成 unset_default）。
    actor         TEXT,

    -- 這次動作的細節（檔案大小、被換下來的是哪一個、LINE 回了什麼）。
    -- 出事時第一個要看的就是這裡，而事後補不回來。
    detail        JSONB       NOT NULL DEFAULT '{}'::jsonb,

    occurred_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS rich_menu_events_menu_idx
    ON rich_menu_events (rich_menu_id, occurred_at DESC);

CREATE INDEX IF NOT EXISTS rich_menu_events_tenant_idx
    ON rich_menu_events (tenant_id, occurred_at DESC);

-- 增量欄位：CREATE TABLE IF NOT EXISTS 對已存在的表不補欄位，
-- 所以之後每次替這兩張表加欄都要在這裡補一行，讓早一步建過表的環境跟得上
-- （做法沿用 sql/031 結尾）。目前兩張表都是本刀新建，先留這個位置。
