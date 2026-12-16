"""工作台版面：讓客服看得到要做的事，而不是先讀兩頁說明。

2026-09-01 第一次真的用瀏覽器打開這個頁面（在 127.0.0.1:8100 開拋棄式令牌的預覽站），
量到的東西比想像中糟：

    頁面高度      16,435px（18 個螢幕）   60 張工單全部攤開，沒有分頁也沒有收合
    工單欄寬      411px                  真正要做事的清單
    說明欄寬      781px                  「處理順序」四行固定說明，只有 234px 高
    右側空白      15,437px               說明底下整片空的
    第一張工單    等 149 小時的那位       還在等的顧客裡等最久的排在第 44 張

排序那一列我一開始寫成「等 672 小時的排第 53 張」，那是錯的：那張**已經結案**，
新舊排序對已結案列的結果完全相同，它從頭到尾沒有移動過。
真正的改善是「還在等的 44 位裡，等最久的從第 44 張移到第 1 張」。
（會誤認是因為當時的 age_label 對已結案工單也用 now - created_at，
數字會一直長大，看起來像有人等了 672 小時。）

也就是說：欄寬配反了、清單沒有上限、排序把最急的顧客沉到底。
這幾個測試釘住修好之後的行為，因為它們每一項都很容易在下次調版時被改回去。
"""
from __future__ import annotations

import builtins
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".venv" / "Lib" / "site-packages"))
sys.path.insert(0, str(ROOT))

from fastapi.routing import APIRoute

from app import admin

ADMIN = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")


# 網址上的哪些名字會遮蔽 Python 內建函式。
#
# 這裡問的是 FastAPI 本人（`route.dependant.query_params`），不是原始碼長相：
# 一個參數對外叫什麼，決定權在 `Query(alias=...)`，而 alias 是一個真的物件屬性。
# 註解怎麼寫、宣告怎麼換行，signature 都不會變。
def _admin_query_params() -> list[tuple[str, str, str, object]]:
    """回傳 [(路由路徑, 網址上的名字, Python 這側的參數名, 型別)]。

    兩個名字都要看。`alias` 決定網址長什麼樣，`name` 決定函式裡那個區域變數
    叫什麼——遮蔽內建函式的是後者，而網址難不難看是前者。
    第一版只取了 `field.name`，因為這支路由的兩個名字剛好都叫 page，
    怎麼看都正常；是拿 AST 把 `alias="page"` 改成 `alias="all"` 之後
    測試「該紅卻沒紅」，才發現量錯了欄位。沒做那次突變，這條護欄會是裝飾品。
    """
    found = []
    for route in admin.router.routes:
        if not isinstance(route, APIRoute):
            continue
        for field in route.dependant.query_params:
            found.append((route.path, field.alias or field.name, field.name,
                          getattr(field.field_info, "annotation", None)))
    return found


# 已經存在的遮蔽，逐處具名放行。**這份清單只出不進。**
#
# `/admin/customers?range=` 在本次汰換之前就在了，舊的 `assertNotIn('alias="all"')`
# 只找 all 這一個字，所以從來沒看見它。它目前不是活的臭蟲——那支函式的第一件事
# 就是把值轉存成 `range_key`，本體沒有呼叫 `range()`——但它是下一顆。
# 這次不順手改，是因為 admin.py 現在有別的寫者未提交的改動，
# 改參數名要一併動網址、模板與連結，不該摻在一次護欄汰換裡。
KNOWN_SHADOWED_QUERY_PARAMS = {
    ("/admin/customers", "range"),
}


# 排序的斷言刻意不放這裡。
#
# 這份檔案是對原始碼做字串比對，而排序是 SQL 的語意——2026-09-01 已經連續踩了兩次：
#   第一次：獨立審查把 ORDER BY 改寫成等價字串但相反語意，這裡 11 passed，沒抓到。
#   第二次：我修好 SQL 之後在註解裡寫了「曾經寫成 h.resolved_at NULLS FIRST」，
#           `assertIn("h.resolved_at NULLS FIRST")` 就靠那句註解通過了——測到的是註解，
#           不是行為。
# 字串比對測得到「有沒有這行」，測不到「這行是什麼意思」。
# 排序改由 tests/test_workbench_ordering_db.py 負責：它把這段 ORDER BY 抽出來，
# 套在刻意打散的已知資料上，讓 PostgreSQL 真的排一次。


