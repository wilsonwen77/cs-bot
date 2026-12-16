-- 抽獎：一場抽獎、一次開獎、一份留得住的證據（2026-09-04）
--
-- 這張 schema 的重點不是「怎麼抽」——抽出 k 個人是十行程式。
-- 重點是**開獎之後有人問「為什麼是他中」時，我們答不答得出來**。
-- 抽獎有獎品，有獎品就會有人質疑；而質疑發生在開獎的幾天之後，
-- 那時候記憶體裡的那份名單早就不在了。所以這一刀的設計順序是：
--
--     先決定「事後要答得出哪些問題」，再回頭決定要存什麼。
--
-- 要答得出來的四個問題，各自對應一個欄位：
--     誰參加了？          lottery_draws.entrants（抽選當下的名單快照）
--     誰中獎？            lottery_winners（含名次）
--     什麼時候抽的？      lottery_draws.drawn_at
--     怎麼抽的？          lottery_draws.method
--
-- ⚠️ 這張 schema 最重要的一行是 lottery_draws 的 UNIQUE (lottery_id)。
--    同一場抽獎只能開一次。開兩次等於有兩批中獎者，而第一批已經被通知了——
--    到那一步就不是資料問題而是信任問題，撤回哪一批都會有人被得罪。
--    app/lottery.py 那一層也有「條件式 UPDATE 搶下來」的鎖（沿用
--    app/broadcast.claim_for_sending 的形狀），但程式會被改，唯一鍵不會。
--    兩道鎖不是重複：搶鎖讓正常路徑得到一句人話（「這場已經開過了」），
--    唯一鍵讓不正常路徑（有人繞過搶鎖、兩個程序同時進來）得到一次回滾。
--
-- 為什麼「參加」不自己開一張 lottery_entries，而是接既有的表單引擎（sql/027）：
--    參加抽獎需要的四件事，form_responses 已經全部都有：
--        UNIQUE (form_id, member_id)  一人一張券，手滑點兩次不會變兩張
--        opens_at / closes_at         活動期間
--        capacity ＋ 候補              報名人數上限
--        品牌牆寫在 JOIN 條件裡        跨品牌參加是一條不存在的路徑
--    自己再開一張表的代價不是多寫一張 CREATE TABLE，是「一人一筆」這條
--    約束之後要在兩個地方各修一次，而漏掉的那一次會在開獎當天才發作。
--    圖文選單的按鈕仍然可以是入口——它指向這份表單的短網址，
--    兩種入口不互斥（詳見 app/lottery.py 開頭的取捨說明）。

