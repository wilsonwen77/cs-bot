"""顧客工作表的搜尋與狀態快篩。

2026-09-02 查證：全站 27 個頁面，`type="search"` 出現 **0 次**。
顧客一多就只能用瀏覽器的 Ctrl+F 在「這一頁已經載到的那批」裡找，
找不到的人會以為那位顧客不存在。團隊 的長青業務系統在客戶頁有搜尋框、
區域快篩、等級快篩和排序，這是兩邊最大的功能落差。

這裡釘住兩件容易被做錯的事：

1. **搜尋要下推到 SQL。** 這支查詢有 LIMIT 500；在 Python 裡對已取回的清單過濾，
   找的只會是「最近 500 筆裡符合的」，而使用者以為找的是整個時間範圍。
   工作台的統計數字 2026-09-01 就是這樣說了謊。
2. **關鍵字必須走參數化。** 直接串進 SQL 就是注入。
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import admin  # noqa: E402

ADMIN_SOURCE = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")


class RecordingConn:
    def __init__(self):
        self.sql = None
        self.params = None

    async def fetch(self, sql, *params):
        self.sql = sql
        self.params = params
        return []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class RecordingPool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return self._conn


def run_query(**kwargs):
    conn = RecordingConn()
    request = SimpleNamespace(app=SimpleNamespace(
        state=SimpleNamespace(pool=RecordingPool(conn))))
    asyncio.run(admin._customer_summary_rows(request, [1, 2], **kwargs))
    return conn


class SearchIsPushedToTheDatabaseTests(unittest.TestCase):
    def test_a_keyword_becomes_a_sql_condition(self):
        conn = run_query(query="定位鞋墊")
        self.assertIn("ILIKE", conn.sql)
        self.assertIn("h.transcript ILIKE", conn.sql)

    def test_the_keyword_is_a_bound_parameter_not_string_interpolation(self):
        """串進 SQL 就是注入。這裡確認關鍵字是以參數傳進去的。"""
        conn = run_query(query="'; DROP TABLE handoffs; --")
        self.assertNotIn("DROP TABLE", conn.sql)
        self.assertIn("%'; DROP TABLE handoffs; --%", conn.params)

    def test_the_brand_is_searchable_too(self):
        # 多品牌的人常常先想到品牌再找人。
        conn = run_query(query="uttec")
        self.assertIn("t.slug ILIKE", conn.sql)

    def test_no_keyword_means_no_extra_condition(self):
        conn = run_query()
        self.assertNotIn("ILIKE", conn.sql)
        self.assertEqual(len(conn.params), 1, "只該有 allowed_ids 一個參數")

    def test_whitespace_only_is_treated_as_no_keyword(self):
        conn = run_query(query="   ")
        self.assertNotIn("ILIKE", conn.sql)


class StatusFilterTests(unittest.TestCase):
    def test_each_status_maps_to_a_real_condition(self):
        for key in ("waiting", "active", "done"):
            with self.subTest(status=key):
                conn = run_query(status=key)
                _label, condition = admin._CUSTOMER_STATUS[key]
                self.assertIn(condition, conn.sql)

    def test_an_unknown_status_is_ignored_rather_than_erroring(self):
        """網址是人會亂改的地方。看不懂的值當作沒篩，不要吐 500。"""
        conn = run_query(status="banana")
        for _label, condition in admin._CUSTOMER_STATUS.values():
            self.assertNotIn(condition, conn.sql)

    def test_keyword_and_status_combine(self):
        conn = run_query(query="鞋墊", status="waiting")
        self.assertIn("ILIKE", conn.sql)
        self.assertIn(admin._CUSTOMER_STATUS["waiting"][1], conn.sql)


class TenantScopeSurvivesFilteringTests(unittest.TestCase):
    def test_the_tenant_filter_is_always_present(self):
        """加了篩選條件不能把權限過濾擠掉——那會變成越權查詢。"""
        for kwargs in ({}, {"query": "x"}, {"status": "done"},
                       {"query": "x", "status": "done"}):
            with self.subTest(**kwargs):
                conn = run_query(**kwargs)
                self.assertIn("t.id = ANY($1::int[])", conn.sql)
                self.assertEqual(conn.params[0], [1, 2])


class HonestResultCountTests(unittest.TestCase):
    def test_the_page_says_when_the_list_is_capped(self):
        self.assertIn("CUSTOMER_ROW_LIMIT", ADMIN_SOURCE)
        self.assertIn("已經列滿", ADMIN_SOURCE)

    def test_the_empty_state_distinguishes_filtered_from_genuinely_empty(self):
        """「沒資料」跟「篩到沒東西」要給不同的下一步。

        2026-09-09：原本比對三句固定文字，其中兩句被改掉了——**而且是刻意改的**。
        這一頁查的是 `handoffs`（工單），舊文案卻說「顧客留言／沒有顧客」，
        團隊 兩次問「為何沒資料」都是被那句話誤導。頁名同日改成「工單查詢」。

        所以這一條改成守**兩種空狀態有沒有分開、各自有沒有出路**，
        不再釘措辭——措辭還會再改，這個區別不會。
        """
        self.assertIn("這些條件下沒有工單", ADMIN_SOURCE, "篩到沒東西的空狀態不見了")
        self.assertIn("清除篩選條件", ADMIN_SOURCE, "篩空了卻沒給「看全部」的出路")
        self.assertIn("這段期間沒有轉真人工單", ADMIN_SOURCE, "真的沒資料的空狀態不見了")
        self.assertNotIn("這段期間沒有顧客留言", ADMIN_SOURCE,
                         "又把「沒工單」說成「沒顧客」了——那正是誤導 團隊 兩次的那句話")

    def test_the_filters_survive_in_the_links(self):
        """換時間範圍不該把剛打的關鍵字弄丟，而且網址要能貼給同事。"""
        self.assertIn("def _link(**over)", ADMIN_SOURCE)
        self.assertIn('parts = {"range": range_key, "q": keyword, "status": status_key}',
                      ADMIN_SOURCE)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
