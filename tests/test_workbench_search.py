# -*- coding: utf-8 -*-
"""工作台的搜尋與狀態快篩（2026-09-09 從「工單查詢」搬過來）。

搬的理由：全站只有「工單查詢」有搜尋與狀態篩選，而客服每天開的是工作台。
要找某一位顧客就得換一頁重來，所以「工單查詢」拿不掉——它撐著的其實只有
這兩個功能。搬過來之後兩頁的網址參數同名同義（q／status），連結可以互相貼。

這一份守的是**篩選有沒有真的下推到 SQL**。
在 Python 裡對「已經取回的那 20 筆」過濾會長得一模一樣地綠：
搜第 1 頁搜得到、第 2 頁的人卻永遠找不到——而使用者以為自己搜了全部。
所以這裡數的是「送進資料庫的 SQL 與參數」，不是畫面上剩幾列。
"""
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from app import admin  # noqa: E402
from test_workbench_behaviour import FakeConn, _render_with_conn, make_row  # noqa: E402


def _render(rows, **kw):
    conn = FakeConn(rows)
    return _render_with_conn(conn, **kw), conn


def _rows_sql(conn):
    """兩支查詢裡真正撈清單的那一支。"""
    return next(sql for sql in conn.queries if "ORDER BY" in sql)


class FilterGoesToTheDatabaseTests(unittest.TestCase):
    def test_a_keyword_becomes_a_bound_parameter_not_string_interpolation(self):
        """關鍵字來自網址。拼進 SQL 就是注入，一定要走參數。"""
        _, conn = _render([make_row(0, hours_ago=1)], q="定位鞋墊")
        sql = _rows_sql(conn)
        self.assertNotIn("定位鞋墊", sql, "關鍵字被拼進 SQL 了")
        self.assertIn("ILIKE", sql)
        self.assertIn("%定位鞋墊%", conn.fetch_args[0], "關鍵字沒有當成參數送出去")

    def test_a_hostile_keyword_cannot_close_the_statement(self):
        nasty = "'; DROP TABLE handoffs; --"
        _, conn = _render([make_row(0, hours_ago=1)], q=nasty)
        self.assertNotIn("DROP TABLE", _rows_sql(conn))
        self.assertIn(f"%{nasty}%", conn.fetch_args[0])

    def test_the_status_filter_becomes_a_real_sql_condition(self):
        for key, (_label, condition) in admin._CUSTOMER_STATUS.items():
            with self.subTest(status=key):
                _, conn = _render([make_row(0, hours_ago=1)], status=key)
                self.assertIn(condition, _rows_sql(conn))

    def test_an_unknown_status_is_ignored_not_injected(self):
        """網址被亂改時當成沒篩，而不是回一頁錯誤、也不是把字串丟進 SQL。"""
        _, conn = _render([make_row(0, hours_ago=1)], status="';DROP--")
        sql = _rows_sql(conn)
        self.assertNotIn("DROP", sql)
        self.assertEqual(3, len(conn.fetch_args[0]), "不該多送參數：品牌、LIMIT、OFFSET")

    def test_no_filter_sends_no_extra_parameters(self):
        """反面：沒有條件時 SQL 與參數要跟以前一模一樣。"""
        _, conn = _render([make_row(0, hours_ago=1)])
        self.assertEqual(3, len(conn.fetch_args[0]))
        self.assertNotIn("ILIKE", _rows_sql(conn))

    def test_keyword_and_status_stack(self):
        _, conn = _render([make_row(0, hours_ago=1)], q="林", status="waiting")
        sql = _rows_sql(conn)
        self.assertIn("ILIKE", sql)
        self.assertIn(admin._CUSTOMER_STATUS["waiting"][1], sql)

    def test_an_over_long_keyword_is_trimmed(self):
        _, conn = _render([make_row(0, hours_ago=1)], q="ab" * 200)
        self.assertIn("%" + "ab" * 40 + "%", conn.fetch_args[0])


