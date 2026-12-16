"""工作台的行為測試：真的把頁面渲染出來，數 HTML 裡有什麼。

為什麼要有這一份：`tests/test_workbench_layout.py` 全部是對 `app/admin.py` 做字串比對。
2026-09-01 獨立審查提出「那些斷言是假綠」，我照它給的變異自己重跑，證實了：

    MUT1  shown = rows if show_all else rows[:PAGE_SIZE]  →  shown = rows
          （分頁完全失效，60 張又全倒出來）             測試 11 passed，沒抓到
    MUT2  ORDER BY 主鍵換回 h.created_at DESC，
          把新加的 CASE 降成永遠不生效的平手鍵
          （等最久的顧客又沉回最後）                   測試 11 passed，沒抓到
    MUT3  index < 3 → index < 999（全部展開）           抓到了

也就是說 `f2034ef` 最有價值的兩項改動，當時沒有任何迴歸保護。
字串比對擋得住「有人刪掉這行」，擋不住「有人改寫成別的寫法」。
這份改成呼叫 handler、數渲染結果，MUT1 與 MUT3 都會被殺掉；
排序（MUT2）是 SQL 的事，在 test_workbench_ordering_db.py 用真的資料庫驗。

2026-09-02 改寫：工作台從「SQL 撈 100 張、Python 再切 20 張」改成真的分頁
（LIMIT/OFFSET）。舊的假分頁有一個沒有任何路徑到得了的區域——第 101 張以後
沒有網址、沒有按鈕、沒有捲軸能到達，畫面只誠實地說「還有更多沒有取出來」。
所以這裡的 FakeConn 也跟著改：它現在**真的照 LIMIT/OFFSET 切**。
如果照舊回傳整份 rows，那 offset 算錯、頁碼夾錯、第 101 張到不了這幾種錯
就永遠測不出來——測到的只會是「handler 有沒有把 conn 給的東西印出來」。
"""
from __future__ import annotations

import asyncio
import pathlib
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import admin  # noqa: E402

NOW = datetime.now(timezone.utc)


class FakeConn:
    def __init__(self, rows):
        self.rows = rows
        self.queries = []
        self.fetch_args = []

    async def fetch(self, sql, *args):
        """工單清單。照 LIMIT/OFFSET 真的切一次。

        參數順序跟 handler 一致：$1 品牌、（有搜尋條件時中間插關鍵字）、
        最後兩個永遠是 LIMIT 與 OFFSET。

        這個假物件**不做篩選**——它照樣把整批切給你。篩選是資料庫的事，
        要驗篩選有沒有真的下推到 SQL，看的是送出去的 SQL 與參數
        （tests/test_workbench_search.py），不是這裡回傳幾列。
        """
        self.queries.append(sql)
        self.fetch_args.append(args)
        limit, offset = args[-2], args[-1]
        return self.rows[offset:offset + limit]

    async def fetchrow(self, sql, *args):
        """統計總數的查詢。

        真實環境裡這支不受 LIMIT 影響，所以這裡照著整份 rows 算——
        重點是「數字來自獨立查詢」而不是「從被截斷的清單數出來」。
        """
        self.queries.append(sql)
        # 2026-09-09 起，有搜尋條件時後面會多帶關鍵字參數；這個假物件不做篩選，
        # 所以只取前兩個。**篩選行為由 test_workbench_search.py 用真的條件去驗**，
        # 不在這裡假裝有實作。
        _allowed_ids, session = args[0], args[1]
        return {
            "open_total": sum(1 for r in self.rows if r["resolved_at"] is None),
            "done_total": sum(1 for r in self.rows if r["resolved_at"] is not None),
            "waiting_total": sum(1 for r in self.rows
                                 if r["resolved_at"] is None
                                 and r["assigned_session_id"] is None),
            "mine_total": sum(1 for r in self.rows
                              if r["resolved_at"] is None
                              and session is not None
                              and r["assigned_session_id"] == session),
            "all_total": len(self.rows),
            # 篩選之後還剩幾張——分頁看的是這個。沒有條件時它等於 all_total。
            "filtered_total": len(self.rows),
        }

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return self._conn


