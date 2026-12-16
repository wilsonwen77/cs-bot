"""簡版標記 → LINE 訊息的轉換測試。

為什麼這些值得測：這一層的輸入是**人手打的字**，而人會打錯、會貼進別的網頁
複製來的 HTML、會以為粗體有效。組得出訊息不稀奇，重點是：

    該擋的有沒有擋住（`<script>`、`javascript:` 連結、超過 5 則）
    做不到的有沒有講出來（粗體、表格、輪播併不成）——而不是安靜吃掉
    預覽跟實際發出去的是不是同一件事（人會照著預覽按送出）

deny 面比 allow 面重要，所以下面的比重是刻意的。
"""
import json
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import line_messages as lm  # noqa: E402
from app import message_compose as mc  # noqa: E402


def dump(messages) -> str:
    """整組訊息攤成一個字串，用來問「這個東西到底有沒有跟著發出去」。"""
    return json.dumps(messages, ensure_ascii=False)


class ShapeTests(unittest.TestCase):
    """四種形式各一條：證明「人寫什麼」對得到「LINE 的哪一種」。"""

    def test_plain_text_becomes_one_text_message(self):
        messages, warnings = mc.compose("今天公休，明天照常營業。")
        self.assertEqual(messages, [{"type": "text", "text": "今天公休，明天照常營業。"}])
        self.assertEqual(warnings, [], "沒問題的內容不該產生噪音警告")

    def test_a_title_without_buttons_stays_the_first_line_of_text(self):
        """沒有按鈕就沒有卡片，標題沒有欄位可放——當成第一行才是它本來的樣子。"""
        messages, _ = mc.compose("# 公休通知\n明天照常營業。")
        self.assertEqual(messages[0]["text"], "公休通知\n明天照常營業。")

    def test_image_plus_text_travels_as_two_objects(self):
        """圖與字要在同一次送出：多個 object 不加價，分兩次送才是白花額度。"""
        messages, _ = mc.compose("新款上市\n![新款](https://x.tw/a.jpg)")
        self.assertEqual([m["type"] for m in messages], ["image", "text"])
        self.assertEqual(messages[0]["originalContentUrl"], "https://x.tw/a.jpg")
        self.assertEqual(messages[1]["text"], "新款上市")

    def test_image_title_and_button_become_one_card(self):
        messages, warnings = mc.compose(
            "# 秋季保養\n"
            "鞋墊用滿六個月了嗎？\n"
            "![](https://x.tw/a.jpg)\n"
            "[看保養方案](https://x.tw/p)\n")
        self.assertEqual(len(messages), 1)
        template = messages[0]["template"]
        self.assertEqual(template["type"], "buttons")
        self.assertEqual(template["title"], "秋季保養")
        self.assertEqual(template["text"], "鞋墊用滿六個月了嗎？")
        self.assertEqual(template["thumbnailImageUrl"], "https://x.tw/a.jpg")
        self.assertEqual(template["actions"][0]["uri"], "https://x.tw/p")
        self.assertEqual(warnings, [])

    def test_several_sections_with_buttons_become_one_carousel(self):
        """三張卡做成輪播只佔 1 個位置，做成三張獨立卡要佔 3 個——這是省額度的關鍵。"""
        messages, warnings = mc.compose(
            "# 商品甲\n說明甲\n[看甲](https://x.tw/a)\n"
            "---\n"
            "# 商品乙\n說明乙\n[看乙](https://x.tw/b)\n"
            "---\n"
            "# 商品丙\n說明丙\n[看丙](https://x.tw/c)\n")
        self.assertEqual(len(messages), 1, "三張卡應該併成一則輪播")
        self.assertEqual(messages[0]["template"]["type"], "carousel")
        self.assertEqual(len(messages[0]["template"]["columns"]), 3)
        self.assertEqual(warnings, [])

    def test_a_divider_without_buttons_makes_separate_messages(self):
        messages, _ = mc.compose("第一件事\n---\n第二件事")
        self.assertEqual([m["text"] for m in messages], ["第一件事", "第二件事"])


