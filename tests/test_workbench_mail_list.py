# -*- coding: utf-8 -*-
"""工作台改成 Gmail 式條列之後，功能一個都不能少。

2026-09-08 團隊：「列表要成為條列化 像是 gmail」。
做法是把整張工單卡包進 <details class='mail-item'>，<summary> 是那一行。

**這一份最重要的不是「長得像不像 Gmail」，是「收起來之後功能還在不在」。**
UI 改版最典型的壞法是：畫面變乾淨了、按鈕掉了一顆，而畫面本身看起來完全正常——
沒有紅字、沒有例外，只是客服再也回不了那位顧客。所以下面每一條可見性斷言，
都配一條對應的「功能還在」斷言。

渲染方式沿用 test_workbench_behaviour：真的呼叫 handler、數 HTML，
不是對 admin.py 的原始碼做字串比對（那種斷言 2026-09-01 被證明是假綠）。
"""
from __future__ import annotations

import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_workbench_behaviour import make_row, render  # noqa: E402

MAIL_ITEM = re.compile(r"<details class='mail-item[^']*'")
SUMMARY = re.compile(r"<summary class='mail-row'>(.*?)</summary>", re.S)
CLASSES = re.compile(r"<details class='(mail-item[^']*)'")


STYLE = re.compile(r"<style>.*?</style>", re.S)


def body(html: str) -> str:
    """整頁扣掉 `<style>` 那一塊。

    那一塊有 18KB 的 CSS，而且**註解是中文的**——於是任何
    `assertIn("顧客傳的圖片", html)` / `assertNotIn(...)` 都可能命中一段註解，
    而不是命中畫面上真的有那段文字。

    我在這一份檔案裡踩過三次（unread、mail-head、顧客傳的圖片），
    前兩次都是逐條改斷言，第三次才承認這是結構性的：
    **只要頁面裡有一大段中文註解，對整頁做文字斷言就永遠不可靠。**
    所以改成從源頭把它拿掉，而不是每次再想一個更精確的字串。
    """
    return STYLE.sub("", html)


def row_classes(html: str) -> list[str]:
    """每一列的 class 字串。

    第一版直接對整頁 assertNotIn("unread")，結果紅在 CSS 上——
    `.mail-item.unread>summary{...}` 也含這個字。整頁裡任何一段不相干的文字
    都能推翻一個關於「這一列長怎樣」的斷言，那個斷言就不是在講這一列。
    （test_workbench_behaviour.ticket_cards 的註解 2026-09-05 就記過同一件事。）
    """
    return CLASSES.findall(html)


