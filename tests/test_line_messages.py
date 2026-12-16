"""訊息組裝的限制測試。

為什麼這些值得測：訊息長相的錯誤在送出去之前很難發現——少一個欄位、
按鈕多一顆、URL 寫成 http，LINE 有的會拒收、有的會安靜地不能點。
組裝與發送分開的整個理由，就是讓這些限制能在這裡被釘住。

deny 面比 allow 面重要：能組出訊息不稀奇，該擋的有沒有擋住才是重點。
"""
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import line_messages as lm  # noqa: E402


class TextAndImageTests(unittest.TestCase):
    def test_a_plain_text_message(self):
        self.assertEqual(lm.text_message("您好"), {"type": "text", "text": "您好"})

    def test_empty_text_is_refused(self):
        with self.assertRaises(lm.MessageError):
            lm.text_message("   ")

    def test_image_and_text_travel_together(self):
        """一次送出兩個 object 與只送一則的成本相同——分兩次送是白花額度。"""
        parts = lm.image_with_text("https://x.tw/a.jpg", "新款上市")
        self.assertEqual([p["type"] for p in parts], ["image", "text"])
        self.assertEqual(parts[0]["previewImageUrl"], "https://x.tw/a.jpg",
                         "沒給預覽圖時要用原圖，不能留空")

    def test_http_images_are_refused(self):
        """http 不會報錯，它會安靜地顯示不出來——那比報錯更難查。"""
        with self.assertRaises(lm.MessageError):
            lm.image_message("http://x.tw/a.jpg")


class ButtonsCardTests(unittest.TestCase):
    def _card(self, **overrides):
        kwargs = dict(title="秋季保養", body="鞋墊用滿六個月了嗎",
                      buttons=[{"label": "看方案", "url": "https://x.tw/p"}],
                      image_url="https://x.tw/a.jpg")
        kwargs.update(overrides)
        return lm.buttons_card(**kwargs)

    def test_a_card_with_an_image_and_a_link(self):
        card = self._card()
        self.assertEqual(card["type"], "template")
        self.assertEqual(card["template"]["type"], "buttons")
        self.assertEqual(card["template"]["actions"][0]["uri"], "https://x.tw/p")
        self.assertEqual(card["template"]["thumbnailImageUrl"], "https://x.tw/a.jpg")

    def test_the_notification_line_defaults_to_the_title(self):
        """altText 留空的話顧客只會收到一則空白通知，等於白發。"""
        self.assertEqual(self._card()["altText"], "秋季保養")

    def test_a_card_without_buttons_is_refused(self):
        with self.assertRaises(lm.MessageError):
            self._card(buttons=[])

    def test_more_than_four_buttons_is_refused(self):
        buttons = [{"label": f"選項{i}", "url": "https://x.tw/p"} for i in range(5)]
        with self.assertRaises(lm.MessageError) as caught:
            self._card(buttons=buttons)
        self.assertIn("輪播", str(caught.exception), "擋下來時要告訴人可以改用什麼")

    def test_a_button_that_does_nothing_is_refused(self):
        with self.assertRaises(lm.MessageError):
            self._card(buttons=[{"label": "點我"}])

    def test_an_overlong_title_is_refused_not_truncated(self):
        """安靜截斷會讓人以為自己設定的字發出去了。"""
        with self.assertRaises(lm.MessageError):
            self._card(title="標" * 41)


class CarouselTests(unittest.TestCase):
    def _cards(self, count=2, buttons_each=1):
        return [{"title": f"商品{i}", "body": "說明",
                 "image_url": "https://x.tw/a.jpg",
                 "buttons": [{"label": f"看{j}", "url": "https://x.tw/p"}
                             for j in range(buttons_each)]}
                for i in range(count)]

    def test_a_two_card_carousel(self):
        message = lm.carousel_card(self._cards(), alt_text="本月精選")
        self.assertEqual(message["template"]["type"], "carousel")
        self.assertEqual(len(message["template"]["columns"]), 2)

    def test_over_ten_cards_is_refused(self):
        with self.assertRaises(lm.MessageError):
            lm.carousel_card(self._cards(11), alt_text="太多了")

    def test_uneven_button_counts_are_refused_with_a_way_out(self):
        """LINE 規定每張按鈕數要一樣，不然整則被拒收——而那個錯誤訊息很難懂。"""
        cards = self._cards(2, buttons_each=1)
        cards[1]["buttons"].append({"label": "再一個", "url": "https://x.tw/q"})
        with self.assertRaises(lm.MessageError) as caught:
            lm.carousel_card(cards, alt_text="不一致")
        self.assertIn("補一顆", str(caught.exception))


class RequestAssemblyTests(unittest.TestCase):
    def test_image_and_text_count_as_two_objects(self):
        request = lm.as_request(lm.image_with_text("https://x.tw/a.jpg", "說明"))
        self.assertEqual(len(request), 2)

    def test_more_than_five_objects_is_refused(self):
        with self.assertRaises(lm.MessageError) as caught:
            lm.as_request([lm.text_message(f"第 {i} 則") for i in range(6)])
        self.assertIn("額度", str(caught.exception),
                      "擋下來時要說清楚代價：拆成兩次會花掉兩則")

    def test_nothing_to_send_is_refused(self):
        with self.assertRaises(lm.MessageError):
            lm.as_request([])


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