def make_row(index: int, *, hours_ago: int, resolved: bool = False,
             member_id: int | None = None,
             member_name: str | None = None,
             member_picture: str | None = None,
             media_ids: list[int] | None = None):
    return {
        "id": 1000 + index,
        "conversation_id": 500 + index,
        "slug": "uttec",
        "channel": "line",
        "reason": "user_request",
        "transcript": f"顧客：第 {index} 位顧客的問題\n客服機器人：我幫您轉給真人。\n",
        "lang": "zh-TW",
        "created_at": NOW - timedelta(hours=hours_ago),
        "resolved_at": NOW if resolved else None,
        "assigned_session_id": None,
        "assigned_agent_name": None,
        "escalation_count": 1,   # 刀 A（2026-09-03）：查詢多帶的催促計數
        "last_escalated_at": None,
        "tenant_id": 1,          # 刀 C：轉派下拉要知道這張單的品牌
        "summary": None,         # 刀 E：千問摘要（無摘要不顯示）
        "summary_at": None,
        "resolution_status": None,   # 結案結果（已結案的卡改印結果，不再重複「已處理」）
        # 會員檔案的連結。LEFT JOIN 的結果，022 遷移之前的舊對話對不到人，
        # 所以預設是 None——那才是這個欄位大部分時候的樣子。
        "member_id": member_id,
        # 2026-09-09：查詢多帶的三欄。預設全是 None／空——那才是這些欄位
        # 大部分時候的樣子（LINE 會員只有 14 位、web 顧客沒有頭像、
        # 絕大多數對話沒有圖片）。要驗有值的情況就在測試裡明講。
        "member_name": member_name,
        "member_picture": member_picture,
        "media_ids": media_ids,
    }


def _render_with_conn(conn, *, page: str = "1", q: str = "", status: str = "",
                      events: dict | None = None) -> str:
    async def _events(ids):
        return events or {}

    async def _nobody_online(tenant_ids):
        return []

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(
            pool=FakePool(conn),
            store=SimpleNamespace(handoff_events=_events,         # 刀 B：事件流
                                  online_agents=_nobody_online),  # 刀 C：在線清單
            tenants=SimpleNamespace(all=lambda: [SimpleNamespace(id=1)]))),
        cookies={},
    )
    with patch.object(admin, "_authed", return_value=True), \
         patch.object(admin, "actor_from_token",
                      return_value=SimpleNamespace(role="admin", tenant_ids={1})), \
         patch.object(admin, "_allowed", return_value=True):
        response = asyncio.run(admin.handoffs(request, csbot_admin="x", page=page,
                                              q=q, status=status))
    return response.body.decode("utf-8")


def render(rows, *, page: str = "1") -> str:
    return _render_with_conn(FakeConn(rows), page=page)


def count_tickets(html: str) -> int:
    return len(re.findall(r"<article class='ticket", html))


def ticket_ids(html: str) -> list[str]:
    return re.findall(r"id='handoff-(\d+)'", html)


def ticket_cards(html: str) -> list[str]:
    """只取工單卡本身，不要整頁。

    2026-09-05：`test_a_ticket_without_a_member_shows_no_link` 原本對整頁斷言
    「不含 /admin/members/」，側欄補了一個「標籤管理」入口之後就無辜轉紅——
    工單卡明明是對的。要證明「這張卡沒有連結」，就只能看這張卡；
    拿整頁去證明，等於讓頁面上任何一個不相干的導覽連結都能推翻它。
    """
    return re.findall(r"<article class='ticket.*?</article>", html, re.S)


