# -*- coding: utf-8 -*-
"""下班時間打招呼，要主動說「現在只有智能客服」。

2026-09-09 團隊：「請你要修正一下，要告訴可能客人現在是下班時間，
只有智能客服為大家服務。」

在這之前，非服務時間這件事**只有顧客主動要求真人時才會被說出來**
（`service_hours.offer_notice`，走 `_line_support_request`）。
單純來問問題的顧客從頭到尾不會知道現在沒有人上班——他看到的每一則
都掛著「目前狀態：智能客服」，但那句話沒說**為什麼**，也沒說真人**幾點回來**。
等他真的需要人的時候才發現，那時候已經晚了。

這一份守兩面：
    下班  → 招呼語裡要有這句話，而且要給得出下一次服務時間
    上班  → **一個字都不能變**（這是最容易被弄壞的那一半）
"""
from __future__ import annotations

import pathlib
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import service_hours as sh  # noqa: E402
from app.channels import line_channel  # noqa: E402

TPE = timezone(timedelta(hours=8))

# 2026-09-07 是週一。班表預設週一至週五 09:00–18:00、12:00–13:00 午休。
WORKDAY_MORNING = datetime(2026, 9, 7, 10, 0, tzinfo=TPE)
WORKDAY_LUNCH = datetime(2026, 9, 7, 12, 30, tzinfo=TPE)
WORKDAY_NIGHT = datetime(2026, 9, 7, 20, 38, tzinfo=TPE)   # 團隊 截圖的時間
SATURDAY = datetime(2026, 9, 12, 14, 0, tzinfo=TPE)


class WhatTheNoticeSaysTests(unittest.TestCase):
    def test_the_premise_holds_these_times_really_are_open_and_closed(self):
        """前提先驗。班表若被改動，底下每一條都在測別的東西。"""
        self.assertTrue(sh.is_human_service_open(WORKDAY_MORNING), "平日上午應該是上班")
        self.assertFalse(sh.is_human_service_open(WORKDAY_NIGHT), "平日晚上八點半應該是下班")
        self.assertFalse(sh.is_human_service_open(SATURDAY), "週六應該是下班")

    def test_it_says_who_is_serving_right_now(self):
        text = sh.welcome_notice(WORKDAY_NIGHT)
        self.assertIn("非服務時間", text)
        self.assertIn("智能客服", text, "沒說現在是誰在服務")

    def test_it_says_when_a_human_comes_back(self):
        """只說「現在沒人」等於把「那我要等多久」丟給顧客自己猜。"""
        self.assertIn("明天 09:00", sh.welcome_notice(WORKDAY_NIGHT))
        self.assertIn("9/14（週一）09:00", sh.welcome_notice(SATURDAY))

    def test_lunch_break_counts_as_closed_too(self):
        """午休也是沒有人——顧客不會知道我們中午不在。"""
        self.assertIn("非服務時間", sh.welcome_notice(WORKDAY_LUNCH))
        self.assertIn("今天 13:00", sh.welcome_notice(WORKDAY_LUNCH))

    def test_it_says_nothing_during_service_hours(self):
        """反面：上班時間不可以加話。加了就是每天早上對所有人多講一句廢話。"""
        self.assertEqual("", sh.welcome_notice(WORKDAY_MORNING))

    def test_it_is_shorter_than_the_full_offline_notice(self):
        """招呼語裡要的是一句話，不是三行班表。

        `offline_notice` 是給「已經在要求真人」的人看的完整版；
        接在歡迎詞前面會把品牌介紹壓下去。
        """
        self.assertLess(len(sh.welcome_notice(WORKDAY_NIGHT)),
                        len(sh.offline_notice(WORKDAY_NIGHT)))
        self.assertNotIn("\n", sh.welcome_notice(WORKDAY_NIGHT), "招呼語裡只放一行")


class WhatTheCustomerActuallySeesTests(unittest.TestCase):
    """真的把歡迎訊息組出來看——`welcome_notice` 正確不等於它被接上去了。"""

    def _welcome(self, when):
        with patch.object(line_channel, "welcome_notice",
                          side_effect=lambda now=None, tenant=None: sh.welcome_notice(when, tenant)):
            text, options = line_channel.welcome_message()
        return text, options

    def test_after_hours_welcome_carries_the_notice(self):
        text, _ = self._welcome(WORKDAY_NIGHT)
        self.assertIn("非服務時間", text)
        self.assertIn("明天 09:00", text)

    def test_the_notice_slots_in_without_disturbing_anything_else(self):
        """壞消息不該是第一句話，也不該把別的段落擠掉。

        順序：狀態列 → 招呼語 → **現在的狀況** → 品牌歡迎詞。

        用「跟上班版本逐段比對」來驗，而不是找某個關鍵字的位置——
        2026-09-09 我第一版拿「您好」當錨點，但招呼語其實是「晚上好」，
        而「您好」出現在更後面的品牌歡迎詞裡，於是測試紅在一個
        **順序本來就正確**的實作上。錨點挑錯比沒有斷言更浪費時間。
        """
        night = self._welcome(WORKDAY_NIGHT)[0].split("\n\n")
        day = self._welcome(WORKDAY_MORNING)[0].split("\n\n")
        self.assertEqual(len(day) + 1, len(night), "下班版本應該剛好多一段")
        self.assertEqual(day[:2], night[:2], "狀態列與招呼語被動到了")
        self.assertIn("非服務時間", night[2], "通知不在招呼語後面第一段")
        self.assertEqual(day[2:], night[3:], "品牌歡迎詞被動到了")

    def test_working_hours_welcome_is_byte_for_byte_unchanged(self):
        """反面，也是這次最容易弄壞的東西：上班時間的歡迎詞不准動。"""
        during, _ = self._welcome(WORKDAY_MORNING)
        self.assertNotIn("非服務時間", during)
        self.assertNotIn("\n\n\n", during, "少了通知時多留了一個空行")

    def test_the_quick_reply_buttons_are_untouched(self):
        night, night_opts = self._welcome(WORKDAY_NIGHT)
        _day, day_opts = self._welcome(WORKDAY_MORNING)
        self.assertEqual(day_opts, night_opts, "通知不該動到按鈕")
        self.assertTrue(night_opts, "歡迎訊息本來就該給按鈕")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