class ColumnWidthTests(unittest.TestCase):
    def test_the_ticket_list_gets_the_wide_column(self):
        """實測前：清單 411px、固定說明 781px。做事的東西要拿寬的那一欄。"""
        rule = re.search(r"\.support-grid\{[^}]*\}", ADMIN)
        self.assertIsNotNone(rule, "找不到 .support-grid 樣式")
        columns = re.search(r"grid-template-columns:([^;}]+)", rule.group(0)).group(1)
        first, second = [part.strip() for part in columns.split(" ", 1)]
        self.assertEqual(first, "1fr", "第一欄是工單清單，應該吃掉剩餘寬度")
        self.assertIn("minmax", second)
        self.assertNotIn("34%", columns, "34% 是配反的那個舊值")


class TabletBandTests(unittest.TestCase):
    """1101–1400px 這一帶要有自己的欄寬，不能沿用桌機的側欄上限。

    2026-09-03 在 1110×900 實測：workbench-hero 算出 435px／380px——
    說明性的側欄比做事的主欄還寬。這一帶側欄上限收到 300px（support-grid
    收到 260px），主欄實測拿回 547px。1100 以下照舊堆疊成一欄。
    """

    def test_the_band_has_its_own_media_query(self):
        m = re.search(r"@media\(max-width:1400px\)\{(.*?)\n\}", ADMIN, re.S)
        self.assertIsNotNone(m, "找不到 1400px 帶的 media query")
        band = m.group(1)
        self.assertIn(".workbench-hero{grid-template-columns:minmax(0,1fr) minmax(260px,300px)}", band)
        self.assertIn(".support-grid{grid-template-columns:1fr minmax(220px,260px)}", band)

    def test_the_stacking_breakpoint_is_untouched(self):
        # 帶內縮欄是補充，不是取代：1100 以下仍然要收成一欄。
        # 2026-09-03 總覽的 overview-grid 加入同一條堆疊規則——盯的是
        # 「兩個工作台格線仍在 1100 收欄」，不是選擇器一字不變。
        m = re.search(r"@media\(max-width:1100px\)\{\s*([^{]+)\{grid-template-columns:1fr\}", ADMIN)
        self.assertIsNotNone(m, "1100 斷點的堆疊規則不見了")
        selectors = m.group(1)
        self.assertIn(".support-grid", selectors)
        self.assertIn(".workbench-hero", selectors)


