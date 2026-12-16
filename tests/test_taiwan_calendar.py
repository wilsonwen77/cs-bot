from pathlib import Path
import json
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parents[1]))
from app.taiwan_calendar import cached_holiday, find_official_csv, parse_official_csv


CSV = "西元日期,星期,是否放假,備註\n20270101,五,2,元旦\n20270205,五,2,農曆除夕\n20270206,六,2,春節\n20270609,三,2,端午節\n20270915,三,2,中秋節\n".encode("utf-8-sig")


class TaiwanCalendarTests(unittest.TestCase):
    def test_parse_documented_dgpa_columns(self):
        days = parse_official_csv(CSV, 2027)
        self.assertEqual(days["2027-02-05"], "除夕")
        self.assertEqual(days["2027-09-15"], "中秋節")

    def test_incomplete_or_wrong_year_is_denied(self):
        with self.assertRaisesRegex(ValueError, "DGPA_CALENDAR_INCOMPLETE"):
            parse_official_csv(CSV, 2028)

    def test_only_official_dgpa_csv_is_selected(self):
        page = '''<a href="https://evil.test/116年.csv">bad</a>
        <a href="https://www.dgpa.gov.tw/FileConversion?name=116%E5%B9%B4.csv&filename=x.csv">good</a>'''
        self.assertEqual(find_official_csv(page, 2027).split("?")[0],
                         "https://www.dgpa.gov.tw/FileConversion")

    def test_cache_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.json"
            path.write_text(json.dumps({"years":{"2027":{"2027-02-05":"除夕"}}}), encoding="utf-8")
            from datetime import date
            self.assertEqual(cached_holiday(date(2027,2,5), path), "除夕")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
