"""Customer-declared family care must not become an institutional lead."""
from __future__ import annotations

from types import SimpleNamespace
import unittest

from app import admin
from app.chat_core import ChatCore
from app.line_menu import detect_for, response


UT = SimpleNamespace(id=21, slug="uttec", relevance_threshold=0.5,
                     extra_high_risk_keywords=[])
FIT = SimpleNamespace(id=9, slug="fit-notes", relevance_threshold=0.5,
                      extra_high_risk_keywords=[])
FAMILY_HISTORY = [
    {"role": "user", "content": "我想幫媽媽了解外出安全"},
    {"role": "assistant", "content": "我先陪您看照顧家人的外出安全。"},
    {"role": "user", "content": "外出安全"},
    {"role": "assistant", "content": "外出安全通常包含團體外出、長輩自行離開與提醒通知。"},
]
INSTITUTION_HISTORY = [
    {"role": "user", "content": "我們是日照中心，想了解外出安全導入"},
    {"role": "assistant", "content": "日照導入會一起看外出安全與設備管理。"},
]


class FamilyAllContextTests(unittest.TestCase):
    def test_new_family_answers_connect_to_reporting_categories(self):
        self.assertEqual(admin._KIND_CATEGORY["family_outdoor_all"], "照護、緊急與醫療")
        self.assertEqual(admin._KIND_CATEGORY["family_quote_ready"], "方案、價格與購買")

    def test_family_all_outdoor_questions_get_family_answer(self):
        kind = detect_for(UT, "都有", FAMILY_HISTORY)
        self.assertEqual(kind, "family_outdoor_all")
        text, buttons = response(kind, tenant=UT)
        self.assertIn("家人", text)
        self.assertIn("外出安全", text)
        self.assertNotIn("機構", text)
        self.assertNotIn("導入與報價", text)
        for button in buttons:
            with self.subTest(button=button):
                button_kind = detect_for(UT, button, FAMILY_HISTORY)
                self.assertIsNotNone(button_kind)
                self.assertTrue(response(button_kind, tenant=UT)[0])

    def test_family_quote_stays_in_family_service(self):
        for word in ("方案", "報價"):
            with self.subTest(word=word):
                kind = detect_for(UT, word, FAMILY_HISTORY)
                self.assertEqual(kind, "family_quote_ready")
                text, buttons = response(kind, tenant=UT)
                self.assertIn("家庭", text)
                self.assertIn("電話或 Email", text)
                self.assertNotIn("機構導入", text)
                self.assertIn("聯絡客服人員", buttons)

    def test_real_institution_and_other_brand_do_not_get_family_ut_reply(self):
        self.assertEqual(detect_for(UT, "報價", INSTITUTION_HISTORY), "institution_service_ready")
        self.assertEqual(detect_for(UT, "都有", INSTITUTION_HISTORY), "institution_service_ready")
        self.assertIsNone(detect_for(FIT, "都有", FAMILY_HISTORY))


class FamilyAllCoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_channel_exit_keeps_family_context(self):
        class NoSearch:
            async def search(self, *_args, **_kwargs):
                raise AssertionError("FAMILY_ALL_SHOULD_STAY_LOCAL")

        reply = await ChatCore(NoSearch()).handle("都有", UT, history=FAMILY_HISTORY)
        self.assertEqual(reply.model_used, "local-menu")
        self.assertIn("家人", reply.text)
        self.assertNotIn("導入與報價", reply.text)


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