-- --------------------------------------------------------------- lotteries
CREATE TABLE IF NOT EXISTS lotteries (
    id            BIGSERIAL   PRIMARY KEY,
    tenant_id     INTEGER     NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,

    -- 程式與短網址用的穩定代號（理由同 forms.slug、member_tags.slug）：
    -- 活動名稱會被後台改成更好聽的版本，而海報上的 QR code 不會跟著改。
    slug          TEXT        NOT NULL,
    name          TEXT        NOT NULL,

    -- 獎品是什麼。存純文字而不是拆成品項／數量／價值：
    -- 這一欄唯一的用途是「公告與對帳時人看得懂」，拆欄位只會逼後台
    -- 填一堆之後沒有人查詢的結構化資料。真的要對帳時，獎品品項屬於
    -- 另一個系統（庫存），不屬於抽獎。
    prize         TEXT        NOT NULL,

    -- 中獎名額。與 forms.capacity（參加人數上限）是兩件不同的事，
    -- 所以刻意不共用一欄：一場「開放 500 人報名、抽 3 名」的抽獎，
    -- 兩個數字都必須存在且互不相干。
    winner_count  INTEGER     NOT NULL CHECK (winner_count > 0),

    -- 參加的入口：哪一份表單的正取回覆算一張抽獎券。
    --
    -- 刻意不寫 ON DELETE：預設的 NO ACTION 表示「還有抽獎掛在上面的表單刪不掉」，
    -- 這正是我們要的——表單被刪掉，開獎紀錄就再也對不回「他是怎麼參加的」。
    -- 為什麼不用 RESTRICT（語義幾乎一樣）：RESTRICT 是即時檢查，
    -- 而刪除一個品牌時 forms 與 lotteries 是同一次串聯刪除的兩個分支，
    -- 誰先被刪不保證；NO ACTION 延到語句結束才檢查，那時兩邊都已經清掉了。
    -- 換句話說：擋得住「單獨刪一份還在用的表單」，擋不住「整個品牌下架」，
    -- 而那正是兩者該有的差別。
    entry_form_id BIGINT      NOT NULL REFERENCES forms(id),

    -- 額外的參加資格：要有這個標籤（member_tags.slug）才抽得到。NULL＝不限。
    --
    -- 為什麼只開「一個標籤」而不是整組 segments.Criteria：
    --   抽獎名單事後一定會被質疑，所以參加資格必須能用一句中文講完——
    --   「活動期間內報名、而且有 vip 標籤的人」。整組 Criteria 組得出一個
    --   沒有人能複述的資格條件，而複述不出來的資格條件在爭議發生時
    --   就是信任問題（與 app/segments.py 開頭拒絕巢狀條件群組同一個理由）。
    --   真的需要更複雜的資格時，正確做法是先用貼標規則把那群人標起來，
    --   再把標籤填在這裡——那樣資格條件仍然只有一句話。
    require_tag_slug TEXT,

    -- 活動期間。兩邊都可為空＝不設限。
    -- 這一段時間決定「哪些報名算數」：在期間外送出的表單回覆不是抽獎券。
    -- 為什麼不直接沿用 forms.opens_at／closes_at：一份報名表可以同時是
    -- 兩場抽獎的來源（同一場活動抽兩種獎品，早鳥與全期各抽一次），
    -- 那時兩場的期間不同而表單只有一組。所以 entry_form_id 也刻意不設唯一鍵。
    opens_at      TIMESTAMPTZ,
    closes_at     TIMESTAMPTZ,

    -- draft  還在寫，收不了報名也開不了獎
    -- open   報名中
    -- closed 報名截止，可以開獎
    -- drawn  已開獎。這是終點，沒有回頭路——回頭路要靠人另外開一場。
    --
    -- 為什麼一定要先 closed 才能開獎：開獎與報名若能同時進行，
    -- 「抽選當下的參加者名單」就不是一個確定的東西——有人會在快照拍完、
    -- 中獎者寫入之前擠進來，然後永遠不知道自己算不算參加過。
    status        TEXT        NOT NULL DEFAULT 'draft'
                  CHECK (status IN ('draft', 'open', 'closed', 'drawn')),

    -- 開獎時間。與 status 同進同出，見下面的 CHECK：
    -- 「狀態說開過了但沒有時間」與「有時間但狀態說還沒開」都是壞資料，
    -- 而這兩種壞資料正好是「開獎只能一次」那道鎖被繞過時會留下的痕跡。
    drawn_at      TIMESTAMPTZ,

    created_by    TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CHECK (opens_at IS NULL OR closes_at IS NULL OR closes_at > opens_at),

    -- 品牌牆：slug 只在同一品牌內唯一。兩家客戶都會有一場叫 'summer' 的抽獎。
    UNIQUE (tenant_id, slug)
);

-- status 與 drawn_at 必須同進同出。寫成具名約束是為了讓違反時的錯誤訊息
-- 直接說出是哪一條，而不是一串 pg 自動命名的亂碼。
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname='lotteries_drawn_state_check') THEN
        ALTER TABLE lotteries
            ADD CONSTRAINT lotteries_drawn_state_check
            CHECK ((status = 'drawn') = (drawn_at IS NOT NULL));
    END IF;
END $$;

-- 後台的預設清單是「這個品牌現在進行中的抽獎」。
CREATE INDEX IF NOT EXISTS lotteries_tenant_status_idx
    ON lotteries (tenant_id, status, created_at DESC);