class DensityTests(unittest.TestCase):
    """畫面不要留一大片死白（團隊 2026-09-04 看截圖指出）。

    1320 視窗實算：側欄 232＋main 左右內距 32＝內容 1056；support-grid
    固定給右欄 300px，工單欄只剩 740px；而右欄內容只有兩三百像素高，
    工單清單有好幾千——捲第二屏開始右側就是死白。
    """

    def test_the_side_column_follows_the_scroll(self):
        rule = re.search(r"\.support-grid>aside,\.workbench-hero>aside\{[^}]*\}", ADMIN)
        self.assertIsNotNone(rule, "側欄沒有 sticky，長清單旁邊會留死白")
        self.assertIn("position:sticky", rule.group(0))
        self.assertIn("top:", rule.group(0))
        self.assertIn("overflow:auto", rule.group(0), "內容過長時側欄要自己捲，不能撐破畫面")

    def test_stacked_layout_unsticks_the_side_column(self):
        # 收成一欄時 sticky 會把側欄釘在畫面中間擋住工單。
        block = ADMIN[ADMIN.index("@media(max-width:1100px)"):]
        block = block[:block.index("@media", 10)]
        self.assertIn(".support-grid>aside,.workbench-hero>aside{position:static", block)

    def test_wide_screens_are_not_capped_at_1240(self):
        rule = re.search(r"^main\{[^}]*\}", ADMIN, re.M).group(0)
        width = int(re.search(r"max-width:(\d+)px", rule).group(1))
        self.assertGreaterEqual(width, 1600, "2K 螢幕左右各留 340px 是空白的來源")

    def test_main_fills_its_column_instead_of_shrinking_to_content(self):
        """`.shell-main` 是 column flex 容器，main 的左右 auto margin 會蓋掉 stretch。

        沒有 width 的話 main 縮成內容寬再置中：實測 /admin/customers 在 1320 視窗下
        main 只有 493px，可用寬 1073 裡兩側各被 auto margin 吃掉 290px。內容越少白得越兇，
        而「內容少的頁面」正是最不該看起來空的那些。
        """
        rule = re.search(r"^main\{[^}]*\}", ADMIN, re.M).group(0)
        self.assertIn("width:100%", rule,
                      "main 沒給寬度，flex 的 auto margin 會讓它縮成內容寬再置中")
        self.assertLess(rule.index("width:100%"), rule.index("max-width:"),
                        "max-width 要在 width 之後收口，順序反了讀起來像互相打架")

    def test_cards_and_rows_are_not_airy(self):
        card = re.search(r"^\.card\{[^}]*\}", ADMIN, re.M).group(0)
        self.assertIn("padding:var(--s4)", card, "卡片內距 24px 太鬆")
        self.assertIn("margin-bottom:var(--s4)", card)
        row = re.search(r"^th,td\{[^}]*\}", ADMIN, re.M).group(0)
        self.assertIn("padding:var(--s2) var(--s3)", row, "表格列上下 12px 太鬆")
        ticket = re.search(r"^\.ticket\{[^}]*\}", ADMIN, re.M).group(0)
        self.assertIn("padding:var(--s3) var(--s4)", ticket)


