import pathlib
import sys
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.chat_core import ChatCore
from app.line_menu import VOICE_LIKE_VARIANTS, detect, detect_contextual, response


class ContextualMenuRoutingTests(unittest.TestCase):
    def test_recent_topic_resolves_short_followups(self):
        cases = [
            ("蘋果的咧", "我要下載 Ultra Tag App", "app_download"),
            ("安卓的咧", "APP 下載連結", "app_download"),
            ("那怎麼裝", "我想買定位鞋墊", "usage"),
            ("買來然後勒", "請介紹產品", "usage"),
            ("哪個適合", "想了解家庭照護方案", "plan_discovery"),
            ("那怎麼裝", "定位器依設備版本安裝", "tracker_install"),
            ("那怎麼裝", "公司想做貨物定位", "logistics_detail"),
        ]
        for followup, previous, expected in cases:
            history = [{"role": "user", "content": previous}]
            self.assertEqual(detect_contextual(followup, history), expected, followup)
            text, _ = response(expected)
            self.assertTrue(text)

    def test_context_does_not_guess_without_matching_topic(self):
        self.assertIsNone(detect_contextual("蘋果的咧", [{"role": "user", "content": "我要查訂單"}]))
        self.assertIsNone(detect_contextual("那怎麼裝", [{"role": "user", "content": "今天天氣"}]))
        self.assertIsNone(detect_contextual("都有", [{"role": "user", "content": "我肚子餓"}]))

    def test_continue_bot_control_button_does_not_become_lead_route(self):
        history = [
            {"role": "user", "content": "你們的商品賣得如何"},
            {"role": "assistant", "content": "目前詢問度不錯，常見關心長輩外出安全、日照／機構導入與方案評估。"},
        ]
        self.assertIsNone(detect_contextual("繼續問智能客服", history))
        text, options = response("bot_continue")
        self.assertIn("智能客服", text)
        self.assertIn("定位鞋墊", options)

    def test_institution_outdoor_quote_context_routes_short_answers(self):
        history = [
            {"role": "user", "content": "醫療／長照機構"},
            {"role": "assistant", "content": "收到，您偏醫療／長照機構合作。"},
            {"role": "user", "content": "外出安全"},
            {"role": "assistant", "content": "外出安全通常包含團體外出、長輩自行離開、出入口提醒與通知對象。"},
        ]
        for followup in ("都有", "外出管理", "報價"):
            with self.subTest(followup=followup):
                kind = detect_contextual(followup, history)
                self.assertEqual(kind, "institution_service_ready")
                text, options = response(kind)
                self.assertIn("外出安全", text)
                self.assertIn("導入與報價", text)
                self.assertIn("電話或 Email", text)
                self.assertNotIn("您是醫療", text)
                self.assertIn("聯絡客服人員", options)

    def test_outdoor_prompt_alone_routes_declared_short_answers(self):
        history = [
            {"role": "user", "content": "外出安全"},
            {"role": "assistant", "content": "外出安全通常包含團體外出、長輩自行離開、出入口提醒與通知對象。若您回「都有」或想問外出管理，我會直接幫您整理成導入／報價需求。"},
        ]
        for followup in ("都有", "都可以", "全部都要", "外出管理"):
            with self.subTest(followup=followup):
                self.assertEqual(detect_contextual(followup, history), "institution_service_ready")
        # 「報價」有自己的明確題目；未說機構時不能憑我方列舉倒推身分。
        self.assertIsNone(detect_contextual("報價", history))
        self.assertEqual(detect("報價"), "quote")

    def test_repeated_explicit_outdoor_topic_is_not_mistaken_for_all(self):
        """媽媽的外出安全 ≠ 醫療機構導入；明確主題不能被模糊承接搶位。"""
        history = [
            {"role": "user", "content": "我想幫媽媽了解外出安全"},
            {"role": "assistant", "content": "若媽媽去日照中心，可評估場域提醒。"},
        ]
        self.assertIsNone(detect_contextual("外出安全", history))
        self.assertEqual(detect("外出安全"), "daycare_outdoor")

    def test_outdoor_followup_does_not_assign_the_customers_role(self):
        """「都有」可承接外出安全，但不能替家庭顧客宣稱是醫療機構。"""
        history = [
            {"role": "user", "content": "我想幫媽媽了解外出安全"},
            {"role": "assistant", "content": "也有日照／長照機構方案；您最關心哪一項？"},
            {"role": "user", "content": "外出安全"},
            {"role": "assistant", "content": "團體外出與自行離開都能討論；若都有，我會幫您整理。"},
        ]
        kind = detect_contextual("都有", history)
        self.assertEqual(kind, "institution_service_ready")
        all_texts = [response(kind)[0], *VOICE_LIKE_VARIANTS[kind]]
        for text in all_texts:
            with self.subTest(text=text[:30]):
                self.assertIn("外出安全", text)
                self.assertNotIn("您是醫療", text)
                self.assertNotIn("您是在看機構", text)
                self.assertNotIn("機構照護加", text)


class ContextualChatCoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_family_outdoor_chain_keeps_the_declared_topic_and_role(self):
        """公開站重現：媽媽→外出安全→都有；第二句不能變機構客戶。"""
        class NoSearch:
            async def search(self, *_args, **_kwargs):
                raise AssertionError("FAMILY_OUTDOOR_CHAIN_MUST_STAY_LOCAL")

        tenant = SimpleNamespace(id=21, relevance_threshold=0.5,
                                 extra_high_risk_keywords=[])
        core = ChatCore(NoSearch())
        history = [
            {"role": "user", "content": "我想幫媽媽了解外出安全"},
            {"role": "assistant", "content": "若媽媽去日照中心，也可評估外出提醒。"},
        ]
        topic = await core.handle("外出安全", tenant, history=history)
        self.assertEqual(topic.model_used, "local-menu")
        self.assertIn("外出安全", topic.text)
        self.assertNotIn("您是醫療", topic.text)
        self.assertNotIn("請留下電話", topic.text)

        history += [
            {"role": "user", "content": "外出安全"},
            {"role": "assistant", "content": topic.text},
        ]
        all_options = await core.handle("都有", tenant, history=history)
        self.assertIn("外出安全", all_options.text)
        self.assertNotIn("您是醫療", all_options.text)
        self.assertNotIn("您是在看機構", all_options.text)

    async def test_context_precedes_generic_short_route(self):
        class NoSearch:
            async def search(self, *_args, **_kwargs):
                raise AssertionError("CONTEXT_ROUTE_CALLED_RETRIEVER")
        tenant = SimpleNamespace(id=21, relevance_threshold=0.5, extra_high_risk_keywords=[])
        cases = [
            ("我想買定位鞋墊", "4 步驟"),
            ("定位器依設備版本安裝", "設備版本"),
            ("我們公司想做貨物定位", "倉儲／物流"),
        ]
        core = ChatCore(NoSearch())
        for previous, marker in cases:
            reply = await core.handle("那怎麼裝", tenant, history=[{"role": "user", "content": previous}])
            self.assertEqual(reply.model_used, "local-menu", previous)
            self.assertIn(marker, reply.text, previous)

    async def test_contextual_route_preserves_buttons_for_line_and_web(self):
        class NoSearch:
            async def search(self, *_args, **_kwargs):
                raise AssertionError("CONTEXT_ROUTE_CALLED_RETRIEVER")
        tenant = SimpleNamespace(id=21, relevance_threshold=0.5, extra_high_risk_keywords=[])
        history = [
            {"role": "user", "content": "醫療／長照機構"},
            {"role": "assistant", "content": "收到，您偏醫療／長照機構合作。"},
            {"role": "user", "content": "外出安全"},
            {"role": "assistant", "content": "外出安全通常包含團體外出、長輩自行離開、出入口提醒與通知對象。"},
        ]
        reply = await ChatCore(NoSearch()).handle("都有", tenant, history=history)
        self.assertEqual(reply.model_used, "local-menu")
        self.assertIn("導入與報價", reply.text)
        self.assertIn("聯絡客服人員", reply.options)
        self.assertIn("日照照護模組", reply.options)

    async def test_medical_device_boundary_routes_to_handoff_without_search(self):
        class NoSearch:
            async def search(self, *_args, **_kwargs):
                raise AssertionError("MEDICAL_DEVICE_ROUTE_MUST_NOT_SEARCH")
        tenant = SimpleNamespace(id=21, relevance_threshold=0.5, extra_high_risk_keywords=[])
        reply = await ChatCore(NoSearch()).handle("這是醫療器材嗎？", tenant)
        self.assertTrue(reply.handoff)
        self.assertEqual(reply.handoff_reason, "medical_device")
        self.assertEqual(reply.model_used, "local-menu")
        self.assertIn("醫療器材", reply.text)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