class SafetyTests(unittest.TestCase):
    """貼進來的內容當敵意輸入處理。使用者不是攻擊者，但他複製的來源不是我們寫的。"""

    def test_script_tags_are_stripped_with_their_content(self):
        messages, warnings = mc.compose("<script>alert('壞事')</script><p>你好</p>")
        self.assertNotIn("alert", dump(messages), "script 的內容不能跟著發出去")
        self.assertNotIn("壞事", dump(messages))
        self.assertEqual(messages[0]["text"], "你好")
        self.assertTrue(any("script" in w for w in warnings),
                        "剝掉東西要說出來，不能安靜吃掉")

    def test_a_javascript_button_is_refused(self):
        with self.assertRaises(mc.ComposeError) as caught:
            mc.compose("# 標題\n說明\n[點我](javascript:alert)")
        self.assertIn("javascript", str(caught.exception))

    def test_a_javascript_button_is_refused_whatever_the_casing(self):
        """大小寫與夾帶的空白都不能繞過——`JaVaScRiPt:` 一樣會執行。"""
        with self.assertRaises(mc.ComposeError):
            mc.compose("# 標題\n說明\n[點我]( JaVaScRiPt:alert )")

    def test_a_javascript_link_never_becomes_a_tappable_button(self):
        """帶括號的 payload 解析不成按鈕，但也不能悄悄變成可點的東西。"""
        messages, _ = mc.compose("看這裡 [點我](javascript:alert(1))")
        self.assertEqual(messages[0]["type"], "text")
        self.assertNotIn("uri", dump(messages))

    def test_a_data_url_image_is_refused(self):
        with self.assertRaises(mc.ComposeError):
            mc.compose("![圖](data:image/png;base64,AAAA)")

    def test_event_attributes_do_not_survive(self):
        messages, warnings = mc.compose(
            '<a href="https://x.tw/p" onclick="steal()">看方案</a>')
        self.assertNotIn("onclick", dump(messages))
        self.assertNotIn("steal", dump(messages))
        self.assertTrue(any("事件屬性" in w for w in warnings))

    def test_a_javascript_href_in_pasted_html_is_neutralised_not_dropped(self):
        """洗 HTML 時中和而不是整份退件——文字是他要說的話，只有連結該拿掉。"""
        warnings: list[str] = []
        markup = mc.strip_html('<a href="javascript:steal()">看方案</a>', warnings)
        self.assertNotIn("javascript", markup)
        self.assertIn("看方案", markup, "文字要留著，人才知道自己少了什麼")
        self.assertTrue(any("javascript" in w for w in warnings))