class MailListShapeTests(unittest.TestCase):
    def test_every_ticket_is_one_row(self):
        """母體先立起來：10 張工單就要有 10 列，不多不少。"""
        html = render([make_row(i, hours_ago=50 - i) for i in range(10)])
        self.assertEqual(10, len(MAIL_ITEM.findall(html)))
        self.assertEqual(10, len(SUMMARY.findall(html)))

    def test_the_row_has_the_five_columns(self):
        """2026-10-06 再改版：六欄精簡成五欄的三個 grid 欄位＝時間／名稱·需求／負責人
        （未讀點與動作鈕是另外兩格）。來源與問題分類不再各佔一欄，收進「名稱·需求」欄的小字；
        狀態不再獨立成欄——負責人欄的「待接手」＋整列明暗已足以辨識。這是刻意的取捨。
        """
        html = render([make_row(0, hours_ago=3)])
        row = SUMMARY.findall(html)[0]
        for col in ("mail-time", "mail-name", "mail-owner"):
            with self.subTest(column=col):
                self.assertIn(f"mail-col {col}", row, f"少了 {col} 這一欄")
        # 來源與問題分類收進名稱欄：以小字呈現，不再是獨立 grid 欄。
        self.assertIn("class='mail-source'", row, "來源沒收進名稱欄")
        self.assertIn("class='mail-kind'", row, "問題分類沒收進名稱欄")
        # 狀態不再是獨立欄（mail-state 已移除）。
        self.assertNotIn("mail-col mail-state", row, "狀態又變回獨立一欄了")
        self.assertIn("uttec", row, "來源看不出是哪個品牌")
        self.assertIn("等待 3 小時", row, "時間欄看不出等多久")

    def test_source_says_which_channel_not_which_brand(self):
        """來源＝顧客從哪個管道進來（團隊 澄清：LINE 或是網路站）。

        2026-10-06 再改版後它收進名稱欄的 `mail-source` 小字，不再是獨立欄；
        但「管道在前、品牌退成更小字」這個語意不變。
        """
        html = render([make_row(0, hours_ago=1)])
        # 2026-10-16 團隊 全 A Q2：mail-source 新增 data-ch 屬性讓 CSS 分 line/web 底色。
        src = re.search(r"<span class='mail-source'(?: data-ch='[^']*')?>(.*?)</span>",
                        SUMMARY.findall(html)[0], re.S).group(1)
        self.assertIn("LINE", src, "來源沒說是哪個管道")
        self.assertIn("<small>uttec</small>", src, "品牌不該整個消失，只是退成小字")
        self.assertFalse(src.startswith("uttec"), "品牌又跑回來源的主位了")

    def test_a_web_customer_is_labelled_in_chinese(self):
        row_data = make_row(0, hours_ago=1)
        row_data["channel"] = "web"
        html = render([row_data])
        self.assertIn("網頁", SUMMARY.findall(html)[0])

    def test_an_unknown_channel_is_shown_as_is(self):
        """查無對照時原樣顯示，不落到「其他」——理由同問題分類那一欄。"""
        row_data = make_row(0, hours_ago=1)
        row_data["channel"] = "instagram"
        html = render([row_data])
        self.assertIn("instagram", SUMMARY.findall(html)[0])

    def test_the_kind_column_carries_what_the_customer_actually_said(self):
        """問題分類欄放顧客講的那句話，分類退成小字（團隊 澄清）。

        掃視時「他要什麼」比「系統怎麼歸類」更能決定先接哪一張。
        """
        html = render([make_row(3, hours_ago=1)])
        kind = re.search(r"<span class='mail-kind'>(.*?)</span>",
                         SUMMARY.findall(html)[0], re.S).group(1)
        self.assertIn("第 3 位顧客的問題", kind, "看不到顧客實際講了什麼")
        self.assertIn("<small>顧客要求真人</small>", kind, "分類不該消失，只是退成小字")

    def test_a_long_question_is_truncated_so_the_row_stays_one_line(self):
        """節略版就是要截斷。不截的話一列被撐開，條列就不成立了。"""
        row_data = make_row(0, hours_ago=1)
        row_data["transcript"] = "顧客：" + "很長的需求描述" * 40
        html = render([row_data])
        kind = re.search(r"<span class='mail-kind'>(.*?)<small>",
                         SUMMARY.findall(html)[0], re.S).group(1)
        self.assertIn("…", kind, "超長內容沒有被截斷")
        self.assertLessEqual(len(kind), 65, f"節略版長度 {len(kind)}，會撐爆一列")

    def test_the_row_does_not_repeat_the_verbose_three_state_text(self):
        """2026-10-06 再改版：狀態不再獨立成欄。列上不出現「等待客服接手」這種三態長字樣，
        那些完整字樣只在展開後的卡片裡（見下一條反面測試）。負責人欄的「待接手」仍回答
        「還沒人接」——同一件事不再寫兩次。
        """
        row = SUMMARY.findall(render([make_row(0, hours_ago=1)]))[0]
        self.assertNotIn("等待客服接手", row, "列上不該再出現三態的長字樣")
        self.assertIn("待接手", row, "負責人欄仍要回答『還沒人接』")
        # 已結案列靠整列明暗（.mail-item.done）與動作鈕辨識，不在列上重印「已結案」。
        done_row = SUMMARY.findall(render([make_row(0, hours_ago=1, resolved=True)]))[0]
        self.assertNotIn("進行中", done_row)

    def test_the_three_states_survive_inside_the_expanded_card(self):
        """反面：列上簡化成兩種，但三態資訊不可以整個消失。

        少了這一條，把三態直接刪掉也會讓上一條通過。
        """
        html = render([make_row(0, hours_ago=1)])
        self.assertIn("等待客服接手", html, "展開後也看不到「還沒人接」了")

    def test_the_header_labels_match_the_columns(self):
        """表頭與資料列要同寬同數。表頭多一欄少一欄都會讓整張表錯開。

        2026-10-06 五欄：未讀點（空表頭）／時間／名稱·需求／負責人／動作鈕（空表頭）。
        `--mail-cols` 五值＝這裡五個 <span>＝row() summary 五格，三者一致。
        """
        html = render([make_row(0, hours_ago=1)])
        head = re.search(r"<div class='mail-head'>(.*?)</div>", html, re.S).group(1)
        for label in ("時間", "名稱 · 需求", "負責人"):
            with self.subTest(label=label):
                self.assertIn(f">{label}<", head)
        # 第一格是未讀圓點的空表頭佔位，最後一格是動作鈕的空表頭佔位；
        # 兩個空格都必須在，否則資料列會比表頭多／少一格而整排錯開。
        self.assertEqual(5, head.count("<span"), "表頭欄數與資料列對不上")

    def test_an_empty_list_has_no_header(self):
        """沒有工單時不印表頭。六個欄名底下空無一物，看起來像載入失敗。

        斷言的是**標籤**不是 class 名：`.mail-head{...}` 那段 CSS 永遠在頁面上，
        對整頁 assertNotIn("mail-head") 會恆紅。
        我在這一份檔案裡犯過兩次同型（第一次是 unread），而且第二次就發生在
        寫完 row_classes() 那段防呆註解之後——**新學到的東西不會均勻生效，
        它在你注意的那一格生效、在沒注意的那一格失效。**
        """
        html = render([])
        self.assertNotIn("<div class='mail-head'>", html)
        self.assertIn("目前沒有顧客在等真人客服", html)

    def test_a_customer_who_left_no_name_says_so(self):
        """沒留姓名時要講人話。

        `_summary_field` 查無資料回的是「—」，直接印出來看起來像資料壞了。
        """
        html = render([make_row(0, hours_ago=1)])
        self.assertIn("未留姓名", SUMMARY.findall(html)[0])

    def test_the_name_comes_from_the_transcript_when_the_customer_gave_one(self):
        """反面：真的有姓名時要顯示姓名，不可以一律印「未留姓名」。"""
        row_data = make_row(0, hours_ago=1)
        row_data["transcript"] = "姓名：陳先生\n聯絡方式：0912345678\n"
        html = render([row_data])
        row = SUMMARY.findall(html)[0]
        self.assertIn("陳先生", row)
        self.assertNotIn("未留姓名", row)

    def test_reason_codes_are_shown_in_chinese(self):
        html = render([make_row(0, hours_ago=1)])
        self.assertIn("顧客要求真人", SUMMARY.findall(html)[0])
        self.assertNotIn("user_request", SUMMARY.findall(html)[0])

    def test_an_unknown_reason_code_is_shown_as_is(self):
        """對照表查無此鍵時原樣顯示代碼，不落到「其他」。

        新增一種轉真人理由卻忘了補中文時，畫面露出代碼會提醒有人補；
        落到「其他」則是安靜地跟真正的其他混在一起，再也數不出來。
        """
        row_data = make_row(0, hours_ago=1)
        row_data["reason"] = "brand_new_reason"
        html = render([row_data])
        self.assertIn("brand_new_reason", SUMMARY.findall(html)[0])

    def test_an_unclaimed_ticket_says_so_in_the_owner_column(self):
        html = render([make_row(0, hours_ago=1)])
        self.assertIn("待接手", SUMMARY.findall(html)[0])

    def test_a_claimed_ticket_shows_the_agent_name(self):
        row_data = make_row(0, hours_ago=1)
        row_data["assigned_session_id"] = "11111111-1111-1111-1111-111111111111"
        row_data["assigned_agent_name"] = "林小姐"
        html = render([row_data])
        row = SUMMARY.findall(html)[0]
        self.assertIn("林小姐", row)
        self.assertNotIn("待接手", row)

    def test_columns_cannot_be_pushed_off_screen_by_long_content(self):
        """每一欄都要能被截斷。

        這一條只能對 CSS 做字串比對（沒有瀏覽器就量不到實際寬度），
        證明力比其他條弱，**刻意寫明**。它擋的是「有人把 min-width:0 拿掉」——
        grid 子項預設 min-width:auto，內容再長也不縮，右邊的欄會被擠出畫面。
        """
        html = render([make_row(0, hours_ago=1)])
        self.assertIn(".mail-col{min-width:0;overflow:hidden;text-overflow:ellipsis", html)

    def test_unclaimed_tickets_look_unread(self):
        """沒人接手的＝Gmail 的未讀。"""
        html = render([make_row(0, hours_ago=2)])
        self.assertEqual(["mail-item open unread"], row_classes(html))
        self.assertIn("<span class='mail-dot'></span>", SUMMARY.findall(html)[0])

    def test_resolved_tickets_do_not_look_unread(self):
        """反面：已結案的不可以也是未讀。

        少了這一條，把每一列都標成 unread 也會讓上一條通過。
        """
        html = render([make_row(0, hours_ago=9, resolved=True)])
        self.assertEqual(["mail-item done"], row_classes(html))
        self.assertNotIn("mail-dot", SUMMARY.findall(html)[0])

    def test_the_three_oldest_open_tickets_start_expanded(self):
        """最該處理的三位一進頁面就是展開的，其餘收合。

        排序鍵是「等最久的在前」，所以前三張就是等最久的三位。
        """
        html = render([make_row(i, hours_ago=100 - i) for i in range(10)])
        self.assertEqual(3, len(re.findall(r"<details class='mail-item[^']*' open", html)))

    def test_resolved_tickets_never_start_expanded(self):
        html = render([make_row(i, hours_ago=100 - i, resolved=True) for i in range(10)])
        self.assertEqual(0, len(re.findall(r"<details class='mail-item[^']*' open", html)))


