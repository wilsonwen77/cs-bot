from datetime import datetime
import unittest
from datetime import timedelta, timezone

from app.service_hours import is_human_service_open, summarize_service_status

TZ = timezone(timedelta(hours=8), name="Asia/Taipei")


def at(year, month, day, hour, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=TZ)


class ServiceHoursTests(unittest.TestCase):
    def test_weekday_boundaries(self):
        monday = (2026, 8, 24)
        self.assertFalse(is_human_service_open(at(*monday, 8, 59)))
        self.assertTrue(is_human_service_open(at(*monday, 9, 0)))
        self.assertTrue(is_human_service_open(at(*monday, 17, 59)))
        self.assertFalse(is_human_service_open(at(*monday, 18, 0)))

    def test_weekend_is_closed(self):
        self.assertFalse(is_human_service_open(at(2026, 8, 22, 10)))
        self.assertFalse(is_human_service_open(at(2026, 8, 23, 10)))

    def test_status_contract(self):
        value = summarize_service_status(2, 1, at(2026, 8, 24, 10))
        self.assertTrue(value["agent_online"])
        self.assertFalse(value["agent_busy"])
        self.assertEqual(value["online_agents"], 2)

    def test_busy_and_off_hours_are_truthful(self):
        busy = summarize_service_status(0, 1, at(2026, 8, 24, 10))
        self.assertFalse(busy["agent_online"])
        self.assertTrue(busy["agent_busy"])
        closed = summarize_service_status(3, 0, at(2026, 8, 24, 20))
        self.assertFalse(closed["agent_online"])
        self.assertEqual(closed["online_agents"], 0)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
