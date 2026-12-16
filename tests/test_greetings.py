import unittest
from datetime import date, datetime
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parents[1]))
from app.greetings import TAIPEI, contextual_greeting, holiday_name, period_greeting

TZ = TAIPEI


class GreetingTests(unittest.TestCase):
    def test_six_time_periods(self):
        cases = {2: "還醒著", 7: "慢慢來", 12: "午餐", 15: "理清楚", 20: "慢慢說", 23: "夜深"}
        for hour, phrase in cases.items():
            reply = period_greeting(datetime(2027, 3, 2, hour, tzinfo=TZ))
            self.assertIn(phrase, reply)
            self.assertLessEqual(len(reply), 40)

    def test_each_period_has_a_distinct_reply(self):
        replies = {
            period_greeting(datetime(2027, 3, 2, hour, tzinfo=TZ))
            for hour in (2, 7, 12, 15, 20, 23)
        }
        self.assertEqual(len(replies), 6)

    def test_taiwan_family_and_lunar_holidays(self):
        self.assertEqual(holiday_name(date(2027, 5, 9)), "母親節")
        self.assertEqual(holiday_name(date(2027, 8, 8)), "父親節")
        self.assertEqual(holiday_name(date(2027, 2, 6)), "春節")

    def test_holiday_greeting_combines_context_and_period(self):
        text = contextual_greeting(datetime(2027, 5, 9, 9, tzinfo=TZ))
        self.assertIn("母親節快樂", text)
        self.assertIn("早安", text)
        self.assertLessEqual(sum(ord(ch) > 0xFFFF for ch in text), 1)

    def test_non_holiday_does_not_invent_one(self):
        text = contextual_greeting(datetime(2027, 3, 2, 15, tzinfo=TZ))
        self.assertNotIn("節", text)
        self.assertIn("下午", text)
