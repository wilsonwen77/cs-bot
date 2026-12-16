-- 會員生日：只存月與日，刻意不存年（2026-09-04，純增量）
--
-- 這一刀只做一件事：讓 members 記得住「幾月幾號要祝他生日快樂」。
-- 而這一刀最重要的決定，是**不存年份**。以下是理由，寫在這裡而不是
-- 某份文件裡，因為之後一定會有人想加 birth_year，那時他該先看到這一段。
--
-- ------------------------------------------------------- 為什麼不存年份
--
-- 1. 生日祝福需要的資訊只有月與日。存年份不會讓祝福更準，只會多存一項。
--
-- 2. 年份不是「多一欄」，是**多一種個資**。有了年份就有年齡，而年齡一旦
--    在資料庫裡，就一定會有人拿它去做別的事：依年齡分眾、依年齡推薦、
--    依年齡定價。那些都是與「祝你生日快樂」不同的蒐集目的，
--    而個資法要的是「特定目的必要範圍」——不同目的要另外取得同意。
--    先存起來再想用途，順序正好相反。
--
-- 3. 外洩時的傷害不同。完整生日是身分驗證最常見的題目之一（銀行、
--    電信、密碼重設）。姓名＋完整生日外洩，等於幫別人備好了半組答案；
--    姓名＋月日則不是。同一份外洩事故，兩者的後果不在同一個量級。
--
-- 4. 顧客填的意願不同。「生日（不用填年）」的填答率會高於完整生日，
--    而我們要的是那個月日。
--
-- ------------------------------------------------------------ 代價（誠實列出）
--
--   * 算不出年齡，做不了「滿 18 歲才能參加」這種驗證。
--   * 做不了「逢十歲送大禮」。
--   * 生日祝福無法標示「第幾次陪你過生日」。
--
-- 這些代價都是真的。要拿回其中任何一項，都得重新向顧客蒐集年份，
-- 而那是一個要重新取得同意的決定，不是一次偷偷加欄位的 migration。
-- 換句話說：這裡把「加年份」變成一件需要有人明確決定的事，這是刻意的。
--
-- ----------------------------------------------- 收集端也必須不碰年份
--
-- 只在 members 存月日並不能讓年份消失：如果收集用的表單是一題 date 題，
-- 完整生日（含年份）會原封不動留在 form_responses.answers 裡，
-- 上面四點就全部白寫了。所以收集端要問「月」與「日」兩題
-- （見 app/birthdays.collect_from_form 的說明），年份從頭到尾不存在。
--
-- ------------------------------------------------------------- 閏日 2/29
--
-- 只存月日的直接後果：2/29 出生的人在平年沒有生日。
-- 處理方式寫在 app/birthdays._match_pairs——平年時把 2/29 併到 2/28 祝賀，
-- 取的是「無相當日者以該月末日為準」這個在台灣民法算期間時就在用的慣例。
-- 為什麼不併到 3/1：3/1 已經是三月，而當事人說的是「我二月生的」。

ALTER TABLE members
    -- SMALLINT 而不是 INTEGER：這兩欄的值域是 1..12 與 1..31，
    -- 而 members 是全庫最會長大的表之一，每列省 4 bytes 是免費的。
    ADD COLUMN IF NOT EXISTS birth_month         SMALLINT,
    ADD COLUMN IF NOT EXISTS birth_day           SMALLINT,

    -- 這個生日是哪裡來的：'form:birthday'、'agent:wilson'……
    -- 之後一定會有人問「這個日期是誰填的」，尤其在祝錯人之後。
    ADD COLUMN IF NOT EXISTS birthday_source     TEXT,
    -- 最後一次更新時間。與 updated_at 分開：一個是「這列有沒有動過」，
    -- 一個是「生日這件事有沒有動過」，而後者才是稽核要看的。
    ADD COLUMN IF NOT EXISTS birthday_updated_at TIMESTAMPTZ;

-- 月日的合法性交給資料庫，而不是只交給 app/birthdays 的驗證。
-- 程式會被改、會被繞過（手動補資料、匯入腳本），而一筆 2 月 30 日
-- 不會在寫入時出事，會在某年二月的名單裡安靜地少一個人。
--
-- CASE 那一段允許 2/29：只存月日的世界裡 2/29 是一個合法的生日，
-- 它只是有些年份不出現（見上面的閏日說明）。
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname='members_birthday_month_day_check') THEN
        ALTER TABLE members
            ADD CONSTRAINT members_birthday_month_day_check CHECK (
                -- 兩欄同進同出。只有月沒有日的「生日」祝不了，
                -- 但它看起來像有資料，於是報表會顯示「已收集」。
                --
                -- ⚠️ 第二個分支的兩個 IS NOT NULL 看起來多餘，其實是這條約束
                --    唯一擋得住「只有月沒有日」的地方。CHECK 的結果是 NULL 時
                --    Postgres 當作**通過**，而 `birth_day >= 1` 在 birth_day
                --    是 NULL 時就是 NULL——少了這兩句，整條約束會安靜地放行。
                --    （實測抓到的：2/30 擋得住，3/NULL 擋不住。）
                (birth_month IS NULL AND birth_day IS NULL)
                OR (birth_month IS NOT NULL AND birth_day IS NOT NULL
                    AND birth_month BETWEEN 1 AND 12
                    AND birth_day >= 1
                    AND birth_day <= CASE birth_month
                                         WHEN 2 THEN 29
                                         WHEN 4 THEN 30
                                         WHEN 6 THEN 30
                                         WHEN 9 THEN 30
                                         WHEN 11 THEN 30
                                         ELSE 31
                                     END)
            );
    END IF;
END $$;

-- 「今天誰生日」是每天要問一次的查詢，而絕大多數會員沒有填生日。
-- 部分索引讓沒填的那些人完全不佔索引空間，也不必被掃到。
CREATE INDEX IF NOT EXISTS members_birthday_idx
    ON members (tenant_id, birth_month, birth_day)
    WHERE birth_month IS NOT NULL;
