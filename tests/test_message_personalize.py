"""個人化變數、快速回覆、疲勞控制的行為測試。

為什麼這些值得測：這一層的錯誤不會被 LINE 拒收，會被照常送出去。
訊息形狀壞掉頂多發不出去（那是 test_line_messages 的守備範圍），
但「您好，{{會員姓名}}」、代入後超長被截、深夜把長輩吵醒——
這些都是成功送達之後才丟臉的失敗，只有在這裡擋得住。

deny 面比 allow 面重要：能換掉變數不稀奇，該擋的有沒有擋住才是重點。
"""
import pathlib
import sys
import unittest
from datetime import datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import line_messages as lm            # noqa: E402
from app import message_personalize as mp      # noqa: E402

PERSON = {"display_name": "王小明", "brand_name": "康福銀髮", "join_source": "門市 QR"}


class VariableRenderingTests(unittest.TestCase):
    """每一個放得下文字的位置都要換到——漏一個，顧客就會看到那四個字。"""

    def test_text_message(self):
        message = lm.text_message("{{會員姓名}}您好，這是{{品牌名稱}}的通知")
        self.assertEqual(mp.render(message, PERSON)["text"],
                         "王小明您好，這是康福銀髮的通知")

    def test_template_title_and_body_and_alt_text(self):
        card = lm.buttons_card(title="{{會員姓名}}的專屬方案",
                               body="{{品牌名稱}}為您準備的秋季保養",
                               buttons=[{"label": "看方案", "url": "https://x.tw/p"}])
        out = mp.render(card, PERSON)
        self.assertEqual(out["template"]["title"], "王小明的專屬方案")
        self.assertEqual(out["template"]["text"], "康福銀髮為您準備的秋季保養")
        # altText 是通知列的字；只換卡片不換通知，顧客會先在通知列看到變數。
        self.assertEqual(out["altText"], "王小明的專屬方案")

    def test_carousel_columns_and_button_labels(self):
        cards = [{"title": f"{{{{會員姓名}}}}的第{i}張", "body": "說明",
                  "buttons": [{"label": "{{品牌名稱}}方案", "url": "https://x.tw/p"}]}
                 for i in (1, 2, 3)]
        out = mp.render(lm.carousel_card(cards, alt_text="{{品牌名稱}}精選"), PERSON)
        columns = out["template"]["columns"]
        self.assertEqual([c["title"] for c in columns],
                         ["王小明的第1張", "王小明的第2張", "王小明的第3張"],
                         "預覽通常只看第一張，第三張漏換也沒人會發現")
        self.assertEqual(columns[2]["actions"][0]["label"], "康福銀髮方案")

    def test_the_draft_is_not_modified(self):
        """同一份草稿要發給幾千個人，就地改的話第二個人會拿到第一個人的名字。"""
        draft = lm.text_message("{{會員姓名}}您好")
        mp.render(draft, PERSON)
        self.assertEqual(draft["text"], "{{會員姓名}}您好")

    def test_links_are_never_personalized(self):
        """網址是機器讀的欄位；讓顧客資料決定連到哪裡，是把資料當程式碼用。"""
        card = lm.buttons_card(title="看看", body="說明",
                               buttons=[{"label": "前往",
                                         "url": "https://x.tw/p?ref={{會員姓名}}"}])
        out = mp.render(card, PERSON)
        self.assertEqual(out["template"]["actions"][0]["uri"],
                         "https://x.tw/p?ref={{會員姓名}}")

    def test_a_nickname_with_a_newline_is_flattened(self):
        """暱稱是顧客自己設定的，換行進到標題會把版面撐爛。"""
        out = mp.render(lm.text_message("{{會員姓名}}您好"),
                        {"display_name": "王\n小明"})
        self.assertEqual(out["text"], "王 小明您好")


