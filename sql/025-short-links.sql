-- 短網址與點擊追蹤（2026-09-04）
--
-- 為什麼需要這張表：
--   規格 §6 要「短網址及點擊追蹤」，§7 的成效漏斗
--   （發送 → 已讀 → 點擊 → 加入購物車 → 購買 → 回購 → 封鎖）
--   其中「點擊」是我們唯一自己算得出來的一段——已讀由 LINE 決定要不要告訴我們，
--   購買在別人的系統裡，只有「他點了我們發出去的那個連結」是發生在我們自己的網域上。
--   這一段不記，漏斗就從第三格斷掉，而且**事後補不回來**：
--   點擊是瞬間事件，昨天沒攔到的那一下今天再怎麼查都查不出來。
--
-- 為什麼是兩張表而不是在連結上放一個 click_count 計數器：
--   計數器只能回答「幾次」，回答不了「誰、什麼時候、從哪個活動」。
--   而分眾要問的正是「點過這檔活動的人有誰」——那需要一列一筆。
--   計數器要的時候隨時可以從明細算出來，反過來不行。
--
-- ⚠️ 刻意不存 IP：
--   IP 在多數個資法規下屬於個人資料，而本專案的個資保存期限與刪除政策
--   至今未定（已知殘留）。政策未定之前先存起來，等於替未來的自己製造
--   一批「不知道什麼時候該刪、也不知道當初憑什麼收」的資料。
--   點擊分析真正需要的是「有多少不重複的人」，那由 member_id 回答，不是 IP。
--   之後若真的需要防刷，再用「雜湊後的 IP + 當日鹽」另開一刀，而不是原文落地。

-- ------------------------------------------------------------- short_links
CREATE TABLE IF NOT EXISTS short_links (
    id          BIGSERIAL   PRIMARY KEY,
    tenant_id   INTEGER     NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,

    -- 短碼**全域唯一，刻意不帶 tenant**。
    -- 理由是解析端的形狀決定的：顧客點進來的是 https://…/r/AbC2xyz，
    -- 網址上沒有品牌資訊，也不該有（品牌代稱塞進短網址就不短了，
    -- 而且等於把「這個品牌有在發活動」公開給任何看到網址的人）。
    -- 所以查詢只能靠 code 一把鑰匙開門，它就必須在全系統唯一。
    --
    -- 這個決定的代價要講清楚：短碼是**跨品牌共用的命名空間**，
    -- 猜到別家品牌的短碼就會被轉去別家的活動頁。可接受的理由有二——
    -- 一是短碼由密碼學亂數產生（57^7 ≈ 2^40.8），不是流水號，猜不到；
    -- 二是被猜到的後果只是看到一個本來就對外公開的行銷頁面。
    -- 換句話說：短碼保護的是「誰點了」的統計，不是目標網址的機密性。
    code        TEXT        NOT NULL,

    -- 轉址目標。建立時就固定，執行期任何來源都不能改（見 app/short_links.py）。
    -- 只收 https：LINE 訊息裡的 http 連結會被安靜地擋掉或降級，
    -- 顧客那端只會看到「點了沒反應」，而我們這端沒有任何錯誤可查。
    target_url  TEXT        NOT NULL,

    -- 活動代號。可空，因為短網址不一定屬於某檔活動（也可能只是官網連結）。
    -- 成效報表用它把同一檔活動的多條連結加總起來。
    campaign    TEXT,

    -- 誰建的。刻意用 TEXT 存操作者名稱而不是 FK 指向 admin_users：
    -- 人會離職、帳號會被刪，但「這條連結當初是誰開的」是歷史事實，
    -- 不該因為帳號消失而變成 NULL，更不該讓刪帳號因為 FK 而失敗。
    created_by  TEXT,

    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- 到期時間。可空＝永不過期。
    -- 為什麼要有：行銷連結指向的優惠頁會下架，過期後轉過去只是把顧客
    -- 送到一個 404 或一個已經不算數的價格——那比直接說「活動結束了」更傷。
    expires_at  TIMESTAMPTZ,

    -- 停用開關。與 expires_at 分開：一個是「時間到了」，一個是
    -- 「現在馬上給我關掉」（連結被貼到不該貼的地方、或活動頁出包）。
    -- 停用而不是刪除，因為刪掉之後既有的點擊明細就失去了歸屬。
    is_active   BOOLEAN     NOT NULL DEFAULT TRUE,

    UNIQUE (code)
);

-- 沒有另外替 code 建索引：上面的 UNIQUE (code) 已經帶了一個唯一索引，
-- 而轉址查詢（最熱的一條，每次顧客點擊都要跑）正是 code 等值查找。
-- 再建一個只會多一份要維護的索引，查詢計畫不會因此變好。

-- 後台會問「這檔活動底下有哪些連結」。campaign 常常是 NULL（非活動連結），
-- 用部分索引把那些列排除在外，索引小得多。
CREATE INDEX IF NOT EXISTS short_links_tenant_campaign_idx
    ON short_links (tenant_id, campaign) WHERE campaign IS NOT NULL;

-- ------------------------------------------------------- short_link_clicks
CREATE TABLE IF NOT EXISTS short_link_clicks (
    id          BIGSERIAL   PRIMARY KEY,
    link_id     BIGINT      NOT NULL REFERENCES short_links(id) ON DELETE CASCADE,

    -- 可空，而且**大多數時候就是空的**。
    -- 顧客從 LINE 點出去進到瀏覽器，那個請求身上沒有任何我們認得的身分；
    -- 要認得出人得靠發送時在網址上附帶識別碼，那是另一刀。
    -- 這裡設計成可空，是為了讓「認不出人」是一個正常狀態而不是錯誤——
    -- 若逼它非空，實作端就會被迫塞一個假的 member_id，那才是真正的髒資料。
    -- ON DELETE SET NULL：會員被刪（例如個資刪除請求）時點擊次數要留著，
    -- 因為那是活動成效，不是那個人的資料。
    member_id   BIGINT      REFERENCES members(id) ON DELETE SET NULL,

    clicked_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- 截斷後存（截斷在應用層做）。留 UA 只為了分辨「真人點擊 vs 預覽爬蟲」——
    -- LINE 與各家聊天軟體會替訊息裡的連結自動抓預覽，那些不是點擊。
    -- 不留完整 UA 也不做指紋：那會讓一個只是計數的功能變成追蹤器。
    user_agent  TEXT,

    -- 可空。從 LINE 點出來通常沒有 referer；有的時候能告訴我們
    -- 同一條連結被轉貼到哪裡去了。
    referer     TEXT
);

-- 成效報表的查詢形狀：「這條連結在這段期間被點了幾次」。
CREATE INDEX IF NOT EXISTS short_link_clicks_link_time_idx
    ON short_link_clicks (link_id, clicked_at DESC);
-- 分眾之後會問「點過這檔活動的人有誰」，那是從 member_id 出發的查找。
-- 部分索引：認不出人的那些列（多數）不必進索引。
CREATE INDEX IF NOT EXISTS short_link_clicks_member_idx
    ON short_link_clicks (member_id) WHERE member_id IS NOT NULL;