class ListLengthTests(unittest.TestCase):
    """2026-09-02 改寫：從「假分頁」換成真分頁。

    舊版是 SQL `LIMIT 100`、Python 再切 20 張，另外給一個 `?all=1` 看那 100 張。
    第 101 張以後沒有任何路徑到得了，畫面只誠實地說「還有更多沒有取出來」。
    這三項因此改成釘住新的行為；真正的迴歸保護在 test_workbench_behaviour.py，
    那裡會把每一頁都翻過去、要求聯集等於全部。
    """

    def test_the_workbench_asks_the_database_for_one_page(self):
        """一次倒 60 張＝14 個螢幕；工單是由上往下做的，看不到的現在也用不到。"""
        self.assertIn("PAGE_SIZE = 20", ADMIN)
        # 2026-09-09：原本比對字面的 `LIMIT $2 OFFSET $3`。加了搜尋參數之後
        # 佔位符編號會隨條件浮動（有關鍵字時就變成 $3/$4），字面比對必紅——
        # **而它紅的原因跟「有沒有真的分頁」無關**。改成問行為：
        # 資料庫收到的最後兩個參數，就是每頁幾張與跳過幾張。
        from test_workbench_behaviour import FakeConn, _render_with_conn, make_row
        conn = FakeConn([make_row(i, hours_ago=100 - i) for i in range(60)])
        _render_with_conn(conn, page="3")
        # 第 3 頁＝每頁 20 張、跳過 40 張。刻意用第 3 頁而不是第 2 頁：
        # 第 2 頁的 LIMIT 與 OFFSET 剛好都是 20，兩者對調也會通過。
        self.assertEqual((20, 40), conn.fetch_args[0][-2:],
                         "第 3 頁應該是 LIMIT 20 OFFSET 40")

    def test_every_page_has_a_url_you_can_paste_to_a_colleague(self):
        """設上限但不能讓人找不到剩下的——那是把問題藏起來，不是解決。"""
        self.assertIn("/admin/handoffs?page=", ADMIN)
        self.assertIn("class='pager'", ADMIN)

    def test_the_query_param_does_not_shadow_a_builtin(self):
        """問**函式本人**要它的查詢參數，不要問原始碼長什麼樣。

        原本這裡是 `assertIn('page: str = Query("1", alias="page")', ADMIN)`
        加 `assertNotIn('alias="all"', ADMIN)`。兩條都踩在同一顆地雷上：
        這個參數上面就有一行註解在解釋「前身叫 all／show_all，因為 all 會
        遮蔽內建的 all()」——今天只差沒把 `alias="all"` 這幾個字寫進去。
        哪天有人把註解寫得更完整（那是好事），這條測試就永遠紅；
        反過來，有人真的改回 `alias='all'` 但把宣告換行寫，
        `assertIn` 那條也會紅得莫名其妙。測到的是排版，不是行為。

        改成問 FastAPI 已經建好的路由：`route.dependant.query_params` 就是
        這個網址真正吃哪些參數的權威答案，`Query(alias=...)` 是物件屬性。
        註解與換行對它沒有任何影響。

        順手把檢查範圍從「這一支」放大到整個 admin router：遮蔽內建函式
        不是 handoffs 專屬的風險，而下一個寫 `?list=` `?id=` 的人不會
        回頭看這條測試。型別仍然刻意是 str——宣告成 int 時 `?page=abc`
        會回一頁 422 JSON 錯誤，而不是把頁碼夾回第 1 頁。
        """
        params = _admin_query_params()
        handoffs = {url_name: kind for path, url_name, _py, kind in params
                    if path == "/admin/handoffs"}
        # 2026-09-09：搜尋與狀態快篩從「工單查詢」搬進工作台（q／status）。
        # 2026-10-06：再加 channel（來源計數籤的 ?channel= 伺服器端切換），所以現在是四個。
        # 名字刻意跟工單查詢一模一樣（q／status），兩頁的連結才能互相貼。
        self.assertEqual(sorted(handoffs), ["channel", "page", "q", "status"],
                         f"工單頁的查詢參數與預期不符，實際是 {sorted(handoffs)}")
        for name in ("q", "status", "channel"):
            self.assertIs(handoffs[name], str, f"{name} 收 str，亂填的值要被當成沒填")
        self.assertIs(handoffs["page"], str,
                      "頁碼收 str，才能把亂填的值夾回第 1 頁而不是回一頁 422 JSON")

        shadowed = sorted({
            f"{path}?{url_name}=（函式裡叫 {py_name}）"
            for path, url_name, py_name, _ in params
            for name in {url_name, py_name}
            if hasattr(builtins, name)
            and (path, name) not in KNOWN_SHADOWED_QUERY_PARAMS
        })
        self.assertEqual(shadowed, [], (
            f"這些查詢參數的名字會遮蔽同名的 Python 內建函式：{shadowed}。"
            "參數在函式裡就是一個區域變數，`all` 這種名字一旦進來，"
            "同一支函式從此呼叫不到 all()——而爆炸點會在幾十行以外，"
            "看起來完全不像是網址上的參數名造成的。"))


class TranscriptCollapseTests(unittest.TestCase):
    def test_the_transcript_is_collapsed_by_default(self):
        """用原生 <details>：不需要 JavaScript，鍵盤與螢幕閱讀器都能操作。"""
        self.assertIn("<details class='ticket-log'", ADMIN)
        # 2026-09-22 起摘要文案改為「完整對話紀錄」（顯示完整逐字稿，不再截斷）。
        self.assertIn("<summary>完整對話紀錄", ADMIN)

    def test_the_first_few_waiting_customers_stay_open(self):
        """全部收合就變成每張都要點一次——最急的那幾張要直接看得到內容。

        2026-09-02 加上 `current_page == 1`：分頁之後，第 2 頁的前三張不是
        「最該立刻處理的三位」，只是排在第 21 名的那幾位。
        """
        self.assertIn('open_attr = " open" if current_page == 1 and index < 3 '
                      'and r["resolved_at"] is None', ADMIN)

    def test_the_collapsed_summary_looks_clickable(self):
        """原生 summary 長得像純文字，實測時很容易被當標題而沒人去點。"""
        self.assertIn(".ticket-log>summary{cursor:pointer", ADMIN)
        self.assertIn(".ticket-log>summary:focus-visible", ADMIN)