class DenyTests(unittest.TestCase):
    def test_an_unknown_variable_is_refused(self):
        """打錯字的人正在等回饋；安靜略過等於讓他把錯字發給幾千個人。"""
        with self.assertRaises(mp.PersonalizeError) as caught:
            mp.render(lm.text_message("您的點數是{{點數餘額}}"), PERSON)
        message = str(caught.exception)
        self.assertIn("{{點數餘額}}", message, "要說是哪一個變數不認得")
        self.assertIn("{{會員姓名}}", message, "要順便列出目前可用的變數")

    def test_too_long_after_rendering_names_the_culprit(self):
        """草稿看起來合法（40 字整），代入真名之後才爆——這是最典型的線上事故。"""
        draft_title = "{{會員姓名}}" + "秋" * 32          # 8 + 32 = 40，剛好合法
        card = lm.buttons_card(title=draft_title, body="說明",
                               buttons=[{"label": "看", "url": "https://x.tw/p"}])
        with self.assertRaises(mp.PersonalizeError) as caught:
            mp.render(card, {"display_name": "王" * 12})
        message = str(caught.exception)
        self.assertIn("{{會員姓名}}", message, "要說得出是哪個變數撐爆的")
        self.assertIn("王" * 12, message, "要秀出代入的值，人才知道要縮誰")
        self.assertIn("40", message)

    def test_a_draft_that_is_already_too_long_says_so_plainly(self):
        """沒有變數卻超長，錯的是草稿本身，訊息不該硬指一個變數。"""
        with self.assertRaises(mp.PersonalizeError) as caught:
            mp.render({"type": "text", "text": "字" * (lm.MAX_TEXT_CHARS + 1)}, PERSON)
        self.assertNotIn("代入", str(caught.exception))


class FallbackTests(unittest.TestCase):
    """查無資料時：不留空字串（會斷句），也不留原文（會漏出程式碼）。"""

    def test_a_missing_name_becomes_the_polite_you(self):
        out = mp.render(lm.text_message("親愛的{{會員姓名}}，感謝您"), {})
        self.assertEqual(out["text"], "親愛的您，感謝您")

    def test_an_empty_name_in_the_database_is_treated_as_missing(self):
        """'' 和 NULL 對顧客來說是同一件事：我們不知道他叫什麼。"""
        out = mp.render(lm.text_message("親愛的{{會員姓名}}"), {"display_name": "   "})
        self.assertEqual(out["text"], "親愛的您")

    def test_the_honorific_is_not_doubled(self):
        """「{{會員姓名}}您好」代入 fallback 會變「您您好」，那比留空更蠢。"""
        out = mp.render(lm.text_message("{{會員姓名}}您好"), {})
        self.assertEqual(out["text"], "您好")

    def test_brand_and_source_have_their_own_fallbacks(self):
        out = mp.render(lm.text_message("感謝支持{{品牌名稱}}，您從{{加入來源}}加入"), {})
        self.assertEqual(out["text"], "感謝支持我們，您從官方帳號加入")


class QuickReplyTests(unittest.TestCase):
    """顧客點快速回覆＝顧客主動說話＝我們可以用 Reply 回覆＝不吃那 200 則額度。"""

    def test_replies_are_attached(self):
        out = mp.with_quick_replies(
            lm.text_message("需要什麼協助嗎"),
            [{"label": "看方案", "text": "看方案"},
             {"label": "我要諮詢", "data": "action=consult"}])
        items = out["quickReply"]["items"]
        self.assertEqual([i["action"]["type"] for i in items], ["message", "postback"])
        self.assertEqual(items[0]["action"]["text"], "看方案")
        # postback 不會在聊天室留下顧客說的話，displayText 補上才看得出他按了什麼。
        self.assertEqual(items[1]["action"]["displayText"], "我要諮詢")

    def test_a_list_gets_them_on_the_last_message_only(self):
        """LINE 只顯示最後一個 message object 的 quickReply，掛前面等於白掛。"""
        parts = mp.with_quick_replies(
            lm.image_with_text("https://x.tw/a.jpg", "新款上市"),
            [{"label": "看方案", "text": "看方案"}])
        self.assertNotIn("quickReply", parts[0])
        self.assertIn("quickReply", parts[1])

    def test_more_than_thirteen_is_refused(self):
        replies = [{"label": f"選項{i}", "text": f"選項{i}"} for i in range(14)]
        with self.assertRaises(mp.PersonalizeError) as caught:
            mp.with_quick_replies(lm.text_message("請選"), replies)
        self.assertIn("13", str(caught.exception))

    def test_an_overlong_label_is_refused(self):
        with self.assertRaises(mp.PersonalizeError):
            mp.with_quick_replies(lm.text_message("請選"),
                                  [{"label": "選" * 21, "text": "選"}])

    def test_a_label_free_reply_is_refused(self):
        with self.assertRaises(mp.PersonalizeError):
            mp.with_quick_replies(lm.text_message("請選"), [{"text": "看方案"}])

    def test_quick_reply_labels_are_personalized_too(self):
        message = mp.with_quick_replies(lm.text_message("您好"),
                                        [{"label": "{{品牌名稱}}方案", "text": "看方案"}])
        out = mp.render(message, PERSON)
        self.assertEqual(out["quickReply"]["items"][0]["action"]["label"], "康福銀髮方案")


