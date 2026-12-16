import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.conversation_state import derive_conversation_state
from app.line_menu import detect_contextual, response


class ConversationStateTests(unittest.TestCase):
    def test_institution_followup_becomes_handoff_ready_without_db_state(self):
        history = [
            {"role": "user", "content": "我們是日照中心，想看外出安全"},
            {"role": "assistant", "content": "外出安全通常包含團體外出、長輩自行離開、出入口提醒與通知對象。"},
        ]

        state = derive_conversation_state("都有，想報價", history)

        self.assertEqual(state.role_guess, "institution")
        self.assertIn(state.intent_guess, {"quote", "implementation", "outdoor_safety"})
        self.assertEqual(state.lead_stage, "handoff_ready")
        self.assertGreaterEqual(state.handoff_readiness, 4)
        self.assertEqual(state.suggested_route, "institution_service_ready")
        self.assertEqual(detect_contextual("都有，想報價", history), "institution_service_ready")

    def test_pure_smalltalk_does_not_become_service_lead(self):
        history = [
            {"role": "user", "content": "我今天好累"},
            {"role": "assistant", "content": "辛苦了，先慢慢來。"},
        ]

        state = derive_conversation_state("你覺得我該睡覺嗎", history)

        self.assertEqual(state.role_guess, "unknown")
        self.assertEqual(state.intent_guess, "unknown")
        self.assertEqual(state.lead_stage, "browse")
        self.assertEqual(state.handoff_readiness, 0)
        self.assertIsNone(state.suggested_route)
        self.assertIsNone(detect_contextual("你覺得我該睡覺嗎", history))

    def test_bot_examples_do_not_become_the_customers_identity(self):
        """選單列舉「日照機構」不是顧客自稱機構，不能偷升級身分。"""
        history = [
            {"role": "user", "content": "我想替家人看看外出安全"},
            {"role": "assistant", "content": "家庭使用、日照中心與醫療／長照機構都能評估；您最關心哪項？"},
        ]
        state = derive_conversation_state("都有", history)
        self.assertEqual(state.role_guess, "family")
        self.assertNotEqual(state.suggested_route, "institution_service_ready")

        only_bot_named_institution = derive_conversation_state(
            "都有", [
                {"role": "user", "content": "請介紹產品"},
                {"role": "assistant", "content": "也有日照中心、長照機構的導入方案。"},
            ])
        self.assertEqual(only_bot_named_institution.role_guess, "unknown")
        self.assertNotEqual(only_bot_named_institution.suggested_route,
                            "institution_service_ready")

    def test_logistics_and_partner_context_stay_in_their_own_routes(self):
        logistics = derive_conversation_state(
            "想導入報價",
            [{"role": "user", "content": "我們倉儲想追蹤籠車和貨物"}],
        )
        partner = derive_conversation_state(
            "可以合作報價嗎",
            [{"role": "user", "content": "我是輔具通路，想了解代理"}],
        )

        self.assertEqual(logistics.role_guess, "logistics")
        self.assertEqual(logistics.suggested_route, "logistics_detail")
        self.assertEqual(partner.role_guess, "partner")
        self.assertEqual(partner.suggested_route, "partner_agent_detail")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