class PaginationTests(unittest.TestCase):
    """殺掉 MUT1：把每頁的切法改掉、或把 OFFSET 拿掉，這裡必須紅。"""

    def test_only_twenty_tickets_render_by_default(self):
        html = render([make_row(i, hours_ago=100 - i) for i in range(60)])
        self.assertEqual(count_tickets(html), 20)

    def test_the_pager_says_where_you_are_and_how_many_there_are(self):
        html = render([make_row(i, hours_ago=100 - i) for i in range(60)])
        self.assertIn("第 1 / 3 頁", html)
        self.assertIn("共 60 張", html)
        self.assertIn("/admin/handoffs?page=2", html)

    def test_every_ticket_is_reachable_by_paging(self):
        """這一項就是這次要修的洞：不能有任何一張工單到不了。

        舊版是 SQL `LIMIT 100` 之後在 Python 裡切 20 張，`?all=1` 最多也只
        看得到那 100 張。工單第 101 張以後沒有網址、沒有按鈕、沒有捲軸能到達，
        畫面上唯一的線索是一句「還有更多沒有取出來」。
        這裡把每一頁都翻過去，要求聯集等於全部——而且不重不漏。
        """
        rows = [make_row(i, hours_ago=500 - i) for i in range(150)]
        seen: list[str] = []
        for page in range(1, 9):  # 150 張 / 每頁 20 張 = 8 頁
            seen.extend(ticket_ids(render(rows, page=str(page))))
        self.assertEqual(len(seen), 150, "翻完所有頁面應該剛好看到每一張一次")
        self.assertEqual(sorted(seen), sorted(str(r["id"]) for r in rows))

    def test_the_hundred_and_first_ticket_has_its_own_url(self):
        """第 101 張在舊版是黑洞。它現在在第 6 頁，而且那頁貼給同事就會打開同一批。"""
        rows = [make_row(i, hours_ago=500 - i) for i in range(150)]
        html = render(rows, page="6")
        self.assertIn(f"id='handoff-{rows[100]['id']}'", html)
        self.assertIn("第 6 / 8 頁", html)
        self.assertIn("第 101–120 張", html)

    def test_a_short_queue_shows_no_pager_at_all(self):
        # 只有 5 張還畫一條「第 1 / 1 頁」會讓人以為後面藏了東西。
        html = render([make_row(i, hours_ago=10) for i in range(5)])
        self.assertEqual(count_tickets(html), 5)
        self.assertNotIn("class='pager'", html)


class PageNumberParsingTests(unittest.TestCase):
    """網址上的頁碼是使用者可以亂打的，任何值都不該吐錯誤頁。

    型別刻意是 str：宣告成 int 時 `?page=abc` 會讓 FastAPI 直接回一頁 422
    JSON 驗證錯誤，客服看到的不是工作台而是一段英文。
    """

    def setUp(self):
        self.rows = [make_row(i, hours_ago=100 - i) for i in range(60)]

    def test_a_page_beyond_the_end_lands_on_the_last_page(self):
        html = render(self.rows, page="99")
        self.assertIn("第 3 / 3 頁", html)
        self.assertEqual(count_tickets(html), 20)

    def test_nonsense_and_zero_fall_back_to_the_first_page(self):
        for raw in ("abc", "", "0", "-4", "  "):
            with self.subTest(page=raw):
                html = render(self.rows, page=raw)
                self.assertIn("第 1 / 3 頁", html)

    def test_the_query_asks_the_database_for_only_one_page(self):
        """OFFSET 要真的算出來，不能整批撈回來再由 Python 切。"""
        conn = FakeConn([make_row(i, hours_ago=100 - i) for i in range(60)])
        _render_with_conn(conn, page="3")
        self.assertTrue(any("LIMIT $2 OFFSET $3" in q for q in conn.queries))
        self.assertEqual(conn.fetch_args[0][1:], (admin.PAGE_SIZE, 40))


class StatsComeFromTheDatabaseTests(unittest.TestCase):
    """統計數字要問資料庫，不能從被 LIMIT 截斷的清單數出來。

    2026-09-01 審查：未結案超過 100 張時，「尚未結案」最多顯示 100，
    而「最近已完成」會變成 0（100 個名額全被未結案佔滿），
    同時導覽列徽章走的是沒有 LIMIT 的 API——同一個畫面上兩個數字打架。

    這裡刻意讓 fetchrow 回傳跟 rows 完全不同的數字：
    如果實作改回去數 rows，渲染出來就會是 rows 的數量，測試就紅。
    """

    def _render_with_totals(self, rows, totals, *, page: str = "1"):
        conn = FakeConn(rows)

        async def fake_fetchrow(sql, *args):
            conn.queries.append(sql)
            return totals

        conn.fetchrow = fake_fetchrow
        return _render_with_conn(conn, page=page)

    def test_the_counts_ignore_the_truncated_page(self):
        rows = [make_row(i, hours_ago=200 - i) for i in range(100)]
        html = self._render_with_totals(
            rows, {"open_total": 150, "done_total": 37, "waiting_total": 148,
                   "mine_total": 2, "all_total": 187, "filtered_total": 187})
        self.assertIn("<b>150</b><span>尚未結案</span>", html)
        self.assertIn("<b>37</b><span>最近已完成</span>", html)
        self.assertIn("<b>148</b><span>等待接手</span>", html)
        self.assertNotIn("<b>100</b><span>尚未結案</span>",
                         html, "這是從被截斷的清單數出來的數字")

    def test_the_count_of_my_own_tickets_also_comes_from_the_database(self):
        """分頁之後這個數字更不能從 rows 數。

        我接手的工單都排在最前面，所以翻到第 2 頁時 rows 裡一張都沒有——
        若照舊從 rows 數，畫面會說「我正在處理 0」，但我手上其實有 2 張。
        """
        rows = [make_row(i, hours_ago=200 - i) for i in range(100)]
        html = self._render_with_totals(
            rows, {"open_total": 150, "done_total": 37, "waiting_total": 148,
                   "mine_total": 2, "all_total": 187, "filtered_total": 187}, page="2")
        self.assertIn("<b>2</b><span>我正在處理</span>", html)
        self.assertNotIn("<b>0</b><span>我正在處理</span>", html)

    def test_the_page_count_comes_from_the_database_total(self):
        # 187 張 / 每頁 20 張 = 10 頁。若頁數改用「這一頁拿到幾張」去算就會錯。
        rows = [make_row(i, hours_ago=200 - i) for i in range(100)]
        html = self._render_with_totals(
            rows, {"open_total": 150, "done_total": 37, "waiting_total": 148,
                   "mine_total": 0, "all_total": 187, "filtered_total": 187})
        self.assertIn("第 1 / 10 頁", html)
        self.assertIn("共 187 張", html)

    def test_the_spoken_alert_uses_the_true_count(self):
        # 這個數字會寫進 aria-live 唸給人聽，更不能是截斷過的。
        rows = [make_row(i, hours_ago=200 - i) for i in range(100)]
        html = self._render_with_totals(
            rows, {"open_total": 150, "done_total": 0, "waiting_total": 150,
                   "mine_total": 0, "all_total": 150, "filtered_total": 150})
        self.assertIn("目前有 150 件尚未結案", html)


