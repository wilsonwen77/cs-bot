"""服務時段後台頁：班表終於是產品，不是程式碼。

2026-09-02 班表模型就全 JSONB 可設定，但只能改程式或手改資料庫。
2026-09-03 團隊「請繼續施工」授權補上 UI。這裡釘三件事：
表單解析器當場退件不靜默、IDOR 防護比照 tenants/save、導覽有入口。
"""
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.admin import parse_service_hours_form
from app.service_hours import resolve_service_hours

ADMIN_SOURCE = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")


class FormParserTests(unittest.TestCase):
    def test_a_normal_schedule_round_trips_through_the_resolver(self):
        payload = parse_service_hours_form(
            ["1", "2", "3", "4", "5"], "09:00", "18:00", "12:00", "13:00",
            "2026-12-31\n\n2027-01-02", True)
        self.assertEqual(payload["weekdays"], [1, 2, 3, 4, 5])
        self.assertEqual(payload["breaks"], [["12:00", "13:00"]])
        self.assertEqual(payload["closed_dates"], ["2026-12-31", "2027-01-02"])

        class T:
            settings = {"service_hours": payload}
            slug = "t"
        hours = resolve_service_hours(T())
        self.assertEqual(hours.describe(), "週一至週五 09:00–18:00（12:00–13:00 午休）")
        self.assertIn("2026-12-31", hours.closed_dates)

    def test_no_break_means_no_break(self):
        payload = parse_service_hours_form(["6", "7"], "10:00", "16:00", "", "", "", False)
        self.assertEqual(payload["breaks"], [])
        self.assertFalse(payload["respect_public_holidays"])

    def test_bad_input_is_rejected_not_silently_defaulted(self):
        # resolve 的「壞一格退一格」是對舊資料的寬容；新輸入要當場退件，
        # 否則使用者以為存了 25:00，實際跑的是 09:00。
        cases = [
            ([], "09:00", "18:00", "", "", "", True),              # 沒有工作日
            (["1"], "25:00", "18:00", "", "", "", True),           # 上班時間非法
            (["1"], "18:00", "09:00", "", "", "", True),           # 下班早於上班
            (["1"], "09:00", "18:00", "12:00", "", "", True),      # 午休只填一半
            (["1"], "09:00", "18:00", "13:00", "12:00", "", True), # 午休顛倒
            (["1"], "09:00", "18:00", "08:00", "09:30", "", True), # 午休不在班內
            (["1"], "09:00", "18:00", "", "", "十二月底", True),    # 公休日不是日期
        ]
        for case in cases:
            with self.assertRaises(ValueError, msg=repr(case)):
                parse_service_hours_form(*case)

    def test_the_offset_stays_taipei(self):
        # UI 沒開放時區欄位：多品牌都在台灣。開放那天要連同 describe 一起想。
        payload = parse_service_hours_form(["1"], "09:00", "18:00", "", "", "", True)
        self.assertEqual(payload["utc_offset_hours"], 8)


class EndpointGuardTests(unittest.TestCase):
    def test_the_save_endpoint_checks_tenant_ownership(self):
        """IDOR：2026-09-01 稽核在 tenants/save 抓過一次，新端點不准重蹈。"""
        handler = re.search(
            r"async def save_service_hours.*?RedirectResponse\(f\"/admin/service-hours\?notice",
            ADMIN_SOURCE, re.S)
        self.assertIsNotNone(handler, "找不到 save_service_hours")
        self.assertIn("_allowed(actor, tenant_id)", handler.group(0))
        self.assertIn("return _forbidden()", handler.group(0))

    def test_the_emergency_admin_cannot_edit_schedules(self):
        """Codex 補審 Major（2026-09-03）：班表改的是顧客聽到的服務承諾，
        比照 knowledge——緊急權杖（稽核 user_id 為 NULL）不准寫，要具名帳號。
        middleware 擋的是前綴 POST，所以斷言用真實路徑跑 startswith。"""
        from app.admin import EMERGENCY_ADMIN_DENIED
        self.assertTrue("/admin/service-hours/21/save".startswith(EMERGENCY_ADMIN_DENIED))
        # 唯讀頁不在封鎖面：救援時看班表是合法需求。
        self.assertFalse("/admin/service-hours".startswith(EMERGENCY_ADMIN_DENIED))

    def test_the_page_is_reachable_from_the_nav(self):
        # 2026-09-08：側欄改由 `_nav_html()` 產生，連結不再是 admin.py 的字面字串。
        from sidebar_render import sidebar_html
        self.assertIn('<a href="/admin/service-hours">服務時段</a>', sidebar_html())

    def test_bad_form_input_never_reaches_the_database(self):
        handler = re.search(
            r"async def save_service_hours.*?RedirectResponse\(f\"/admin/service-hours\?notice",
            ADMIN_SOURCE, re.S)
        body = handler.group(0)
        # 先解析、後落庫：ValueError 分支必須在 UPDATE 之前 return。
        self.assertLess(body.index("except ValueError"), body.index("UPDATE tenants"))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