class WarningTests(unittest.TestCase):
    """做不到的事要當場列出來。安靜吃掉的代價是發給三千個人之後才發現。"""

    def test_bold_is_reported_not_silently_kept(self):
        messages, warnings = mc.compose("這是 **重點** 請注意")
        self.assertIn("**重點**", messages[0]["text"],
                      "字要原樣留著——我們沒有權力刪掉人家寫的內容")
        self.assertTrue(any("粗體" in w for w in warnings))

    def test_tables_are_reported(self):
        _, warnings = mc.compose("<table><tr><td>甲</td><td>乙</td></tr></table>")
        self.assertTrue(any("表格" in w for w in warnings))

    def test_pasted_html_always_leaves_a_trace(self):
        """自動轉換若無聲無息，人不會知道自己的版面去哪了。"""
        _, warnings = mc.compose("<p>你好</p>")
        self.assertTrue(any("HTML" in w for w in warnings))

    def test_the_same_problem_is_only_reported_once(self):
        """二十條一樣的警告等於沒有警告，人會直接捲過去。"""
        _, warnings = mc.compose("**一** **二** **三** **四**")
        self.assertEqual(sum(1 for w in warnings if "粗體" in w), 1)

    def test_a_carousel_that_could_not_be_merged_says_why(self):
        """安靜退回獨立卡片，人會以為自己省到了額度，其實沒有。"""
        messages, warnings = mc.compose(
            "# 甲\n說明\n[看](https://x.tw/a)\n"
            "---\n"
            "# 乙\n說明\n[看](https://x.tw/b)\n[再看](https://x.tw/c)\n")
        self.assertEqual(len(messages), 2, "併不成就是兩個位置")
        merged = " ".join(warnings)
        self.assertIn("輪播", merged)
        self.assertIn("按鈕數不一樣", merged)

    def test_a_carousel_with_only_some_images_is_reported(self):
        """LINE 會照發，然後每張高度不一樣——不會被拒收的錯誤最難發現。"""
        messages, warnings = mc.compose(
            "# 甲\n說明\n![](https://x.tw/a.jpg)\n[看](https://x.tw/a)\n"
            "---\n"
            "# 乙\n說明\n[看](https://x.tw/b)\n")
        self.assertEqual(messages[0]["template"]["type"], "carousel",
                         "只是版面不齊，不該因此不做輪播")
        self.assertTrue(any("高度不一樣" in w for w in warnings))

    def test_a_second_image_in_one_section_is_reported(self):
        messages, warnings = mc.compose(
            "看看\n![](https://x.tw/a.jpg)\n![](https://x.tw/b.jpg)")
        self.assertNotIn("b.jpg", dump(messages))
        self.assertTrue(any("不只一張圖" in w for w in warnings))

    def test_a_lone_line_with_a_link_degrades_loudly(self):
        """只寫一行字加一個連結是很常見的寫法，不能因此寫不出訊息——但要講。"""
        messages, warnings = mc.compose("新品上市了\n[看方案](https://x.tw/p)")
        self.assertEqual(messages[0]["type"], "text")
        self.assertIn("https://x.tw/p", messages[0]["text"], "連結不能弄丟")
        self.assertTrue(any("圖文框" in w for w in warnings))


class LimitTests(unittest.TestCase):
    def test_more_than_five_messages_is_refused_by_the_layer_below(self):
        """上限與「拆兩次要花兩則額度」的說明都在 line_messages，這裡不重寫一份。"""
        markup = "\n---\n".join(f"第 {i} 件事" for i in range(6))
        with self.assertRaises(lm.MessageError) as caught:
            mc.compose(markup)
        self.assertIn("額度", str(caught.exception))

    def test_an_overlong_card_title_is_refused_not_truncated(self):
        with self.assertRaises(lm.MessageError):
            mc.compose("# " + "標" * 41 + "\n說明\n[看](https://x.tw/p)")

    def test_an_http_image_is_refused(self):
        """http 不會報錯，它會安靜地顯示不出來——那比報錯更難查。"""
        with self.assertRaises(lm.MessageError):
            mc.compose("![](http://x.tw/a.jpg)")


class PreviewTests(unittest.TestCase):
    """預覽跟實際不一致，比沒有預覽更糟：人會照著預覽按下送出。"""

    def test_every_visible_field_of_a_card_appears_in_the_preview(self):
        messages, _ = mc.compose(
            "# 秋季保養\n鞋墊用滿六個月了嗎？\n"
            "![](https://x.tw/a.jpg)\n[看方案](https://x.tw/p)")
        preview = mc.preview_text(messages)
        for expected in ("秋季保養", "鞋墊用滿六個月了嗎？",
                         "https://x.tw/a.jpg", "看方案", "https://x.tw/p"):
            self.assertIn(expected, preview)

    def test_the_notification_line_is_shown_because_it_is_easy_to_forget(self):
        """顧客在點開訊息之前看到的只有 altText。"""
        messages, _ = mc.compose("# 秋季保養\n說明\n[看](https://x.tw/p)")
        self.assertIn("通知列", mc.preview_text(messages))

    def test_every_carousel_card_is_shown_not_just_the_first(self):
        """預覽只顯示第一張，第三張的錯字就會發出去。"""
        messages, _ = mc.compose(
            "# 甲\n說明甲\n[看甲](https://x.tw/a)\n---\n"
            "# 乙\n說明乙\n[看乙](https://x.tw/b)\n---\n"
            "# 丙\n說明丙\n[看丙](https://x.tw/c)")
        preview = mc.preview_text(messages)
        for expected in ("甲", "乙", "丙", "說明丙", "https://x.tw/c", "第 3 張"):
            self.assertIn(expected, preview)

    def test_the_preview_shows_both_halves_of_an_image_message(self):
        messages, _ = mc.compose("新款上市\n![](https://x.tw/a.jpg)")
        preview = mc.preview_text(messages)
        self.assertIn("https://x.tw/a.jpg", preview)
        self.assertIn("新款上市", preview)
        self.assertIn("第 2 則", preview, "兩個 object 要數成兩則，不能看起來像一則")

    def test_quick_replies_are_not_hidden_from_the_preview(self):
        """快速回覆是別的模組掛上去的；預覽漏掉它，人就少確認了一整排按鈕。"""
        messages, _ = mc.compose("您好")
        messages[0]["quickReply"] = {"items": [
            {"type": "action", "action": {"type": "message",
                                          "label": "查訂單", "text": "查訂單"}}]}
        self.assertIn("查訂單", mc.preview_text(messages))