class MasterDetailLayoutTests(unittest.TestCase):
    """雙欄主從改版（團隊 2026-10-05）：每列有主動作鈕、右欄容器與收合鈕都要在。

    這幾條守的是「結構還在」——實際的搬移與降級是 JS 行為（沒有瀏覽器測不到），
    所以這裡只確認伺服器端吐出了這些鉤子；它們不在，前端整套就無從掛起。
    動作鈕刻意用 mail-act-btn 而非 handoff-claim-primary，不干擾 test_claim_discoverability。
    """

    def test_every_row_has_a_primary_action_button(self):
        html = render([make_row(i, hours_ago=50 - i) for i in range(5)])
        rows = SUMMARY.findall(html)
        self.assertEqual(5, len(rows))
        for i, row in enumerate(rows):
            with self.subTest(row=i):
                self.assertIn("mail-act-btn", row, "這一列沒有列上主動作鈕")
                self.assertIn("class='mail-act'", row, "動作鈕沒有放進第八格 mail-act")

    def test_an_unclaimed_row_action_really_submits_the_claim(self):
        """未接手列的主動作鈕是真的送出接手表單，而且帶上線鎖（data-needs-online），不是裝飾。"""
        row = SUMMARY.findall(render([make_row(0, hours_ago=2)]))[0]
        self.assertIn("action='/admin/handoffs/1000/claim'", row)
        self.assertIn("data-needs-online", row)

    def test_a_claimed_but_not_mine_row_only_offers_view(self):
        """別人接走的列不給接手表單（不會誤搶單），只給查看。"""
        row_data = make_row(0, hours_ago=2)
        row_data["assigned_session_id"] = "99999999-9999-9999-9999-999999999999"
        row_data["assigned_agent_name"] = "別的客服"
        row = SUMMARY.findall(render([row_data]))[0]
        self.assertIn("查看", row)
        self.assertNotIn("/claim", row, "別人接走的列不該再出現接手表單")

    def test_the_detail_pane_container_exists(self):
        html = render([make_row(0, hours_ago=2)])
        self.assertIn('class="wb-split"', html, "缺少雙欄主從外層容器")
        self.assertIn('class="wb-detail"', html, "缺少右欄工單內容容器")
        self.assertIn('class="wb-detail-body"', html, "缺少右欄內容掛載點")

    def test_the_collapse_button_exists(self):
        html = render([make_row(0, hours_ago=2)])
        self.assertIn("wb-collapse-btn", html, "缺少收合清單的按鈕")
        self.assertIn("收起清單", html)

    def test_the_mail_action_button_is_not_the_claim_primary_class(self):
        """反面：動作鈕不可以叫 handoff-claim-primary，否則會被 test_claim_discoverability
        的 _claim_button_segment 當成控制區的接手鈕而量錯對象。"""
        row = SUMMARY.findall(render([make_row(0, hours_ago=2)]))[0]
        self.assertNotIn("handoff-claim-primary", row)