class TranscriptCollapseTests(unittest.TestCase):
    """殺掉 MUT3：index < 3 改成別的數字，這裡必須紅。"""

    def test_only_the_first_three_waiting_tickets_start_open(self):
        html = render([make_row(i, hours_ago=100 - i) for i in range(10)])
        self.assertEqual(len(re.findall(r"<details class='ticket-log' open>", html)), 3)

    def test_every_ticket_has_a_collapsible_log(self):
        html = render([make_row(i, hours_ago=100 - i) for i in range(10)])
        self.assertEqual(len(re.findall(r"<details class='ticket-log'", html)), 10)

    def test_resolved_tickets_never_start_open(self):
        # 已結案的是歷史紀錄，不該佔掉一進頁面就要看的位置。
        rows = [make_row(i, hours_ago=100 - i, resolved=True) for i in range(5)]
        html = render(rows)
        self.assertNotIn("<details class='ticket-log' open>", html)

    def test_later_pages_do_not_expand_anything(self):
        """第 2 頁的前三張不是「最該立刻處理的三位」，只是排在第 21 名的那幾位。

        照樣展開等於每翻一頁就被迫多讀三段對話。
        """
        rows = [make_row(i, hours_ago=100 - i) for i in range(60)]
        html = render(rows, page="2")
        self.assertNotIn("<details class='ticket-log' open>", html)


class WaitLabelTests(unittest.TestCase):
    """已結案工單的等待時間要停在結案那一刻。

    原本一律算到現在，所以一張早就處理完的單子過一個月再看會寫「等待 672 小時」。
    2026-09-01 我自己就被這個數字騙過，以為有顧客等了 28 天沒人理。
    """

    def test_a_resolved_ticket_stops_counting(self):
        row = make_row(0, hours_ago=600, resolved=True)
        row["resolved_at"] = row["created_at"] + timedelta(hours=2)
        html = render([row])
        self.assertIn("等待 2 小時 0 分", html)
        self.assertNotIn("等待 600 小時", html)

    def test_a_waiting_ticket_still_counts_up(self):
        html = render([make_row(0, hours_ago=5)])
        self.assertIn("等待 5 小時", html)


