import pathlib
import sys
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.chat_core import (
    CORPORATE_SERVICE_REDIRECTS_ZH_TW,
    ChatCore,
    corporate_service_redirect,
    safe_casual_fallback,
)
from app.handoff_flow import advance, offer
from app.line_menu import VOICE_LIKE_VARIANTS, detect, detect_contextual, response


ROBOTIC_TERMS = (
    "抓您的語氣",
    "再多說一點，我就能跟上",
    "流程已結束",
    "標準問法",
    "罐頭答案",
    "對到尋易服務",
    "猜系統想聽什麼",
    "客服模式",
    "陪聊模式",
    "請先告訴我機構類型、大約人數，以及想改善的問題",
)


class RealFeelExperienceMapTests(unittest.IsolatedAsyncioTestCase):
    def test_thirty_three_front_door_questions_have_clear_warm_routes(self):
        cases = [
            ("產品", "product"),
            ("商品", "product"),
            ("我像知道你們的商品", "product"),
            ("請介紹一下公司", "company"),
            ("怎安裝", "install_clarify"),
            ("哪邊安裝", "install_clarify"),
            ("APP去哪下載", "app_download"),
            ("iPhone下載", "app_download"),
            ("安著可以用嗎", "android_help"),
            ("方案", "plan_discovery"),
            ("想知道你們的方案", "plan_discovery"),
            ("可以報價嗎", "quote"),
            ("醫療／長照機構", "partner_institution"),
            ("日照模組", "daycare_module"),
            ("外出安全", "daycare_outdoor"),
            ("物流定位", "logistics_module"),
            ("倉儲定位可以嗎", "logistics_detail"),
            ("藥局可以合作嗎", "partner_retail_detail"),
            ("代理商合作", "partner_agent_detail"),
            ("家屬", "care_fit"),
            ("家裡有失智症可以用嗎", "care_fit"),
            ("老人家走失怎麼辦", "wandering_emergency"),
            ("可以看軌跡嗎", "activity_history"),
            ("定位準確嗎", "accuracy"),
            ("弄濕怎麼辦", "water_resistance"),
            ("可以水洗嗎", "water_resistance"),
            ("尺寸有哪些", "spec"),
            ("定位器跟鞋墊一樣嗎", "tracker_vs_insole"),
            ("可以偷偷放別人鞋子嗎", "privacy_consent"),
            ("這是醫療器材嗎", "medical_device"),
            ("圖片給你看", "image_notice"),
            ("付款方式有哪些", "commerce"),
            ("多久會到貨", "commerce"),
        ]
        self.assertGreaterEqual(len(cases), 30)
        for question, expected in cases:
            with self.subTest(question=question):
                kind = detect(question)
                self.assertEqual(kind, expected)
                text, options = response(kind)
                self.assertTrue(text)
                self.assertLessEqual(len(text), 300, text)
                self.assertFalse(any(term in text for term in ROBOTIC_TERMS), text)
                if options:
                    self.assertLessEqual(len(options), 4)

    def test_high_intent_institution_path_summarizes_then_stops_interrogating(self):
        history = [
            {"role": "user", "content": "醫療／長照機構"},
            {"role": "assistant", "content": response("partner_institution")[0]},
            {"role": "user", "content": "外出安全"},
            {"role": "assistant", "content": response("daycare_outdoor")[0]},
        ]
        kind = detect_contextual("都有", history)
        self.assertEqual(kind, "institution_service_ready")
        text, options = response(kind)
        self.assertIn("外出安全", text)
        self.assertIn("導入與報價", text)
        self.assertNotIn("您是醫療", text)
        self.assertNotIn("請問您是", text)
        self.assertIn("電話或 Email", text)
        self.assertIn("需求", text)
        self.assertIn("聯絡客服人員", options)
        self.assertNotIn("大約人數", text)
        self.assertNotIn("機構類型", text)

    def test_handoff_form_feels_like_two_warm_fields_not_a_cold_questionnaire(self):
        """留言流程要像「留兩格就好」，不要像填表。

        2026-09-09 改：顧客自己說要找人時，`offer()` 直接進留言流程，
        不再先出一頁「你確定嗎」。所以這裡不必再送一次「聯絡客服人員」——
        **而且不能再送**：那句話是他來的理由，不是他的需求，
        再送一次會被當成答案存進工單（見 `app/handoff_flow.py` 的同日註記）。
        """
        started = offer("user_request")
        self.assertIn("電話或 Email", started.text)
        self.assertIn("想被協助的事", started.text, "要說清楚只有兩格")
        self.assertNotIn("姓名", started.text, "第一句就問稱呼會像填表")
        self.assertNotIn("方便聯絡時間", started.text)

        # 少一格的時候，補問那一句仍要維持「兩個小格子」的口吻。
        missing = advance(started.state, "09333726474")
        self.assertIn("兩個小格子", missing.text)
        self.assertIn("有空再補", missing.text, "選填要講明是選填")

        pending = advance(started.state, "09333726474 規劃日照外出安全導入")
        self.assertEqual(pending.state["step"], "consent")
        self.assertIn("日照外出安全導入", pending.text)
        self.assertIn("您不用重新說一次", pending.text)

    def test_extra_one_or_two_caring_turns_are_allowed_but_then_redirect_to_service(self):
        first = safe_casual_fallback("我很累想睡覺了")
        second = safe_casual_fallback("你在思考嗎")
        redirect = corporate_service_redirect("zh-TW", 2)
        self.assertTrue(first)
        self.assertTrue(second)
        self.assertIn("我是尋易客服小幫手", redirect)
        self.assertTrue(any(topic in redirect for topic in ("尋易", "鞋墊", "App", "照護", "機構", "物流", "方案", "產品", "公司", "服務")), redirect)
        self.assertNotIn("真人", redirect)

    async def test_core_does_not_turn_casual_comfort_into_premature_handoff(self):
        class NoSearch:
            async def search(self, *_args, **_kwargs):
                return []

        tenant = SimpleNamespace(
            id=21,
            categories=[],
            relevance_threshold=0.5,
            settings={},
            extra_high_risk_keywords=[],
            extra_handoff_keywords=[],
        )
        core = ChatCore(NoSearch())
        reply = await core.handle("我很累想睡覺了", tenant, casual_streak=0)
        self.assertFalse(reply.handoff)
        self.assertIn(reply.model_used, {"smalltalk", "chitchat", "playful-local"})

    def test_redirect_copy_pool_is_large_human_and_not_repetitive(self):
        self.assertEqual(len(CORPORATE_SERVICE_REDIRECTS_ZH_TW), 50)
        sample = [corporate_service_redirect("zh-TW", 2) for _ in range(12)]
        self.assertEqual(len(sample), len(set(sample)))
        for text in sample:
            self.assertTrue(text.startswith("我是尋易客服小幫手"), text)
            self.assertTrue(any(term in text for term in ("公司", "尋易", "服務")), text)
            self.assertLessEqual(len(text), 220)
            self.assertNotIn("陪您聊了兩輪", text)
            self.assertNotIn("流程", text)

    def test_care_industry_questions_are_precise_not_questionnaire_like(self):
        care_kinds = [
            "family_plan",
            "care_fit",
            "family_wandering",
            "care_plan",
            "care_eligible",
            "daycare_module",
            "institution_detail",
            "quote_institution",
            "care_professional",
            "medical_professional",
        ]
        banned = (
            "請先告訴我機構類型、大約人數",
            "服務單位類型、個案數與主要需求",
            "居住縣市，以及目前是否具有長照資格",
            "服務人數、場域、外出流程與管理權限",
        )
        for kind in care_kinds:
            with self.subTest(kind=kind):
                text, _options = response(kind)
                self.assertLessEqual(len(text), 300)
                self.assertTrue("請問" in text or "電話或 Email" in text, text)
                self.assertLessEqual(text.count("請問"), 1, text)
                self.assertFalse(any(term in text for term in banned), text)

    def test_care_industry_next_stage_modular_goal_is_recorded(self):
        doc = (ROOT / "docs" / "CUSTOMER-SERVICE-LOGIC-MAP.md").read_text(encoding="utf-8")
        self.assertIn("多業態客服底座預備規格", doc)
        self.assertIn("多國別多語言", doc)
        self.assertIn("industry_type=care", doc)
        self.assertIn("照護產業滿分前檢查清單", doc)

    def test_voice_like_business_answers_have_safe_variants(self):
        required = {
            "product": ("AI 智慧定位鞋墊", "Ultra Tag"),
            "family_plan": ("家庭照護", "請問"),
            "care_fit": ("安心", "固定穿"),
            "daycare_module": ("日照", "電話或 Email"),
            "institution_detail": ("日照／長照", "電話或 Email"),
            "institution_service_ready": ("外出安全", "電話或 Email"),
            "quote": ("報價", "不亂猜"),
            "care_plan": ("長照 3.0", "並非每位使用者都能免費取得"),
        }
        for kind, markers in required.items():
            with self.subTest(kind=kind):
                variants = VOICE_LIKE_VARIANTS[kind]
                self.assertGreaterEqual(len(variants), 3)
                self.assertEqual(len(variants), len(set(variants)))
                for text in variants:
                    self.assertLessEqual(len(text), 350)
                    self.assertLessEqual(text.count("請問"), 1, text)
                    for marker in markers:
                        self.assertIn(marker, text)

    def test_voice_like_business_response_rotates_without_option_drift(self):
        first_text, first_options = response("daycare_module")
        second_text, second_options = response("daycare_module")
        third_text, third_options = response("daycare_module")
        self.assertNotEqual(first_text, second_text)
        self.assertNotEqual(second_text, third_text)
        self.assertEqual(first_options, second_options)
        self.assertEqual(second_options, third_options)
        self.assertIn("聯絡客服人員", first_options)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