class CustomerFaceAndPhotosTests(unittest.TestCase):
    """2026-09-09 團隊：「有 LINE 的資料就要顯示出來包含照片」、
    「/admin/media 同步在留言清單中，也要有」。

    兩件事分開測，因為它們壞的方式不同：
    頭像壞了是「看不出這是誰」，圖片壞了是「看不到他傳了什麼」。
    """

    def test_a_line_member_shows_their_real_name_and_avatar(self):
        html = render([make_row(0, hours_ago=1, member_id=7,
                                member_name="林小姐",
                                member_picture="https://sprofile.line-scdn.net/abc")])
        row = SUMMARY.findall(html)[0]
        self.assertIn("林小姐", row, "有會員名字卻沒顯示")
        self.assertIn("https://sprofile.line-scdn.net/abc", row, "有頭像卻沒顯示")
        self.assertIn("referrerpolicy='no-referrer'", row,
                      "頭像沒擋 referrer，會把後台網址洩給 LINE 的 CDN")

    def test_a_customer_without_an_avatar_still_lines_up(self):
        """反面：沒頭像的不能留一個空洞，否則兩種列會左右對不齊。"""
        row = SUMMARY.findall(render([make_row(0, hours_ago=1)]))[0]
        self.assertIn("mail-avatar", row, "沒有頭像位置，這一列會比別列短")
        self.assertIn("未留姓名", row)

    def test_a_non_https_avatar_is_refused(self):
        """資料庫裡的網址不可信——寫入端擋過不代表每一列都乾淨。

        少了這一條，一個 http:// 或 javascript: 的值會直接進 <img src>。
        """
        row = SUMMARY.findall(render([make_row(
            0, hours_ago=1, member_name="王先生",
            member_picture="http://evil.example/x.jpg")]))[0]
        self.assertNotIn("evil.example", row, "非 https 的頭像網址被放進了 img src")
        self.assertIn("mail-avatar-none", row, "擋掉之後要退回字首替身，不是留空")

    def test_customer_photos_appear_in_the_ticket(self):
        html = render([make_row(0, hours_ago=1, media_ids=[11, 12])])
        self.assertIn("顧客傳的圖片（2 張）", body(html))
        self.assertIn("/admin/media/11/content", html)
        self.assertIn("/admin/media/12/content", html)

    def test_photos_go_through_the_existing_audited_route(self):
        """圖片要走既有的 /admin/media/<id>/content。

        那條路由有自己的權限檢查與稽核；這裡若自行讀檔案，
        等於在後台多開一個沒人看守的門。
        """
        html = render([make_row(0, hours_ago=1, media_ids=[11])])
        self.assertNotIn("storage_key", body(html))
        self.assertNotIn("data:image", body(html), "圖片被內嵌了，繞過了那條路由的權限檢查")

    def test_photos_stay_out_of_the_collapsed_row(self):
        """縮圖不可以出現在收合的那一列。

        列上放圖會讓每列高度不一，條列就不能用掃的——而「可以用掃的」
        正是這一頁改成六欄的全部理由。
        """
        html = render([make_row(0, hours_ago=1, media_ids=[11, 12])])
        row = SUMMARY.findall(html)[0]
        self.assertNotIn("/admin/media/", row)

    def test_a_ticket_without_photos_shows_no_photo_block(self):
        """反面：沒有圖片時不留一個空的「顧客傳的圖片（0 張）」。"""
        html = render([make_row(0, hours_ago=1)])
        self.assertNotIn("顧客傳的圖片", body(html))