class RenderOrderTests(unittest.TestCase):
    """handler 不可以自己重排——順序由 SQL 決定，這裡確認它照單全收。"""

    def test_the_first_article_is_the_first_row_from_the_query(self):
        rows = [make_row(i, hours_ago=100 - i) for i in range(5)]
        html = render(rows)
        self.assertEqual(ticket_ids(html)[0], str(rows[0]["id"]))

    def test_the_query_asks_the_database_for_the_order(self):
        conn = FakeConn([make_row(0, hours_ago=1)])
        _render_with_conn(conn)
        self.assertTrue(any("ORDER BY" in q for q in conn.queries))

    def test_the_order_has_a_tiebreaker_so_pages_do_not_shuffle(self):
        """平手時資料庫不保證每次同樣的順序，分頁就會漏人或重複。

        前三個排序鍵可能同時平手（同一秒進來的兩張未結案工單）。
        沒有最後這道 h.id，同一張工單可能在第 1 頁和第 2 頁各出現一次、
        也可能兩頁都沒有——「有一位顧客在翻頁時消失了」最典型的成因。
        """
        conn = FakeConn([make_row(0, hours_ago=1)])
        _render_with_conn(conn)
        list_sql = next(q for q in conn.queries if "ORDER BY" in q)
        order_clause = list_sql.split("ORDER BY", 1)[1]
        self.assertIn("h.id ASC", order_clause)


class MemberProfileLinkTests(unittest.TestCase):
    """客服要看得到顧客是誰（2026-09-04 巡查：工單卡上一個入口都沒有）。

    會員 360 檔案早就寫好了，但只有「會員名單」連得過去。客服接手一張工單時，
    想知道這位留過什麼電話、貼了哪些標籤、上次什麼時候來，只能自己切頁再搜一次。
    """

    def test_a_ticket_links_to_the_member_profile(self):
        card, = ticket_cards(render([make_row(0, hours_ago=1, member_id=77)]))
        self.assertIn("/admin/members/77", card)

    def test_a_ticket_without_a_member_shows_no_link(self):
        """022 遷移之前的舊對話對不到人。給一個會 403 的按鈕比不給更糟——
        客服會以為是自己權限不足，而不是這筆資料本來就沒有。

        斷言只看這張卡。整頁還有側欄，而側欄本來就有通往會員區的連結。
        """
        card, = ticket_cards(render([make_row(0, hours_ago=1, member_id=None)]))
        self.assertNotIn("/admin/members/", card)

    def test_the_join_keeps_tickets_that_have_no_member(self):
        """LEFT JOIN 不是可有可無的細節。

        寫成 INNER JOIN 的話，對不到會員的舊工單會整張從工作台消失——
        畫面不會報錯，只是有人永遠等不到客服。
        """
        conn = FakeConn([make_row(0, hours_ago=1)])
        _render_with_conn(conn)
        list_sql = next(q for q in conn.queries if "ORDER BY" in q)
        # 會員可能是直接 JOIN members，也可能是 JOIN LATERAL (SELECT … FROM members …)：
        # 兩種寫法都要找到「members 前面最近的那個 JOIN」，而且它必須是 LEFT。
        lines = list_sql.splitlines()
        members_at = next(i for i, ln in enumerate(lines) if "JOIN members" in ln or "FROM members" in ln)
        join_line = next(lines[i] for i in range(members_at, -1, -1) if "JOIN" in lines[i])
        self.assertIn("LEFT JOIN", join_line, join_line)
        self.assertNotIn("INNER", join_line)


class ReplySendStatusTests(unittest.TestCase):
    """W1-3（2026-09-29）：工作台要看得出回覆的送出狀態。

    LINE push 2xx 只代表「平台已接受」，不是已讀／已送達——所以標「已送出」不標「已送達」。
    reply 事件只在 push 平台已接受時才由 reply_handoff 記下（fail-closed），
    所以它等於「已送出」；送失敗記成 reply_failed，客服重整後仍看得到、可自行重送。

    突變防線：把 event_rows 的 `（已送出）` 標記拿掉、或把 reply_failed 標籤改掉，這裡要紅。
    """

    def _render_events(self, evs):
        row = make_row(0, hours_ago=1)          # id=1000
        return _render_with_conn(FakeConn([row]), events={1000: evs})

    def test_delivered_reply_is_marked_sent(self):
        html = self._render_events([
            {"at": NOW, "actor": "小美", "kind": "reply", "detail": "您好，已為您安排"}])
        self.assertIn("回覆", html)
        self.assertIn("（已送出）", html)          # 送出狀態可見
        self.assertNotIn("已送達", html)           # 不得宣稱已讀／已送達（Codex）

    def test_failed_reply_is_marked_and_never_looks_sent(self):
        html = self._render_events([
            {"at": NOW, "actor": "小美", "kind": "reply_failed", "detail": "您好"}])
        self.assertIn("回覆送出失敗・請重試", html)
        # 失敗的那筆絕不能被誤標成已送出：這是「假送達」的反向護欄。
        self.assertNotIn("回覆（已送出）", html)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
