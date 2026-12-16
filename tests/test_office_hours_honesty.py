"""客服營業時間模型的行為測試——機器人在非服務時間必須改口說實話。

這個 repo 過去被「assertIn 比對原始碼字串」的假綠燈咬過，所以這裡一行原始碼
都不比對：每個案例都真的呼叫函式、真的餵一個時間點進去，再檢查輸出。
時間全部由參數注入，測試不會因為在半夜或假日跑而自己變紅。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1]))

from app.handoff_flow import advance, offer
from app.service_hours import (
    handoff_reply_notice,
    is_human_service_open,
    offer_notice,
    offline_notice,
    resolve_service_hours,
    summarize_service_status,
)

TZ = timezone(timedelta(hours=8), name="Asia/Taipei")

# 2026 年基準日（已核對星期）：
MON = (2026, 9, 7)     # 週一
THU = (2026, 9, 24)    # 週四
FRI = (2026, 9, 4)     # 週五
SAT = (2026, 9, 5)     # 週六
SUN = (2026, 9, 6)     # 週日
MOON_FESTIVAL_FRI = (2026, 9, 25)  # 週五，中秋節


def at(ymd, hour, minute=0):
    return datetime(*ymd, hour, minute, tzinfo=TZ)


def tenant_with(config):
    """最小租戶替身：營業時間只從 settings JSONB 讀，不碰資料庫。"""
    return SimpleNamespace(slug="ut", settings={"service_hours": config})


class _NoHolidayBase(unittest.TestCase):
    """預設把國定假日快取換成空的，讓大多數案例不依賴 data/ 底下的檔案。"""

    def setUp(self):
        patcher = patch("app.service_hours._holidays", return_value={})
        patcher.start()
        self.addCleanup(patcher.stop)


class DefaultOfficeWorkerScheduleTests(_NoHolidayBase):
    """預設班表＝一位正常上班族：週一至週五 09:00–18:00、午休 12:00–13:00。"""

    def test_inside_office_hours_is_open(self):
        self.assertTrue(is_human_service_open(at(MON, 10)))
        self.assertTrue(is_human_service_open(at(THU, 15, 30)))

    def test_start_and_end_boundaries(self):
        self.assertFalse(is_human_service_open(at(MON, 8, 59)))
        self.assertTrue(is_human_service_open(at(MON, 9, 0)))     # 剛好 09:00 算上班
        self.assertTrue(is_human_service_open(at(MON, 17, 59)))
        self.assertFalse(is_human_service_open(at(MON, 18, 0)))   # 剛好 18:00 算下班

    def test_lunch_break_boundaries(self):
        self.assertTrue(is_human_service_open(at(MON, 11, 59)))
        self.assertFalse(is_human_service_open(at(MON, 12, 0)))   # 剛好 12:00 進午休
        self.assertFalse(is_human_service_open(at(MON, 12, 30)))
        self.assertFalse(is_human_service_open(at(MON, 12, 59)))
        self.assertTrue(is_human_service_open(at(MON, 13, 0)))    # 剛好 13:00 回座

    def test_weekend_is_closed_all_day(self):
        for hour in (9, 12, 15, 23):
            self.assertFalse(is_human_service_open(at(SAT, hour)))
            self.assertFalse(is_human_service_open(at(SUN, hour)))

    def test_midnight_is_closed(self):
        self.assertFalse(is_human_service_open(at(MON, 3)))

    def test_naive_datetime_is_read_as_taipei_local_time(self):
        """沒帶時區的時間視為台北當地；當成 UTC 會整整差八小時、把白天判成半夜。"""
        self.assertTrue(is_human_service_open(datetime(2026, 9, 7, 10)))
        self.assertFalse(is_human_service_open(datetime(2026, 9, 7, 22)))


class PublicHolidayTests(unittest.TestCase):
    def test_public_holiday_weekday_is_closed(self):
        holidays = {2026: {"2026-09-25": "中秋節"}}
        with patch("app.service_hours._holidays", return_value=holidays):
            self.assertFalse(is_human_service_open(at(MOON_FESTIVAL_FRI, 10)))
            self.assertTrue(is_human_service_open(at(THU, 10)))

    def test_holiday_check_can_be_switched_off_per_brand(self):
        holidays = {2026: {"2026-09-25": "中秋節"}}
        brand = tenant_with({"respect_public_holidays": False})
        with patch("app.service_hours._holidays", return_value=holidays):
            self.assertTrue(is_human_service_open(at(MOON_FESTIVAL_FRI, 10), brand))

    def test_brand_specific_closed_date_is_closed(self):
        brand = tenant_with({"closed_dates": ["2026-09-07"]})
        with patch("app.service_hours._holidays", return_value={}):
            self.assertFalse(is_human_service_open(at(MON, 10), brand))
            self.assertTrue(is_human_service_open(at(THU, 10), brand))


class NextOpenTimeTests(_NoHolidayBase):
    def test_before_work_points_at_today(self):
        hours = resolve_service_hours()
        self.assertEqual(hours.next_open_at(at(MON, 7)), at(MON, 9))
        self.assertEqual(hours.next_open_text(at(MON, 7)), "今天 09:00")

    def test_during_lunch_points_at_end_of_lunch(self):
        hours = resolve_service_hours()
        self.assertEqual(hours.next_open_at(at(MON, 12, 30)), at(MON, 13))
        self.assertEqual(hours.next_open_text(at(MON, 12, 30)), "今天 13:00")

    def test_friday_night_points_at_next_monday(self):
        hours = resolve_service_hours()
        self.assertEqual(hours.next_open_at(at(FRI, 18, 30)), at(MON, 9))
        self.assertEqual(hours.next_open_text(at(FRI, 18, 30)), "9/7（週一）09:00")

    def test_sunday_night_points_at_tomorrow(self):
        hours = resolve_service_hours()
        self.assertEqual(hours.next_open_text(at(SUN, 20)), "明天 09:00")

    def test_next_open_skips_public_holiday(self):
        holidays = {2026: {"2026-09-25": "中秋節"}}
        with patch("app.service_hours._holidays", return_value=holidays):
            hours = resolve_service_hours()
            self.assertEqual(hours.next_open_at(at(THU, 18, 30)), at((2026, 9, 28), 9))
            self.assertEqual(hours.next_open_text(at(THU, 18, 30)), "9/28（週一）09:00")

    def test_schedule_with_no_working_day_returns_nothing(self):
        """沒有任何上班日時寧可不給時間點，也不要瞎掰一個。"""
        brand = tenant_with({"weekdays": []})
        hours = resolve_service_hours(brand)
        self.assertIsNone(hours.next_open_at(at(MON, 10)))
        self.assertEqual(hours.next_open_text(at(MON, 10)), "")


class CustomerFacingCopyTests(_NoHolidayBase):
    def test_inside_hours_says_nothing_extra(self):
        self.assertEqual(offer_notice(at(MON, 10)), "")
        promise = handoff_reply_notice(at(MON, 10))
        self.assertNotIn("非服務時間", promise)
        self.assertIn("接續處理", promise)

    def test_outside_hours_states_closed_and_next_open_time(self):
        notice = offline_notice(at(FRI, 22))
        self.assertIn("現在是非服務時間", notice)
        self.assertIn("客服人員不在線上", notice)
        self.assertIn("週一至週五 09:00–18:00", notice)
        self.assertIn("12:00–13:00 午休", notice)
        self.assertIn("下一次服務時間：9/7（週一）09:00", notice)
        self.assertIn("客服上班後會回覆您", notice)

    def test_lunch_break_copy_points_at_one_pm(self):
        notice = offline_notice(at(MON, 12, 30))
        self.assertIn("現在是非服務時間", notice)
        self.assertIn("下一次服務時間：今天 13:00", notice)

    def test_offer_notice_is_only_added_when_closed(self):
        self.assertEqual(offer_notice(at(MON, 10)), "")
        self.assertNotEqual(offer_notice(at(MON, 20)), "")

    def test_handoff_promise_changes_after_hours(self):
        promise = handoff_reply_notice(at(FRI, 22))
        self.assertIn("非服務時間", promise)
        self.assertIn("9/7（週一）09:00", promise)

    def test_promise_without_known_next_open_stays_vague_not_false(self):
        brand = tenant_with({"weekdays": []})
        self.assertIn("客服恢復服務後會回覆您", offline_notice(at(MON, 10), brand))
        self.assertIn("客服恢復服務後會回覆您", handoff_reply_notice(at(MON, 10), brand))


class HandoffFlowCopyTests(_NoHolidayBase):
    """留言流程真的會把那句實話講出去（走完 consent 這一步）。"""

    def _completed(self, notice=""):
        state = {"step": "consent", "phone": "0912345678", "issue": "想問鞋墊"}
        return advance(state, "同意並送出", notice)

    def test_default_completion_keeps_original_wording(self):
        result = self._completed()
        self.assertTrue(result.complete)
        self.assertIn("客服會在服務時間接續處理", result.text)

    def test_after_hours_completion_states_the_real_return_time(self):
        result = self._completed(handoff_reply_notice(at(FRI, 22)))
        self.assertTrue(result.complete)
        self.assertIn("非服務時間", result.text)
        self.assertIn("9/7（週一）09:00", result.text)
        self.assertNotIn("客服會在服務時間接續處理", result.text)

    def test_inside_hours_completion_does_not_mention_closed(self):
        result = self._completed(handoff_reply_notice(at(MON, 10)))
        self.assertNotIn("非服務時間", result.text)

    def test_offer_puts_the_closed_notice_first(self):
        """休息時間的公告要排在最前面——那句話會改變顧客接下來要不要等。

        2026-09-09：`user_request`／`contact_start`（顧客**自己說**要找人）
        改成直接進留言流程，不再多問一次「你確定嗎」，所以按鈕從
        ["繼續問智能客服", "確認聯絡客服"] 變成 ["取消留言"]。
        這一條要守的是**公告的位置**，不是那一版的按鈕；按鈕另外驗，
        才不會兩件事綁在一起、改一個就紅另一個。
        """
        proposal = offer("user_request", offline_notice(at(FRI, 22)))
        self.assertTrue(proposal.text.startswith("現在是非服務時間"),
                        "休息公告沒有排在最前面，顧客會先讀完一段才知道現在沒人")
        self.assertIn("電話或 Email", proposal.text, "公告之後要接著說怎麼留言")

    def test_an_explicit_request_is_not_asked_to_confirm_again(self):
        """顧客自己說要找人，就別再問一次要不要找人。

        反面在 `test_low_confidence_still_asks_the_customer_to_choose`：
        低信心是**我們**覺得答不好，那時才需要先問顧客要不要轉。
        """
        proposal = offer("user_request", offline_notice(at(FRI, 22)))
        self.assertEqual(["取消留言"], proposal.options)
        self.assertEqual("contact_bundle", proposal.state["step"])

    def test_low_confidence_still_asks_the_customer_to_choose(self):
        proposal = offer("low_confidence", offline_notice(at(FRI, 22)))
        self.assertEqual(["繼續問智能客服", "確認聯絡客服"], proposal.options,
                         "低信心那條路被一起改掉了——那條要先問顧客的意願")

    def test_offer_inside_hours_is_unchanged(self):
        self.assertFalse(offer("user_request", "").text.startswith("現在是非服務時間"))


class TenantConfigurationTests(_NoHolidayBase):
    """團隊 之後要自己改班表：全部從 tenants.settings 讀，不改 schema。"""

    def test_brand_can_move_hours_and_drop_lunch_break(self):
        brand = tenant_with({"open": "10:00", "close": "19:00", "breaks": []})
        self.assertFalse(is_human_service_open(at(MON, 9, 30), brand))
        self.assertTrue(is_human_service_open(at(MON, 12, 30), brand))
        self.assertTrue(is_human_service_open(at(MON, 18, 30), brand))
        self.assertFalse(is_human_service_open(at(MON, 19, 0), brand))

    def test_brand_can_open_on_saturday(self):
        brand = tenant_with({"weekdays": [1, 2, 3, 4, 5, 6]})
        self.assertTrue(is_human_service_open(at(SAT, 10), brand))
        self.assertFalse(is_human_service_open(at(SUN, 10), brand))
        self.assertEqual(resolve_service_hours(brand).describe(),
                         "週一至週六 09:00–18:00（12:00–13:00 午休）")

    def test_non_contiguous_weekdays_are_listed_individually(self):
        brand = tenant_with({"weekdays": [1, 3, 5], "breaks": []})
        self.assertEqual(resolve_service_hours(brand).describe(),
                         "週一、週三、週五 09:00–18:00")
        self.assertTrue(is_human_service_open(at((2026, 9, 9), 10), brand))   # 週三
        self.assertFalse(is_human_service_open(at((2026, 9, 8), 10), brand))  # 週二

    def test_brand_can_add_a_second_break(self):
        brand = tenant_with({"breaks": [["12:00", "13:00"], ["15:00", "15:30"]]})
        self.assertFalse(is_human_service_open(at(MON, 15, 10), brand))
        self.assertTrue(is_human_service_open(at(MON, 15, 30), brand))

    def test_broken_config_falls_back_to_the_default_schedule(self):
        """爛設定不可以變成「全天有人」——那正是要修掉的謊。"""
        brand = tenant_with({"open": "十點", "close": "abc", "weekdays": "everyday",
                             "breaks": "noon", "closed_dates": "2026-09-07"})
        self.assertTrue(is_human_service_open(at(MON, 10), brand))
        self.assertFalse(is_human_service_open(at(MON, 12, 30), brand))
        self.assertFalse(is_human_service_open(at(SAT, 10), brand))
        self.assertFalse(is_human_service_open(at(MON, 3), brand))

    def test_close_before_open_falls_back_to_the_default_schedule(self):
        brand = tenant_with({"open": "20:00", "close": "08:00"})
        self.assertTrue(is_human_service_open(at(MON, 10), brand))
        self.assertFalse(is_human_service_open(at(MON, 20), brand))

    def test_settings_without_service_hours_uses_defaults(self):
        bare = SimpleNamespace(slug="ut", settings={})
        self.assertTrue(is_human_service_open(at(MON, 10), bare))
        self.assertFalse(is_human_service_open(at(SAT, 10), bare))


class StatusContractTests(_NoHolidayBase):
    def test_closed_status_carries_the_next_open_time(self):
        status = summarize_service_status(9, 0, at(FRI, 22))
        self.assertFalse(status["is_open"])
        self.assertFalse(status["agent_online"])        # 心跳蓋不過班表
        self.assertEqual(status["online_agents"], 0)
        self.assertEqual(status["next_open_text"], "9/7（週一）09:00")
        self.assertTrue(status["next_open_at"].startswith("2026-09-07T09:00"))
        self.assertIn("非服務時間", status["offline_notice"])

    def test_open_status_has_no_offline_notice(self):
        status = summarize_service_status(2, 1, at(MON, 10))
        self.assertTrue(status["is_open"])
        self.assertTrue(status["agent_online"])
        self.assertEqual(status["offline_notice"], "")
        self.assertEqual(status["timezone"], "Asia/Taipei")

    def test_lunch_break_status_is_closed_even_with_agents_online(self):
        status = summarize_service_status(3, 0, at(MON, 12, 30))
        self.assertFalse(status["is_open"])
        self.assertFalse(status["agent_online"])
        self.assertEqual(status["next_open_text"], "今天 13:00")

    def test_brand_schedule_flows_through_to_the_status_contract(self):
        brand = tenant_with({"weekdays": [1, 2, 3, 4, 5, 6], "breaks": []})
        status = summarize_service_status(1, 0, at(SAT, 10), brand)
        self.assertTrue(status["is_open"])
        self.assertEqual(status["hours"], "週一至週六 09:00–18:00")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