class NothingGotLostTests(unittest.TestCase):
    """條列化之後，原本能做的事全部還要能做。

    每一條都對應一個客服真的會做的動作。這些控制項現在藏在收合裡，
    「看不到」是設計；「不存在」是把功能弄丟了——兩者在畫面上很像。
    """

    def test_an_unclaimed_ticket_still_has_its_claim_button(self):
        html = render([make_row(0, hours_ago=2)])
        self.assertIn("/admin/handoffs/1000/claim", html)
        self.assertIn("接手顧客並開始服務", html)

    def test_the_transcript_is_still_there(self):
        html = render([make_row(0, hours_ago=2)])
        self.assertIn("<details class='ticket-log'", html)
        self.assertIn("第 0 位顧客的問題", html)

    def test_the_note_form_is_still_there(self):
        html = render([make_row(0, hours_ago=2)])
        self.assertIn("/admin/handoffs/1000/note", html)

    def test_the_reason_and_member_link_survive(self):
        """轉真人的理由與顧客檔案連結，展開後都還要在。

        原本斷言的是原始代碼 `user_request`；2026-09-08 起展開的卡片也改印中文，
        所以這裡跟著改成中文。**行為是我刻意改的，測試紅得對**——
        這種紅要改測試，不是改回程式。
        """
        html = render([make_row(0, hours_ago=2, member_id=77)])
        self.assertIn("顧客要求真人", html)
        self.assertIn("/admin/members/77", html)

    def test_the_anchor_link_from_other_pages_still_lands(self):
        """今日顧客摘要那一頁用 #handoff-<id> 連過來，錨點不可以消失。

        錨點原本在 <article> 上，改版後搬到外層 <details>——搬對地方很重要：
        錨點若留在收合內容裡，瀏覽器捲過去但那一段是隱藏的，
        使用者會看到一個「跳了、但什麼都沒有」的畫面。
        """
        html = render([make_row(0, hours_ago=2)])
        self.assertIn("id='handoff-1000'", html)
        anchor_pos = html.index("id='handoff-1000'")
        summary_pos = html.index("<summary class='mail-row'>", anchor_pos - 200)
        self.assertLess(anchor_pos, summary_pos,
                        "錨點在 summary 之後＝落在收合內容裡，跳過去會是空的")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
