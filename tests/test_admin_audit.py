"""稽核查詢頁。

代理交付個資查閱稽核時標了一個紅字：紀錄留得下來，但查不出來——
唯一看得到的地方是帳號頁上那個 `LIMIT 100` 的清單，沒有搜尋也沒有分頁。
「我們有記」與「我們查得到」在合規上是兩件事，出事時只有後者算數。

這個檔案測的是後者，重點在三個地方：

    真的能回答「誰看過某一位顧客的聯絡方式」——那是這一頁存在的理由。
    只有 admin 進得來——稽核攤開的是「誰在什麼時候看了誰」，本身就敏感。
    搜尋條件是參數化的——這一頁把使用者打的字直接拼進 WHERE，
    拼錯就是一個 SQL injection，而它讀的正好是整個系統最敏感的那張表。
"""
import ast
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import admin_audit  # noqa: E402

SOURCE = (ROOT / "app" / "admin_audit.py").read_text(encoding="utf-8")


class Recorder:
    """記下每一次查詢與它的參數，用來證明「使用者的字沒有被拼進 SQL」。"""

    def __init__(self, rows=None):
        self.rows = rows or []
        self.queries: list[tuple[str, tuple]] = []

    def acquire(self):
        recorder = self

        class Conn:
            async def fetch(self, sql, *params):
                recorder.queries.append((sql, params))
                return recorder.rows

        class Ctx:
            async def __aenter__(self):
                return Conn()

            async def __aexit__(self, *exc):
                return False

        return Ctx()


class SearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_users_words_never_reach_the_sql_string(self):
        """整張表裡最敏感的資料在這裡被讀出來，拼字串就是把它交出去。"""
        pool = Recorder()
        await admin_audit._search(pool, who="'; DROP TABLE admin_audit_logs; --",
                                  what="42", days=30, failures_only=False,
                                  limit=10, offset=0)
        sql, params = pool.queries[0]
        self.assertNotIn("DROP TABLE", sql, "使用者打的字被拼進 SQL 了")
        self.assertIn("'; DROP TABLE admin_audit_logs; --", str(params),
                      "那段字應該以參數的身分傳進去")

    async def test_searching_matches_both_the_action_and_the_path(self):
        """同一個問題可以從動作（VIEW_CONTACT）或路徑（/admin/members/42）問，
        而使用者不會知道自己要搜的是哪一欄。"""
        pool = Recorder()
        await admin_audit._search(pool, who="", what="VIEW_CONTACT", days=30,
                                  failures_only=False, limit=10, offset=0)
        sql, _ = pool.queries[0]
        self.assertIn("action ILIKE", sql)
        self.assertIn("path ILIKE", sql)

    async def test_an_empty_filter_does_not_become_a_condition(self):
        # 空字串若被當成條件，會變成 ILIKE '%%' ——看起來沒事，
        # 但每一次查詢都多掃一次全表，而且沒有人會發現。
        pool = Recorder()
        await admin_audit._search(pool, who="", what="", days=7,
                                  failures_only=False, limit=10, offset=0)
        sql, params = pool.queries[0]
        self.assertNotIn("ILIKE", sql)
        self.assertEqual(len(params), 3, "只該有時間、limit、offset 三個參數")

    async def test_failures_only_narrows_to_refused_requests(self):
        """被擋下來的操作比成功的更值得看：403 連續出現代表有人在試不該碰的東西。"""
        pool = Recorder()
        await admin_audit._search(pool, who="", what="", days=30,
                                  failures_only=True, limit=10, offset=0)
        sql, _ = pool.queries[0]
        self.assertIn("status_code >= 400", sql)

    async def test_the_window_is_a_real_timestamp_not_a_number_in_the_sql(self):
        pool = Recorder()
        await admin_audit._search(pool, who="", what="", days=90,
                                  failures_only=False, limit=10, offset=0)
        _, params = pool.queries[0]
        self.assertTrue(hasattr(params[0], "tzinfo"), "時間窗要帶時區")


class AccessTests(unittest.TestCase):
    def test_only_an_admin_gets_in(self):
        """客服看得到自己的操作沒有意義，看得到別人的則是另一種個資外洩。"""
        index = SOURCE.index("def _guard")
        body = SOURCE[index:index + 700]
        self.assertIn('role != "admin"', body)

    def test_the_page_checks_the_guard_before_touching_the_pool(self):
        index = SOURCE.index("async def audit_search")
        body = SOURCE[index:index + 900]
        guard_at = body.index("_guard(csbot_admin)")
        pool_at = body.index("app.state.pool")
        self.assertLess(guard_at, pool_at, "還沒驗身分就先查了稽核紀錄")


class PagingTests(unittest.TestCase):
    def test_the_page_asks_for_one_extra_row_instead_of_counting(self):
        """使用者要的答案是「還有沒有下一頁」，不是「總共幾筆」——
        多查一列比再下一句 count(*) 便宜。"""
        self.assertIn("limit + 1", SOURCE)

    def test_the_day_window_is_clamped(self):
        # days 是使用者送上來的。負數會讓時間窗跑到未來、查不到任何東西，
        # 而畫面上看起來就像「沒有紀錄」——那是最糟的一種空結果。
        index = SOURCE.index("async def audit_search")
        body = SOURCE[index:index + 900]
        self.assertIn("max(1, min(days", body)


class NotADuplicateTests(unittest.TestCase):
    """舊的「最近 100 筆」清單不該被這一頁取代或改掉。"""

    def test_the_old_list_is_left_alone(self):
        admin_source = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
        self.assertIn("FROM admin_audit_logs ORDER BY created_at DESC LIMIT 100",
                      admin_source,
                      "帳號頁的巡邏清單被動到了——那一份和調查用的這一頁用途不同")

    def test_this_page_does_not_write_anything(self):
        """稽核頁只讀。任何寫入都會讓稽核紀錄本身可被竄改。"""
        for node in ast.walk(ast.parse(SOURCE)):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                upper = node.value.upper()
                for verb in ("INSERT INTO", "UPDATE ", "DELETE FROM", "DROP "):
                    self.assertNotIn(verb, upper,
                                     f"稽核查詢頁出現了寫入語句：{node.value[:60]}")


class SensitiveReadAuditTests(unittest.TestCase):
    """哪些 GET 要留稽核。2026-09-26 補：查看顧客上傳的圖（身分證／醫療照）
    原本不留稽核，「誰看過某顧客的圖」查不到——與工單卡『經稽核』的宣稱矛盾。"""

    def test_viewing_a_customer_image_is_audited(self):
        self.assertTrue(admin_audit.is_sensitive_read("GET", "/admin/media/42/content"),
                        "看顧客上傳的圖沒有留稽核")

    def test_viewing_conversations_is_still_audited(self):
        self.assertTrue(admin_audit.is_sensitive_read("GET", "/admin/conversations"))
        self.assertTrue(admin_audit.is_sensitive_read("GET", "/admin/conversations/7"))

    def test_non_sensitive_get_and_listing_are_not_audited(self):
        # 清單頁本身不吐圖片位元組（逐圖讀取才走 /content），不必逐次稽核。
        self.assertFalse(admin_audit.is_sensitive_read("GET", "/admin/media"))
        self.assertFalse(admin_audit.is_sensitive_read("GET", "/admin/knowledge"))

    def test_a_write_is_handled_by_the_post_branch_not_this_predicate(self):
        self.assertFalse(admin_audit.is_sensitive_read("POST", "/admin/media/42/content"))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
