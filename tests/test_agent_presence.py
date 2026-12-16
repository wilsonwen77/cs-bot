from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).parents[1]))
from app.service_hours import summarize_service_status

TZ = timezone(timedelta(hours=8), name="Asia/Taipei")


class AgentPresenceTests(unittest.TestCase):
    def test_online_busy_offline_contract(self):
        weekday = datetime(2026, 8, 24, 10, tzinfo=TZ)
        self.assertTrue(summarize_service_status(1, 0, weekday)["agent_online"])
        self.assertTrue(summarize_service_status(0, 1, weekday)["agent_busy"])
        offline = summarize_service_status(0, 0, weekday)
        self.assertFalse(offline["agent_online"])
        self.assertFalse(offline["agent_busy"])

    def test_heartbeat_cannot_override_service_hours(self):
        weekend = datetime(2026, 8, 23, 10, tzinfo=TZ)
        status = summarize_service_status(9, 0, weekend)
        self.assertFalse(status["is_open"])
        self.assertFalse(status["agent_online"])

    def test_non_positive_online_count_never_claims_availability(self):
        weekday = datetime(2026, 8, 24, 10, tzinfo=TZ)
        status = summarize_service_status(-1, 0, weekday)
        self.assertFalse(status["agent_online"])


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
