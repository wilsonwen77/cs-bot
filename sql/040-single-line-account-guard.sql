-- 一個品牌暫時只能掛一個啟用中的 LINE 官方帳號（2026-09-06）
--
-- 這支是**倒退一步的暫時擋板**，不是新功能。sql/026 刻意拿掉了
-- tenant_channels 的 UNIQUE (tenant_id, kind)，讓一個品牌可以掛多個官方帳號；
-- 那個方向沒有錯，錯在只走了一半。
--
-- 走完的那一半：members 與 member_events 都補上了 channel_account_id，
-- 所以「他是從哪個官方帳號來的」在會員資料裡分得開。
--
-- 沒走的那一半，是真正會出事的一半：
--
--   1. conversations 的唯一鍵仍是 (tenant_id, channel, external_user_id)
--      （app/store.py 的 get_or_create_conversation），不含帳號座標。
--      同一個 Provider 底下兩個官方帳號給出的 LINE userId 是同一組，
--      所以同一個人分別在 A、B 兩個帳號說的話，會被併進同一通對話。
--
--   2. 人工回覆取憑證時（app/admin.py 的 _handoff_delivery_row）
--      JOIN 條件只有 tenant_id = c.tenant_id AND kind = 'line' AND is_active，
--      沒有帳號條件，fetchrow 拿到哪一列算哪一列。
--
-- 兩件事合起來的結果是**不會報錯的錯**：客服打字、按送出、畫面顯示成功、
-- 顧客也真的收到了，只是寄件人是另一個官方帳號。沒有例外、沒有紅字、
-- 沒有任何一個報表看得出來。第二個帳號掛上去的那一刻就開始錯。
--
-- 所以在 conversations 補上帳號座標之前，先讓「掛第二個」這個動作本身失敗。
--
-- ------------------------------------------------------------------
-- 為什麼擋在資料庫，不擋在後台程式
--
-- 因為後台根本不是那道門。app/admin.py 的品牌設定表單只有在
-- 「這個品牌一列 line 都沒有」時才 INSERT，有了就永遠 UPDATE 第一列
--（SELECT ... ORDER BY id LIMIT 1）——它建不出第二個帳號。
-- 全庫查過，應用程式裡再也沒有第二處 INSERT INTO tenant_channels。
--
-- 也就是說今天唯一掛得上第二個帳號的路，是有人直接下 SQL。
-- 擋在 Python 裡的護欄看不到那條路；擋在資料庫裡的看得到每一條。
--
-- ------------------------------------------------------------------
-- 為什麼是「索引 + 觸發器」兩個物件，而不是一個
--
-- 索引負責兩件觸發器做不到的事：併發下的正確性（兩個連線同時插入時，
-- 觸發器的 SELECT 看不見對方未提交的那一列），以及**被看得見**——
-- scripts/preflight.py 靠索引／約束／欄位這類目錄物件判斷一支遷移套了沒有，
-- 觸發器不在它認得的哨兵種類裡。沒有索引的話，這支在正式庫套了沒有，
-- 現有工具答不出來。
--
-- 觸發器負責索引做不到的一件事：把「為什麼現在不能掛」講給人聽。
-- 唯一索引撞上去只會吐 duplicate key value violates unique constraint，
-- 看到的人只知道被擋，不知道被擋的是什麼、也不知道要做什麼才解得開。
--
-- ------------------------------------------------------------------
-- 這支要怎麼移除（把多帳號做完之後）
--
--   1. conversations 加 channel_account_id，唯一鍵改成
--      (tenant_id, channel, channel_account_id, external_user_id)；
--      照 026 的做法先建新鍵再拆舊鍵。
--   2. line_channel 的 _handle_event 把 account_id 傳進 get_or_create_conversation。
--   3. _handoff_delivery_row 的 JOIN 加上 tc.id = c.channel_account_id。
--   4. 上面三步都上線之後，才 DROP 這支的觸發器與索引。

BEGIN;

-- 停用中的第二列刻意不擋：先把新帳號的憑證存好、確認無誤再切換，
-- 比「只能在正式流量上直接換」安全。條件裡的 is_active 就是這個意思。
CREATE UNIQUE INDEX IF NOT EXISTS tenant_channels_one_active_line_idx
    ON tenant_channels (tenant_id)
    WHERE kind = 'line' AND is_active;

CREATE OR REPLACE FUNCTION tenant_channels_block_second_line_account()
RETURNS trigger AS $$
DECLARE
    other_count INTEGER;
BEGIN
    -- 只管「啟用中的 LINE」。web 通道、停用中的列、其他 kind 一律放行。
    IF NEW.kind <> 'line' OR NOT NEW.is_active THEN
        RETURN NEW;
    END IF;

    -- 排除自己：既有那一列換 token、改 destination、重存一次都不該被擋。
    -- UPDATE 時 NEW.id 是既有值；INSERT 時 id 由序列產生，不會撞到任何既有列。
    SELECT count(*) INTO other_count
      FROM tenant_channels
     WHERE tenant_id = NEW.tenant_id
       AND kind = 'line'
       AND is_active
       AND id IS DISTINCT FROM NEW.id;

    IF other_count > 0 THEN
        RAISE EXCEPTION
            'LINE_SECOND_ACCOUNT_BLOCKED：品牌 % 已經有一個啟用中的 LINE 官方帳號，現在還不能掛第二個。',
            NEW.tenant_id
        USING
            ERRCODE = 'LN001',
            DETAIL = '對話的唯一鍵是 (tenant_id, channel, external_user_id)，'
                     '不含「這通對話是從哪一個官方帳號進來的」。'
                     '同一個 LINE Provider 底下不同官方帳號拿到的 userId 是同一組，'
                     '所以兩個帳號的對話會被併成同一通；而人工回覆取憑證的 JOIN'
                     '（app/admin.py 的 _handoff_delivery_row）也沒有帳號條件，'
                     'fetchrow 拿到哪一列算哪一列。'
                     '結果是客服打字、按送出、畫面顯示成功、顧客也收到了，'
                     '只是寄件人是另一個官方帳號——全程不會有任何錯誤訊息。',
            HINT = '要換帳號：先把舊那一列 is_active 設為 false，再新增新的。'
                   '要真的同時掛兩個：先讓 conversations 帶上 channel_account_id'
                   '（members 與 member_events 已經在 sql/026 補過），'
                   '把 _handoff_delivery_row 的 JOIN 加上帳號條件，'
                   '再移除 sql/040 的 tenant_channels_block_second_line_account 與 '
                   'tenant_channels_one_active_line_idx。';
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS tenant_channels_block_second_line_account_trg ON tenant_channels;

-- BEFORE 而不是 AFTER：要在那一列真的寫進去之前就攔下來，
-- 錯誤訊息才是「你不能做這件事」，而不是「你做了、然後被回滾了」。
CREATE TRIGGER tenant_channels_block_second_line_account_trg
    BEFORE INSERT OR UPDATE ON tenant_channels
    FOR EACH ROW
    EXECUTE FUNCTION tenant_channels_block_second_line_account();

COMMIT;