class MobileOrderTests(unittest.TestCase):
    """手機上要先看到今天要做的事，不是先讀四個數字和兩段說明。

    2026-09-02 375×812 瀏覽器實測（拋棄式令牌的預覽站 127.0.0.1:8101）：

        第一張顧客卡片   1,286px    要捲一個半螢幕才看得到
        頁首             203px
        KPI 四張卡       197px（2×2）
        提示區塊         204px
        服務姿態說明卡   約 285px

    桌機同一天量到的是 666px，早就修好了；手機沒有。
    這裡不比字串長相，而是把 CSS 裡的 order 數字讀出來、比大小——
    有人把某一塊搬回工單前面，這裡就會紅。
    """

    def _mobile_block(self) -> str:
        # 手機寬度會同時套用 1100px 與 720px 兩個區塊，所以「手機上長什麼樣」
        # 要兩段一起看。2026-09-02 堆疊規則搬到 1100px 之後，只讀 720px
        # 就會找不到 order，這三條測試當場全紅——那不是壞掉，是範圍寫窄了。
        start = ADMIN.index("@media(max-width:1100px)")
        end = ADMIN.index("@media(prefers-reduced-motion:reduce)")
        return ADMIN[start:end]

    def _order_of(self, selector: str) -> int:
        block = self._mobile_block()
        rule = re.search(re.escape(selector) + r"\{[^}]*order:(\d+)", block)
        self.assertIsNotNone(rule, f"手機版沒有替 {selector} 指定 order")
        return int(rule.group(1))

    def test_the_customer_cards_come_before_the_numbers_and_the_guides(self):
        listing = self._order_of(".wb-list")
        for later in (".wb-kpi", ".wb-setup", ".wb-posture", ".wb-guide"):
            self.assertGreater(self._order_of(later), listing,
                               f"{later} 排在工單前面，顧客卡片又會被推下去")

    def test_what_changes_your_next_action_stays_above_the_list(self):
        # 「現在有幾件」與「要先切成在線才能接手」看完會改變下一個動作，
        # 排在清單後面就等於按了接手才發現按不動。
        listing = self._order_of(".wb-list")
        self.assertLess(self._order_of(".wb-title"), listing)
        self.assertLess(self._order_of(".wb-signal"), listing)

    def test_the_containers_dissolve_so_the_pieces_can_be_reordered(self):
        """order 只在同一個 flex 容器裡有效。

        KPI 在說明卡裡、工單在另一個網格裡，隔著三層容器；
        不把中間那幾層拆掉（display:contents），跨容器就排不了序。
        """
        block = self._mobile_block()
        self.assertIn(".workbench{display:flex", block)
        self.assertIn(".workbench-hero,.support-grid,.wb-brief{display:contents}", block)


class NoticeVisibilityTests(unittest.TestCase):
    def test_a_hidden_notice_is_actually_hidden(self):
        """`.notice{display:block}` 的權重跟瀏覽器預設的 `[hidden]{display:none}` 一樣。

        作者樣式永遠贏過瀏覽器樣式，所以 JS 那行 `hint.hidden = ready` 從來沒有
        生效過——兩塊「設定沒做好」的提示是每次開頁都在的，即使設定早就做好。
        2026-09-02 手機實測：這兩塊佔 204px，是把工單推下去的第二大原因。
        規則的位置也要釘住：寫在 `.notice{` 前面就會被後面的蓋掉，等於沒寫。
        """
        self.assertIn(".notice[hidden]{display:none}", ADMIN)
        self.assertLess(ADMIN.index(".notice{display:block"),
                        ADMIN.index(".notice[hidden]{display:none}"),
                        "這條要放在 .notice{ 之後，否則會被蓋掉")

    def test_the_hint_toggles_still_use_the_hidden_property(self):
        # 若哪天改成加 class 控制顯示，上面那條 CSS 就白寫了。
        self.assertIn("hint.hidden = ready", ADMIN)
        self.assertIn("hint.hidden = on", ADMIN)


