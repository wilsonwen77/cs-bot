"""M4 日／週／月報表：零 schema 的客服 KPI 頁。

重點不是「頁面畫得出來」，而是三件容易出事的事：
period 不可字串拼接進 SQL、沒有樣本時不可用 0 混充、RBAC 要沿用 actor.tenant_ids。

2026-09-06 補上 W5 缺的四樣（CSV 匯出、慢回覆、轉人工轉換率、熱門問題排行）之後，
這一頁一次要撈四份資料。原本的假連線不論收到哪句 SQL 都回同一批列，那在只有一句
查詢時無害，多一句就變成「假的在說謊」——渲染器會拿到欄位對不上的列。
所以假連線改成照 SQL 分派：假替身要模擬的是真實行為，不是讓測試好過。

真的送 HTTP 請求、真的接資料庫、以及品牌牆 deny 面的證明在
tests/test_admin_reports_live.py；這一檔只管純函式層面的判斷。
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import admin
from app.observability import (HANDOFF_CONVERSION_SQL, REPORTS_SQL,
                               SLOW_REPLIES_SQL, TOP_QUESTIONS_SQL)

TAIPEI = timezone(timedelta(hours=8))


class FakeConn:
    """照 SQL 分派的假連線。收到沒教過的 SQL 就直接炸，不要安靜地回空陣列——
    安靜回空會讓「查詢改名了」跟「這段期間沒資料」在測試裡長得一模一樣。"""

    def __init__(self, tables: dict):
        self.tables = tables
        self.calls = []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        for key, rows in self.tables.items():
            if sql is key:
                return rows
        raise AssertionError(f"假連線不認得這句 SQL：{sql[:80]!r}")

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
        "period": date(2026, 9, 1), "slug": "uttec", "name": "尋易",
        "conversations": 10, "customer_messages": 40, "handoffs": 4,
        "resolved": 3, "backlog": 1,
        "first_response_median_sec": 95, "handle_avg_sec": 3720,
    }
    base.update(overrides)
    return base


def _conversion_row(**overrides):
    base = {"slug": "uttec", "name": "尋易", "conversations": 40,
            "handed_off": 10, "resolved": 6}
    base.update(overrides)
    return base


def _slow_row(**overrides):
    base = {"slug": "uttec", "name": "尋易", "conversation_id": 88, "channel": "line",
            "slow_turns": 3, "worst_latency_ms": 14200, "avg_latency_ms": 9600,
            "last_at": datetime(2026, 9, 5, 3, 20, tzinfo=timezone.utc)}
    base.update(overrides)
    return base


def _question_row(**overrides):
    base = {"slug": "uttec", "name": "尋易", "question": "有沒有定位鞋墊",
            "times": 12, "askers": 7,
            "last_at": datetime(2026, 9, 5, 3, 20, tzinfo=timezone.utc)}
    base.update(overrides)
    return base


def _conn(kpi=None, conversion=None, slow=None, questions=None):
    return FakeConn({
        REPORTS_SQL: [_row()] if kpi is None else kpi,
        HANDOFF_CONVERSION_SQL: [_conversion_row()] if conversion is None else conversion,
        SLOW_REPLIES_SQL: [_slow_row()] if slow is None else slow,
        TOP_QUESTIONS_SQL: [_question_row()] if questions is None else questions,
    })


def _request(conn):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(pool=FakePool(conn))))


def _render(rows, actor, period="day", **datasets):
    conn = _conn(kpi=rows, **datasets)
    with patch.object(admin, "_authed", return_value=True), \
         patch.object(admin, "actor_from_token", return_value=actor):
        response = asyncio.run(admin.reports_page(_request(conn), period=period, csbot_admin="x"))
    return response, conn


def _export(actor, dataset="kpi", period="day", **datasets):
    conn = _conn(**datasets)
    with patch.object(admin, "_authed", return_value=True), \
         patch.object(admin, "actor_from_token", return_value=actor):
        response = asyncio.run(admin.reports_csv(
            _request(conn), dataset=dataset, period=period, csbot_admin="x"))
    return response, conn


class AdminReportsTests(unittest.TestCase):
    def test_period_is_whitelisted_not_string_interpolated(self):
        # date_trunc 的單位是使用者可控輸入，只能走參數與白名單。
        self.assertIn("date_trunc($2", REPORTS_SQL)
        self.assertNotIn("date_trunc('", REPORTS_SQL)
        _, conn = _render([_row()], SimpleNamespace(role="admin", tenant_ids=set()),
                          period="'; DROP TABLE handoffs; --")
        self.assertEqual(conn.calls[0][1][1], "day", "非法 period 必須回退成 day")

    def test_reports_render_key_metrics(self):
        response, _ = _render([_row()], SimpleNamespace(role="admin", tenant_ids=set()))
        body = response.body.decode("utf-8")
        self.assertEqual(response.status_code, 200)
        self.assertIn("首次回應", body)
        self.assertIn("結案率", body)
        self.assertIn("1 分 35 秒", body)   # 95 秒
        self.assertIn("1 小時 2 分", body)  # 3720 秒
        self.assertIn("75%", body)          # 3/4 結案

    def test_empty_dataset_shows_dashes_instead_of_crashing_or_faking_zero(self):
        response, _ = _render(
            [_row(conversations=0, customer_messages=0, handoffs=0, resolved=0,
                  backlog=0, first_response_median_sec=None, handle_avg_sec=None)],
            SimpleNamespace(role="admin", tenant_ids=set()),
        )
        body = response.body.decode("utf-8")
        self.assertEqual(response.status_code, 200)
        # 只看資料列：整份 HTML 含 CSS 的 width:100%，用全文比對會誤判。
        row_html = body[body.index("<tr><td>2026-09-01"):body.index("</table>")]
        self.assertIn("—", row_html)
        self.assertNotIn("%", row_html, "沒有工單時不可用百分比混充，應顯示破折號")

    def test_non_admin_is_scoped_to_its_own_tenants(self):
        _, conn = _render([_row()], SimpleNamespace(role="agent", tenant_ids={21, 7}))
        self.assertEqual(conn.calls[0][1][0], [7, 21])

    def test_admin_sees_every_tenant(self):
        _, conn = _render([_row()], SimpleNamespace(role="admin", tenant_ids={21}))
        self.assertIsNone(conn.calls[0][1][0])

    def test_reports_are_reachable_from_the_nav(self):
        # 2026-09-08：側欄改由 `_nav_html()` 從資料結構產生，連結不再是
        # admin.py 裡的字面字串。這條問的是「報表在後台找不找得到」，
        # 那要看渲染結果——讀原始碼會把它變成「側欄要用哪種寫法」的鎖。
        from sidebar_render import sidebar_html
        self.assertIn('href="/admin/reports"', sidebar_html())

    def test_taipei_timezone_is_applied_before_bucketing(self):
        # 不轉台北就 date_trunc，跨日數字會跟顧客摘要頁對不上。
        self.assertIn("AT TIME ZONE 'Asia/Taipei'", REPORTS_SQL)


class EveryReportCarriesTheBrandWallTests(unittest.TestCase):
    """四份報表的每一句 SQL 都要自己帶 tenant 條件，而且四句都要收到同一份允許清單。

    只驗第一句是不夠的：新加的三張表如果漏掉條件，頁面第一張表看起來完全正常，
    下面三張卻在漏隔壁品牌的數字。
    """

    def test_all_four_queries_filter_on_tenant_id(self):
        for name, sql in (("REPORTS_SQL", REPORTS_SQL),
                          ("HANDOFF_CONVERSION_SQL", HANDOFF_CONVERSION_SQL),
                          ("SLOW_REPLIES_SQL", SLOW_REPLIES_SQL),
                          ("TOP_QUESTIONS_SQL", TOP_QUESTIONS_SQL)):
            with self.subTest(sql=name):
                self.assertIn("tenant_id = ANY($1::int[])", sql)

    def test_all_four_queries_receive_the_same_allow_list(self):
        _, conn = _render([_row()], SimpleNamespace(role="agent", tenant_ids={21, 7}))
        self.assertEqual(len(conn.calls), 4, "報表頁應該撈四份資料")
        for sql, args in conn.calls:
            with self.subTest(sql=sql[:40]):
                self.assertEqual(args[0], [7, 21])


class NewReportSectionsTests(unittest.TestCase):
    def test_the_three_new_sections_render_their_numbers(self):
        response, _ = _render([_row()], SimpleNamespace(role="admin", tenant_ids=set()))
        body = response.body.decode("utf-8")
        self.assertIn("轉人工轉換率", body)
        self.assertIn("25%", body)              # 10/40 轉真人
        self.assertIn("慢回覆", body)
        self.assertIn("14.2 秒", body)          # 最慢 14200ms
        self.assertIn("熱門問題排行", body)
        self.assertIn("有沒有定位鞋墊", body)
        self.assertIn("/admin/conversations/88", body, "慢回覆要點得進那一通對話")

    def test_slow_reply_threshold_matches_self_learning(self):
        """兩個畫面各訂各的門檻，客服會看到兩組互相矛盾的「慢」。"""
        import inspect

        from app import self_learning

        default = inspect.signature(self_learning.analyze_turn).parameters["slow_threshold_ms"].default
        self.assertEqual(admin.SLOW_REPLY_MS, default)

    def test_each_section_has_an_empty_state_that_points_somewhere(self):
        response, _ = _render([], SimpleNamespace(role="admin", tenant_ids=set()),
                              conversion=[], slow=[], questions=[])
        body = response.body.decode("utf-8")
        self.assertEqual(response.status_code, 200)
        self.assertIn("近 30 日沒有對話可以算轉換率", body)
        self.assertIn("沒有超過 8 秒的回覆", body)
        self.assertIn("還沒有問句達到上榜門檻", body)


class ReportCsvExportTests(unittest.TestCase):
    def _text(self, response) -> str:
        return response.body.decode("utf-8").lstrip("﻿")

    def test_every_dataset_exports_a_downloadable_csv(self):
        for dataset, first_column in (("kpi", "期間"), ("conversion", "品牌代碼"),
                                      ("slow", "品牌代碼"), ("questions", "品牌代碼")):
            with self.subTest(dataset=dataset):
                response, _ = _export(SimpleNamespace(role="admin", tenant_ids=set()),
                                      dataset=dataset)
                self.assertEqual(response.status_code, 200)
                self.assertIn("text/csv", response.headers["content-type"])
                self.assertIn("attachment;", response.headers["content-disposition"])
                self.assertTrue(self._text(response).startswith(first_column))

    def test_csv_starts_with_a_bom_so_excel_reads_chinese(self):
        response, _ = _export(SimpleNamespace(role="admin", tenant_ids=set()))
        self.assertTrue(response.body.decode("utf-8").startswith("﻿"))

    def test_unknown_dataset_falls_back_instead_of_erroring(self):
        # 網址被手改或連結過期時，給的是預設報表而不是一頁 500。
        response, conn = _export(SimpleNamespace(role="admin", tenant_ids=set()),
                                 dataset="../../etc/passwd")
        self.assertEqual(response.status_code, 200)
        self.assertIs(conn.calls[0][0], REPORTS_SQL)
        self.assertNotIn("passwd", response.headers["content-disposition"])

    def test_csv_is_scoped_to_the_actors_tenants(self):
        _, conn = _export(SimpleNamespace(role="agent", tenant_ids={21, 7}),
                          dataset="questions")
        self.assertIs(conn.calls[0][0], TOP_QUESTIONS_SQL)
        self.assertEqual(conn.calls[0][1][0], [7, 21])

    def test_csv_requires_a_login(self):
        with patch.object(admin, "_authed", return_value=False):
            response = asyncio.run(admin.reports_csv(_request(_conn()), csbot_admin=None))
        self.assertEqual(response.status_code, 401)

    def test_top_question_csv_columns_leave_no_room_for_a_transcript(self):
        """欄位是逐欄指名的，而且問句本身有「兩位不同顧客 + 60 字」的門檻。

        真的產一份 CSV、拿哨兵去找的行為測試在 tests/test_admin_reports_live.py；
        這裡只釘住「欄位表沒有偷偷長出第七欄」。
        """
        _, header, _row_builder = admin._CSV_EXPORTS["questions"]
        self.assertEqual(header, ["品牌代碼", "品牌", "問句", "被問次數", "問過的顧客數", "最近一次"])
        self.assertIn("count(DISTINCT c.external_user_id) >= 2", TOP_QUESTIONS_SQL)


class LongTablesFoldTests(unittest.TestCase):
    """長表只攤開前幾列，其餘收進 <details>，而且收起來的那張表頭要跟攤開的一模一樣（2026-09-07）。

    1320×760 實測：慢回覆與熱門問題各列滿五十列，兩張卡各 3100px、整頁 7708px。
    折起來之後 3128px。守兩件事：
      1. 列真的被折了（不是全部攤開、也不是全部藏掉）。
      2. 折起來那張表帶同一個表頭——表頭寫兩次遲早一邊多一欄，所以程式用常數，
         這裡驗渲染結果裡兩次出現的是同一串。
    """

    def test_a_long_slow_table_keeps_the_first_rows_and_folds_the_rest(self):
        """⚠️ 突變要打的那條：_fold_rows 改成全部攤開（回傳 "".join(rows), ""），這裡必須紅。"""
        slow = [_slow_row(conversation_id=100 + i) for i in range(30)]
        response, _ = _render([_row()], SimpleNamespace(role="admin", tenant_ids=set()), slow=slow)
        text = response.body.decode("utf-8")
        self.assertIn("還有 20 列——展開看全部", text)
        # 前 10 列攤開、後 20 列在 details 裡：兩邊加起來還是 30 個對話連結，一個都沒丟。
        self.assertEqual(text.count("/admin/conversations/1"), 30)
        head_pos = text.index(admin._SLOW_HEAD)
        fold_pos = text.index("還有 20 列")
        self.assertLess(head_pos, fold_pos, "攤開的那張表要在折疊區前面")
        self.assertEqual(text.count(admin._SLOW_HEAD), 2, "折起來的那張表要帶同一個表頭")

    def test_a_short_table_is_not_folded_at_all(self):
        # 十列以內不該出現折疊區——多一個「還有 0 列」會讓人以為有東西沒看到。
        response, _ = _render([_row()], SimpleNamespace(role="admin", tenant_ids=set()),
                              slow=[_slow_row(conversation_id=100 + i) for i in range(5)])
        text = response.body.decode("utf-8")
        self.assertNotIn("展開看全部", text)
        self.assertEqual(text.count(admin._SLOW_HEAD), 1)

    def test_questions_and_kpi_fold_the_same_way(self):
        questions = [_question_row(question=f"問題 {i}") for i in range(25)]
        kpi = [_row(period=date(2026, 8, 1 + (i % 28)), slug=f"b{i}") for i in range(40)]
        response, _ = _render(kpi, SimpleNamespace(role="admin", tenant_ids=set()), questions=questions)
        text = response.body.decode("utf-8")
        self.assertIn("還有 15 列", text, "熱門問題 25 列，前 10 列攤開、15 列折起")
        self.assertIn("還有 25 列", text, "指標 40 列，前 15 列攤開、25 列折起")
        self.assertEqual(text.count(admin._QUESTION_HEAD), 2)
        self.assertEqual(text.count(admin._KPI_HEAD), 2)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