class FatigueTests(unittest.TestCase):
    """少發一則的代價，遠小於被封鎖——被封鎖沒有補救辦法。"""

    NOON = datetime(2026, 9, 4, 12, 0, tzinfo=mp.TAIPEI)

    def test_nobody_contacted_yet_goes_through(self):
        skip, why = mp.should_skip([], self.NOON)
        self.assertFalse(skip)
        self.assertIn("可以發", why)

    def test_one_a_day_is_the_limit(self):
        skip, why = mp.should_skip([self.NOON - timedelta(hours=3)], self.NOON)
        self.assertTrue(skip)
        self.assertIn("24 小時", why)

    def test_exactly_twenty_four_hours_ago_no_longer_counts(self):
        """邊界要選一邊：滿 24 小時算過去了，「一天一則」才真的天天發得出來。"""
        skip, _ = mp.should_skip([self.NOON - timedelta(hours=24)], self.NOON)
        self.assertFalse(skip)

    def test_one_minute_short_of_a_day_still_counts(self):
        skip, _ = mp.should_skip(
            [self.NOON - timedelta(hours=23, minutes=59)], self.NOON)
        self.assertTrue(skip)

    def test_three_in_seven_days_is_the_limit(self):
        contacts = [self.NOON - timedelta(days=d) for d in (2, 4, 6)]
        skip, why = mp.should_skip(contacts, self.NOON)
        self.assertTrue(skip)
        self.assertIn("7 天", why)

    def test_the_seventh_day_falls_out_of_the_window(self):
        contacts = [self.NOON - timedelta(days=d) for d in (2, 4, 7)]
        skip, _ = mp.should_skip(contacts, self.NOON)
        self.assertFalse(skip, "剛好滿 7 天的那一則已經滾出視窗")

    def test_late_night_is_blocked(self):
        skip, why = mp.should_skip([], datetime(2026, 9, 4, 22, 30))
        self.assertTrue(skip)
        self.assertIn("不打擾", why)

    def test_the_quiet_window_starts_at_nine_and_ends_at_eight(self):
        for hour, minute, blocked in ((20, 59, False), (21, 0, True),
                                      (7, 59, True), (8, 0, False)):
            with self.subTest(hour=hour, minute=minute):
                skip, _ = mp.should_skip([], datetime(2026, 9, 4, hour, minute))
                self.assertEqual(skip, blocked)

    def test_naive_times_are_taipei_not_utc(self):
        """當成 UTC 會整整差八小時——剛好把「深夜不打擾」變成「只在深夜發」。"""
        utc_thirteen = datetime(2026, 9, 4, 13, 0, tzinfo=timezone.utc)  # 台北 21:00
        skip, _ = mp.should_skip([], utc_thirteen)
        self.assertTrue(skip)

    def test_a_frequency_limit_is_reported_before_the_quiet_hours(self):
        """次數用完是「今天別想了」，深夜只是「等天亮」；先講前者才不會誤以為能補發。"""
        night = datetime(2026, 9, 4, 22, 0, tzinfo=mp.TAIPEI)
        skip, why = mp.should_skip([night - timedelta(hours=1)], night)
        self.assertTrue(skip)
        self.assertIn("24 小時", why)

    def test_quiet_hours_can_be_turned_off(self):
        skip, _ = mp.should_skip([], datetime(2026, 9, 4, 23, 0), quiet_hours=None)
        self.assertFalse(skip)

    def test_a_zero_limit_stops_everything(self):
        skip, _ = mp.should_skip([], self.NOON, max_per_day=0)
        self.assertTrue(skip)

    def test_an_identical_quiet_window_is_refused(self):
        """(8, 8) 是「整天安靜」還是「完全不安靜」？講不清楚的參數就退件。"""
        with self.assertRaises(mp.PersonalizeError):
            mp.should_skip([], self.NOON, quiet_hours=(8, 8))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