class WhatTheReaderSeesTests(unittest.TestCase):
    def test_the_search_box_is_on_the_page(self):
        html, _ = _render([make_row(0, hours_ago=1)])
        self.assertIn("name='q'", html)
        self.assertIn("type='search'", html)
        for _key, (label, _cond) in admin._CUSTOMER_STATUS.items():
            self.assertIn(label, html, "狀態快篩少了一個選項")

    def test_the_keyword_stays_in_the_box_after_searching(self):
        # 搜完之後框框空掉的話，要改一個字得整句重打。
        html, _ = _render([make_row(0, hours_ago=1)], q="鞋墊")
        self.assertIn("value='鞋墊'", html)

    def test_a_keyword_with_html_in_it_is_escaped(self):
        html, _ = _render([make_row(0, hours_ago=1)], q="<script>alert(1)</script>")
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_paging_keeps_the_filter(self):
        """搜完按「下一頁」不能把條件弄丟——那看起來就像搜尋壞了。"""
        html, _ = _render([make_row(i, hours_ago=100 - i) for i in range(60)], q="顧客")
        self.assertIn("page=2&q=%E9%A1%A7%E5%AE%A2", html)

    def test_an_empty_result_is_not_called_good_news(self):
        """篩掉之後空了，跟「沒有人在等」是兩回事。

        原本只有一種空狀態：「目前沒有顧客在等真人客服／這是好消息」。
        搜不到東西的人會被恭喜一次，然後以為自己要找的人不存在。
        """
        html, _ = _render([], q="找不到的人")
        self.assertIn("這個條件下沒有工單", html)
        self.assertNotIn("這是好消息", html)
        self.assertIn("清除條件看全部", html, "沒有給一條走得出去的路")

    def test_a_genuinely_quiet_workbench_still_says_good_news(self):
        """反面：沒有條件時的空狀態不能被上一條改壞。"""
        html, _ = _render([])
        self.assertIn("這是好消息", html)
        self.assertNotIn("這個條件下沒有工單", html)

    def test_the_headline_counts_ignore_the_filter(self):
        """上面四個數字是全局狀態，不該因為搜一個名字就變成 1。

        「尚未結案 44 件」是這一頁存在的理由；被搜尋條件改掉的話，
        客服會以為工單都處理完了。

        2026-09-09 異質審查抓到這一條原本沒有辨別力：假連線不做篩選，所以
        `filtered_total == all_total`，而 30 列又全是未結案，於是
        `open_total == filtered_total == 30`——**三個數字在這個母體裡永遠相等**，
        把程式改成印 `filtered_total` 也不會紅。母體改成混合狀態＋各數字互異。
        """
        rows = [make_row(i, hours_ago=100 - i) for i in range(30)]
        conn = FakeConn(rows)

        async def totals(sql, *args):
            conn.queries.append(sql)
            # 每一個數字都不一樣，任何一個被印錯都指得出是哪一個。
            return {"open_total": 44, "done_total": 37, "waiting_total": 41,
                    "mine_total": 3, "all_total": 81, "filtered_total": 2}

        conn.fetchrow = totals
        html = _render_with_conn(conn, q="顧客")
        self.assertIn("<b>44</b><span>尚未結案</span>", html)
        self.assertIn("<b>41</b><span>等待接手</span>", html)
        self.assertIn("<b>3</b><span>我正在處理</span>", html)
        self.assertNotIn("<b>2</b><span>尚未結案</span>", html,
                         "統計數字被搜尋條件改掉了")
        self.assertIn("目前有 44 件尚未結案", html, "唸給人聽的那個數字也不能被篩")

    def test_actions_come_back_to_the_filtered_page(self):
        """把 `return_to` 的值真的讀出來比對，不要在整頁裡找關鍵字。

        2026-09-09 異質審查抓到：這一條原本是
            assertIn("name='return_to'")  +  assertIn("q=%E9%9E%8B%E5%A2%8A")
        兩條互不相干的斷言。第二條在**狀態快篩的 chip 連結與分頁連結裡本來就
        會出現**，跟 return_to 一點關係都沒有。審查者把 `back_to` 裡的
        `filter_qs` 整個拿掉，63 條測試全綠——**第 3 項最核心的價值
        「處理完回到剛剛那一頁」當時零保護**。
        """
        html, _ = _render([make_row(0, hours_ago=1)], q="鞋墊", status="waiting")
        values = set(re.findall(r"name='return_to' value='([^']*)'", html))
        self.assertTrue(values, "頁面上找不到 return_to 欄位")
        self.assertEqual({"/admin/handoffs?page=1&amp;q=%E9%9E%8B%E5%A2%8A&amp;status=waiting"},
                         values, "回頁位置沒有帶著現在的搜尋條件")

    def test_the_return_value_is_html_escaped(self):
        """`&` 在屬性裡要是 `&amp;`——這是縱深防禦，審查說它原本沒人守。"""
        html, _ = _render([make_row(0, hours_ago=1)], q="鞋墊", status="waiting")
        self.assertNotIn("value='/admin/handoffs?page=1&q=", html)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