class StripHtmlTests(unittest.TestCase):
    def test_the_tags_that_map_onto_line_are_converted(self):
        warnings: list[str] = []
        markup = mc.strip_html(
            "<h1>公告</h1><p>本週優惠</p><hr>"
            '<img src="https://x.tw/a.jpg" alt="主圖">'
            '<a href="https://x.tw/p">看方案</a>', warnings)
        self.assertIn("# 公告", markup)
        self.assertIn("本週優惠", markup)
        self.assertIn("---", markup)
        self.assertIn("![主圖](https://x.tw/a.jpg)", markup)
        self.assertIn("[看方案](https://x.tw/p)", markup)

    def test_styling_tags_keep_their_words_and_report_the_loss(self):
        warnings: list[str] = []
        markup = mc.strip_html("<p>這是<b>重點</b></p>", warnings)
        self.assertIn("這是重點", markup)
        self.assertTrue(any("粗體" in w for w in warnings))

    def test_a_link_without_text_is_not_given_an_invented_label(self):
        """編出來的按鈕文字會原樣發給顧客——寧可退成純文字網址。"""
        warnings: list[str] = []
        markup = mc.strip_html('<a href="https://x.tw/p"></a>', warnings)
        self.assertNotIn("[", markup)
        self.assertIn("https://x.tw/p", markup)
        self.assertTrue(any("沒有文字" in w for w in warnings))

    def test_unclosed_tags_do_not_swallow_the_words(self):
        """複製只複製到一半是常事；沒關的標籤不能把文字吃掉。

        沒關的 <a> 特別危險：它的內文本來收在暫存區等關閉才落地，
        不收尾的話那段字直接消失，而人只會看到訊息少了一塊、查不出原因。
        """
        markup = mc.strip_html('<p>你好<b>重點<a href="https://x.tw/p">看方案')
        self.assertNotIn("<", markup, "標籤不能原樣漏到訊息裡")
        for expected in ("你好", "重點", "看方案", "https://x.tw/p"):
            self.assertIn(expected, markup)


class EdgeTests(unittest.TestCase):
    def test_empty_input_is_refused(self):
        with self.assertRaises(mc.ComposeError):
            mc.compose("")

    def test_whitespace_only_input_is_refused(self):
        with self.assertRaises(mc.ComposeError):
            mc.compose("   \n\n\t  ")

    def test_a_lone_divider_is_refused(self):
        with self.assertRaises(mc.ComposeError) as caught:
            mc.compose("---")
        self.assertIn("分隔線", str(caught.exception))

    def test_empty_sections_between_dividers_are_dropped(self):
        messages, _ = mc.compose("甲\n---\n\n---\n乙")
        self.assertEqual([m["text"] for m in messages], ["甲", "乙"])

    def test_a_non_string_is_refused(self):
        with self.assertRaises(mc.ComposeError):
            mc.compose(None)

    def test_blank_lines_inside_a_section_do_not_explode_into_gaps(self):
        messages, _ = mc.compose("第一段\n\n\n\n第二段")
        self.assertEqual(messages[0]["text"], "第一段\n\n第二段")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
