from pathlib import Path
import unittest

ADMIN = (Path(__file__).parents[1] / "app" / "admin.py").read_text(encoding="utf-8")


class DailyCustomerSummaryTests(unittest.TestCase):
    def test_summary_has_required_fields(self):
        for value in ("今日顧客摘要", "姓名", "聯絡方式", "問題類型", "詳細需求",
                      "方便時間", "待處理", "下載今日 CSV", "前往線上客服工作台",
                      "處理"):
            self.assertIn(value, ADMIN)
        self.assertIn("_summary_field(transcript, '聯絡方式')", ADMIN)
        self.assertIn("href='/admin/handoffs#handoff-", ADMIN)
        self.assertIn("id='handoff-{r['id']}'", ADMIN)

    def test_taipei_day_boundary_is_explicit(self):
        self.assertIn("Asia/Taipei", ADMIN)
        self.assertIn("date_trunc('day'", ADMIN)

    def test_only_completed_form_data_is_summarized(self):
        self.assertIn("只顯示顧客完成同意送出的留言", ADMIN)
        self.assertIn("FROM handoffs h", ADMIN)

    def test_csv_export_is_authenticated_and_field_limited(self):
        self.assertIn('@router.get("/customer-summary.csv")', ADMIN)
        self.assertIn('if not _authed(csbot_admin)', ADMIN)
        self.assertIn('"Content-Disposition"', ADMIN)
        self.assertIn('customer-summary-today.csv', ADMIN)
        self.assertIn('writer.writerow(["時間", "品牌", "姓名", "聯絡方式", "問題類型", "詳細需求", "方便時間", "狀態"])', ADMIN)
        self.assertIn('_customer_summary_rows(request, allowed_ids)', ADMIN)
        # 「逐字稿不進 CSV」原本是一句 assertNotIn('writer.writerow([transcript', ADMIN)。
        # 那句只擋得住一種寫法：把變數改名、多包一層、或加在第九欄，它都看不見。
        # 現在由下面 CsvNeverCarriesTheTranscriptTests 真的產一份 CSV 來驗（2026-09-06，T-4）。


class CsvNeverCarriesTheTranscriptTests(unittest.TestCase):
    """每日 CSV 只准有八個整理過的欄位，顧客的完整對話逐字稿不能整段被寫出去。

    行為測試而不是看原始碼：真的呼叫端點、真的拿到 CSV 文字，然後找一句
    只存在於逐字稿正文、不在任何一個整理欄位裡的哨兵。哨兵出現＝逐字稿外洩，
    不管它是從哪個變數、用哪種寫法流出去的。
    """

    SENTINEL = "這句話只在對話正文裡，不該出現在報表上：我的身分證字號是 A123456789"

    def _csv(self, transcript: str) -> str:
        import asyncio
        from datetime import datetime
        from types import SimpleNamespace
        from unittest.mock import patch
        from app import admin

        class FakeConn:
            async def fetch(self, sql, *args):
                return [{
                    "id": 5, "slug": "uttec", "transcript": transcript,
                    "local_created_at": datetime(2026, 9, 6, 9, 30),
                    "created_at": datetime(2026, 9, 6, 1, 30),
                    "resolved_at": None, "assigned_session_id": None,
                    "assigned_agent_name": None, "member_id": None,
                }]

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

        pool = SimpleNamespace(acquire=lambda: FakeConn())
        tenants = SimpleNamespace(all=lambda: [SimpleNamespace(id=21)])
        request = SimpleNamespace(
            cookies={}, app=SimpleNamespace(state=SimpleNamespace(pool=pool, tenants=tenants)))
        actor = SimpleNamespace(role="admin", tenant_ids=set())
        with patch.object(admin, "_authed", return_value=True), \
             patch.object(admin, "actor_from_token", return_value=actor):
            response = asyncio.run(admin.customer_summary_csv(request, csbot_admin="x"))
        return response.body.decode("utf-8")

    def test_the_structured_fields_come_through(self):
        # 先證明這條路真的走通、真的有資料——否則下面那條「哨兵不在」會被空輸出滿足。
        body = self._csv("姓名：林小姐\n聯絡方式：0912-345-678\n問題類型：日照導入\n"
                         f"問題：想了解外出安全方案\n顧客：{self.SENTINEL}\n")
        self.assertIn("林小姐", body)
        self.assertIn("日照導入", body)
        self.assertIn("想了解外出安全方案", body)
        header = body.lstrip("﻿").splitlines()[0]
        self.assertEqual(header.count(",") + 1, 8, f"欄位數不是 8：{header}")

    def test_the_raw_transcript_never_reaches_the_csv(self):
        """⚠️ 突變要打的那條：在 writerow 多加一欄 transcript，這裡必須紅；
        原本的字串護欄對那個改法完全沒反應。"""
        body = self._csv("姓名：林小姐\n聯絡方式：0912-345-678\n"
                         f"顧客：{self.SENTINEL}\n客服：好的我幫您轉接\n")
        self.assertNotIn(self.SENTINEL, body, "顧客對話正文被整段寫進了每日 CSV")
        self.assertNotIn("A123456789", body)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
