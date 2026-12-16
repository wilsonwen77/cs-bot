"""M3 顧客工作表：一頁看完顧客，並就地接手與回覆。

回歸面只有一個——`_customer_summary_rows()` 被 CSV 端點共用。
所以這裡除了驗新頁，也釘住「舊摘要頁與 CSV 的行為沒被動到」。
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import admin

ADMIN_SOURCE = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")

TRANSCRIPT = "姓名：林小姐\n聯絡方式：09xx-xxx-xxx\n問題類型：日照導入\n問題：想了解外出安全方案\n"


class FakeConn:
    def __init__(self, rows):
        self.rows = rows
        self.queries = []

    async def fetch(self, sql, *args):
        self.queries.append((sql, args))
        return self.rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return self._conn


def _row(**overrides):
    base = {
        "id": 5, "slug": "uttec", "transcript": TRANSCRIPT,
        "local_created_at": datetime(2026, 9, 1, 14, 30),
        "created_at": datetime(2026, 9, 1, 6, 30),
        "resolved_at": None, "assigned_session_id": None, "assigned_agent_name": None,
        # 會員檔案連結。查詢是 LEFT JOIN，對不到人是常態，所以預設 None。
        "member_id": None,
    }
    base.update(overrides)
    return base


def _render(rows, actor, range_value="today", cookies=None):
    conn = FakeConn(rows)
    tenants = SimpleNamespace(all=lambda: [SimpleNamespace(id=21), SimpleNamespace(id=99)])
    request = SimpleNamespace(
        cookies=cookies or {},
        app=SimpleNamespace(state=SimpleNamespace(pool=FakePool(conn), tenants=tenants)),
    )
    with patch.object(admin, "_authed", return_value=True), \
         patch.object(admin, "actor_from_token", return_value=actor):
        response = asyncio.run(admin.customer_worksheet(request, range=range_value, csbot_admin="x"))
    return response, conn


ADMIN_ACTOR = SimpleNamespace(role="admin", tenant_ids=set())


class CustomerWorksheetTests(unittest.TestCase):
    def test_each_row_can_be_claimed_without_leaving_the_page(self):
        response, _ = _render([_row()], ADMIN_ACTOR)
        body = response.body.decode("utf-8")
        self.assertEqual(response.status_code, 200)
        self.assertIn("/admin/handoffs/5/claim", body)
        self.assertIn("接手這位顧客", body)

    def test_the_agent_holding_a_ticket_can_reply_inline(self):
        session = "11111111-1111-1111-1111-111111111111"
        response, _ = _render(
            [_row(assigned_session_id=admin.UUID(session), assigned_agent_name="小美")],
            ADMIN_ACTOR, cookies={admin.AGENT_COOKIE: session},
        )
        body = response.body.decode("utf-8")
        self.assertIn("/admin/handoffs/5/reply", body)
        self.assertIn("我正在服務", body)

    def test_range_is_whitelisted_not_interpolated(self):
        # range 會決定 SQL 的時間窗；外部字串絕不能拼進查詢。
        response, conn = _render([_row()], ADMIN_ACTOR, range_value="99y'; DROP TABLE handoffs; --")
        self.assertEqual(response.status_code, 200)
        sql = conn.queries[0][0]
        self.assertNotIn("DROP TABLE", sql)
        self.assertIn("date_trunc('day'", sql, "非法值必須回退成 today")

    def test_supported_ranges_change_the_time_window(self):
        _, week = _render([_row()], ADMIN_ACTOR, range_value="7d")
        _, month = _render([_row()], ADMIN_ACTOR, range_value="30d")
        self.assertIn("INTERVAL '7 days'", week.queries[0][0])
        self.assertIn("INTERVAL '30 days'", month.queries[0][0])

    def test_non_admin_only_sees_its_own_brands(self):
        agent = SimpleNamespace(role="agent", tenant_ids={21})
        _, conn = _render([_row()], agent)
        self.assertEqual(conn.queries[0][1][0], [21], "不得把未授權品牌的 id 送進查詢")

    def test_empty_state_tells_the_reader_what_it_means(self):
        """空狀態要回答三件事：它算什麼、為什麼可能是空的、去哪裡看真的有的東西。

        2026-09-09 改：原本斷言的是「這段期間沒有顧客留言」。**那句話是錯的**——
        這一頁查的是 `handoffs`（工單），而庫裡有 3600 筆以上對話。
        團隊 兩次問「為何沒資料」都是被這句話誤導。
        頁名當天已改成「工單查詢」，**空狀態卻漏改**（唯讀分析代理掃出來的）。

        所以這條從「比對一句固定文字」改成「檢查三個要素都在」——
        文案還會再改，但這三件事不能少。
        """
        body = _render([], ADMIN_ACTOR)[0].body.decode("utf-8")
        self.assertIn("沒有轉真人工單", body, "沒說清楚這一頁算的是工單")
        self.assertNotIn("沒有顧客留言", body, "又把「沒工單」說成「沒顧客」了")
        self.assertIn("不代表沒有顧客來", body, "沒有排除「系統壞了／沒人來過」的誤解")
        self.assertIn("/admin/conversations", body, "沒有指向真的看得到顧客的地方")

    def test_worksheet_is_reachable_from_the_nav(self):
        # 2026-09-08：側欄改由 `_nav_html()` 產生，連結不再是 admin.py 的字面字串。
        from sidebar_render import sidebar_html
        self.assertIn('href="/admin/customers"', sidebar_html())


class CustomerSummaryRegressionTests(unittest.TestCase):
    """舊摘要頁與 CSV 共用同一個查詢函式，不能被這次改動波及。"""

    def test_shared_query_defaults_to_today_for_existing_callers(self):
        # 兩個既有呼叫點都不帶 range 參數，必須維持「今天」。
        self.assertIn("range_key: str = \"today\"", ADMIN_SOURCE)
        for caller in ("async def customer_summary(", "async def customer_summary_csv("):
            start = ADMIN_SOURCE.index(caller)
            block = ADMIN_SOURCE[start:start + 900]
            self.assertIn("_customer_summary_rows(request, allowed_ids)", block,
                          f"{caller} 不應被改成帶 range 參數")

    def test_csv_endpoint_and_summary_page_still_exist(self):
        self.assertIn('@router.get("/customer-summary", response_class=HTMLResponse)', ADMIN_SOURCE)
        self.assertIn('@router.get("/customer-summary.csv")', ADMIN_SOURCE)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
