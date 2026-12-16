import pathlib
import sys
import types
import unittest

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.brand_profiles import UT_FORBIDDEN_IN_FIT_NOTES
from app.line_menu import detect, response
from app.smalltalk import reply_text


FIT = types.SimpleNamespace(slug="fit-notes", name="Fit-Notes")
UT = types.SimpleNamespace(slug="uttec", name="AI智慧定位鞋墊｜尋易")


class FitNotesBrandProfileTests(unittest.TestCase):
    def assert_no_ut_copy(self, text: str):
        for forbidden in UT_FORBIDDEN_IN_FIT_NOTES:
            self.assertNotIn(forbidden, text)

    def test_fit_notes_product_menu_uses_fit_notes_copy(self):
        self.assertEqual(detect("產品"), "product")
        text, options = response("product", tenant=FIT)
        self.assertIn("Fit-Notes", text)
        self.assertIn("保養", text)
        self.assertIn("健康保健", text)
        self.assertEqual(options, ["產品特色", "購物須知", "聯絡客服人員"])
        self.assert_no_ut_copy(text)

    def test_fit_notes_main_menu_buttons_have_routes(self):
        text, options = response("main_menu", tenant=FIT)
        self.assertIn("Fit-Notes", text)
        self.assert_no_ut_copy(text)
        self.assertIn("查詢訂單", options)
        missing = [label for label in options if detect(label) is None]
        self.assertEqual(missing, [])

    def test_fit_notes_commerce_starters_do_not_leak_ut_copy(self):
        for kind in ("commerce", "order_lookup", "payment", "shipping", "return_policy", "app_download"):
            text, options = response(kind, tenant=FIT)
            with self.subTest(kind=kind):
                self.assertIn("Fit-Notes", text)
                self.assert_no_ut_copy(text)
                for label in options:
                    self.assertIsNotNone(detect(label), label)

    def test_fit_notes_order_lookup_is_safe_intake_not_fake_lookup(self):
        for phrase in ("查詢訂單", "我的訂單到哪了", "order status"):
            with self.subTest(phrase=phrase):
                self.assertEqual(detect(phrase), "order_lookup")
        text, options = response("order_lookup", tenant=FIT)
        self.assertIn("訂單編號", text)
        self.assertIn("Email 或電話", text)
        self.assertIn("客服", text)
        self.assertNotIn("已查到", text)
        self.assertIn("聯絡客服人員", options)

    def test_fit_notes_smalltalk_intro_is_branded(self):
        for kind in ("greeting", "about_bot", "sleep", "weather", "availability"):
            text = reply_text(kind, "zh-TW", tenant=FIT)
            with self.subTest(kind=kind):
                self.assertIn("Fit-Notes", text)
                self.assert_no_ut_copy(text)

    def test_ut_default_copy_remains_xunyi(self):
        product, _ = response("product", tenant=UT)
        self.assertIn("尋易", product)
        self.assertIn("定位鞋墊", product)
        greeting = reply_text("about_bot", "zh-TW", tenant=UT)
        self.assertIn("尋易", greeting)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