class NoticeDensityTests(unittest.TestCase):
    def test_the_setup_notices_use_a_one_line_hint(self):
        """兩塊提示各 88px、四五行說明，把第一張顧客卡片推到 740px（視窗才 900px）。"""
        self.assertIn(".notice-hint{", ADMIN)
        self.assertEqual(ADMIN.count('class="notice-hint"'), 2)

    def test_the_headlines_that_tell_people_what_is_wrong_survive(self):
        # 壓縮說明可以，但「哪裡不對」這句不能連帶被砍掉。
        self.assertIn("要先切成「在線」才能接手顧客", ADMIN)
        self.assertIn("目前聽不到提醒音", ADMIN)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()


def _media_blocks():
    """把 admin.py 的 CSS 依 @media 條件切開，回傳 {最大寬度: 這個區塊裡的選擇器集合}。

    刻意不用 assertIn 去搜字串：那樣「規則在不在」跟「規則住在哪個斷點」分不開，
    而這裡要釘的正是後者——把堆疊規則搬回 720px，字串一個字都沒變，
    但 721–1100px 就會退回工單欄 173px 的災難。
    """
    blocks = {}
    for match in re.finditer(r"@media\(max-width:(\d+)px\)\{", ADMIN):
        width = int(match.group(1))
        depth, i = 1, match.end()
        while depth and i < len(ADMIN):
            if ADMIN[i] == "{":
                depth += 1
            elif ADMIN[i] == "}":
                depth -= 1
            i += 1
        body = re.sub(r"/\*.*?\*/", "", ADMIN[match.end():i - 1], flags=re.S)
        selectors = set()
        for rule in re.finditer(r"([^{}]+)\{[^{}]*\}", body):
            for sel in rule.group(1).split(","):
                selectors.add(sel.strip())
        blocks[width] = selectors
    return blocks


class StackingBreakpointTests(unittest.TestCase):
    """兩欄什麼時候收成一欄，跟導覽什麼時候收起來，是兩件不同的事。

    2026-09-02 實測（60 張工單、真瀏覽器、量 .wb-list 的寬度與距頁首距離）：

        寬度    改前            改後
        768     173px / 3,121px  489px /  330px
        1024    429px / 1,026px  650px /  309px
        1101    506px /   776px  506px /  776px   ← 斷點以上，刻意不動
        1440    744px /   687px  744px /  687px   ← 桌機，刻意不動

    768px 那一欄是重點：工單欄只剩 173px，比 375px 手機還窄，
    因為手機至少已經收成一欄了，而直立平板卡在兩欄硬擠。
    """

    def setUp(self):
        self.blocks = _media_blocks()

    def test_there_is_a_stacking_breakpoint_above_the_phone_one(self):
        self.assertIn(1100, self.blocks, "堆疊斷點不見了，721–1100px 會退回兩欄硬擠")

    def test_stacking_lives_at_1100_not_720(self):
        for selector in (".workbench", ".wb-list", ".support-grid", ".workbench-hero"):
            self.assertIn(selector, self.blocks[1100],
                          f"{selector} 不在 1100px 區塊，平板寬度不會收成一欄")
            self.assertNotIn(selector, self.blocks[720],
                             f"{selector} 又被搬回 720px 了")

    def test_the_navigation_stays_at_the_phone_breakpoint(self):
        """導覽收合跟著堆疊一起提到 1100px 的話，平板會平白少掉整條側邊欄。"""
        for selector in (".nav-toggle", ".shell", ".sidebar"):
            self.assertIn(selector, self.blocks[720],
                          f"{selector} 應該留在 720px")
            self.assertNotIn(selector, self.blocks[1100],
                             f"{selector} 跑到 1100px 了，平板會失去側邊欄")