-- ----------------------------------------------------------- lottery_draws
-- 一次開獎的完整證據。一場抽獎最多一列——那條 UNIQUE 就是「只能開一次」。
CREATE TABLE IF NOT EXISTS lottery_draws (
    id            BIGSERIAL   PRIMARY KEY,

    -- ⚠️ 本檔開頭那一條。UNIQUE 而不只是索引：第二次開獎會在這裡被資料庫
    --    直接拒絕並回滾整個交易，即使程式那一層的搶鎖被改壞或被繞過。
    lottery_id    BIGINT      NOT NULL UNIQUE REFERENCES lotteries(id) ON DELETE CASCADE,

    drawn_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    drawn_by      TEXT,

    -- 用什麼抽的。存字串而不是靠讀原始碼：原始碼會被改，而這一欄記的是
    -- **那一次**用的是什麼。哪天有人把 secrets 換成 random，舊的開獎紀錄
    -- 仍然證明得了自己當時是用哪一種亂數抽的。
    method        TEXT        NOT NULL,

    -- 抽選當下的參加者名單快照（JSONB 陣列，順序就是抽選時的順序）。
    --
    -- 為什麼存整份名單，而不是存一個亂數種子：
    --   種子的好處是「可以重現」，而可以重現正是加密級亂數要避免的性質——
    --   一個能重現開獎結果的種子若在開獎前流出，就有人算得出誰會中。
    --   我們要的不是「重現」而是「證明」：證明抽選當下的池子就是這些人。
    --   快照做得到這件事，而且它同時回答了另一個更常被問的問題：
    --   「我明明有報名，為什麼名單裡沒有我？」
    --
    -- 為什麼不靠 JOIN 回 form_responses 現算：現算的是「現在誰報名了」，
    --   不是「當時誰在池子裡」。報名資料會被補、被刪、被改期間，
    --   而爭議發生時我們需要的是當時那一份。
    entrants      JSONB       NOT NULL,
    entrant_count INTEGER     NOT NULL CHECK (entrant_count >= 0),

    -- 實際抽出幾位。可能少於 lotteries.winner_count（參加人數不足時全中），
    -- 所以兩個數字分開存——事後要看的是「那天實際抽了幾位」。
    winner_count  INTEGER     NOT NULL CHECK (winner_count >= 0),

    -- 抽選當下的參加資格（require_tag_slug 等）。資格條件之後會被改，
    -- 而「他為什麼沒資格」問的是當時那一組。
    conditions    JSONB       NOT NULL DEFAULT '{}'::jsonb
);

-- --------------------------------------------------------- lottery_winners
-- 中獎者。獨立一張表而不是塞進 lottery_draws 的一個 JSONB 陣列：
-- 「這個人中過什麼獎」是真的會被查的方向（客服開顧客檢視時），
-- 而埋在 JSONB 陣列裡的 member_id 查不動，也沒有外鍵擋得住打錯的 id。
CREATE TABLE IF NOT EXISTS lottery_winners (
    id         BIGSERIAL PRIMARY KEY,
    draw_id    BIGINT    NOT NULL REFERENCES lottery_draws(id) ON DELETE CASCADE,
    lottery_id BIGINT    NOT NULL REFERENCES lotteries(id)     ON DELETE CASCADE,

    -- 會員被刪除時中獎紀錄跟著消失，這是刻意的：中獎名單是個資，
    -- 顧客要求刪除時不該留下一份「他中過什麼獎」的孤兒紀錄。
    -- 統計上的損失（歷史中獎人次會變少）比留著個資小得多。
    member_id  BIGINT    NOT NULL REFERENCES members(id) ON DELETE CASCADE,

    -- 名次＝抽出來的順序。獎品常常是分等的（頭獎、二獎），
    -- 而「誰是第一個被抽出來的」也是事後唯一能重述抽選過程的順序。
    rank       INTEGER   NOT NULL CHECK (rank >= 1),

    -- 同一個人不會在同一場中兩次（抽選是不放回的，這條是資料庫層的保證）。
    UNIQUE (lottery_id, member_id),
    -- 同一個名次不會有兩個人。少了這條，補資料補出兩個「頭獎」時沒有人會發現。
    UNIQUE (lottery_id, rank)
);

-- 「這個人中過什麼獎」：客服開顧客檢視時問的方向。
-- UNIQUE (lottery_id, member_id) 的索引第一欄是 lottery_id，幫不上這個方向。
CREATE INDEX IF NOT EXISTS lottery_winners_member_idx
    ON lottery_winners (member_id);

-- 增量欄位：CREATE TABLE IF NOT EXISTS 對已存在的表不補欄位，
-- 所以之後每次替這三張表加欄都要在這裡補一行（做法沿用 sql/022 結尾）。
-- 目前三張表都是本刀新建，先留這個位置。
