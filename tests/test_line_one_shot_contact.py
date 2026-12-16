import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.handoff_flow import advance, contact_summary, offer
from app.tenants import Tenant


class LineOneShotContactTests(unittest.TestCase):
    def _open(self):
        return advance(offer("user_request").state, "聯絡客服人員")

    def test_phone_and_need_reach_consent_in_one_message(self):
        opened = self._open()
        result = advance(opened.state, "0912-345-678，想了解定位鞋墊家庭方案")
        self.assertEqual(result.state["step"], "consent")
        self.assertIn("0912-345-678", result.text)
        self.assertIn("定位鞋墊家庭方案", result.text)
        self.assertFalse(result.complete)

    def test_long_customer_phone_and_need_reach_consent(self):
        result = advance(self._open().state, "090000000065 問照護問題")
        self.assertEqual(result.state["step"], "consent")
        self.assertIn("090000000065", result.text)
        self.assertIn("問照護問題", result.text)

    def test_email_and_need_reach_consent_in_one_message(self):
        result = advance(self._open().state, "service@example.com 需求：APP 無法登入")
        self.assertEqual(result.state["step"], "consent")
        self.assertEqual(result.state["email"], "service@example.com")

    def test_missing_need_only_asks_for_missing_need(self):
        result = advance(self._open().state, "service@example.com")
        self.assertEqual(result.state["step"], "contact_bundle")
        self.assertIn("想被協助的事", result.text)

    def test_missing_contact_is_denied(self):
        result = advance(self._open().state, "想了解公司合作方案")
        self.assertEqual(result.state["step"], "contact_bundle")
        self.assertIn("電話或 Email", result.text)

    def test_sensitive_data_is_rejected(self):
        result = advance(self._open().state, "0912345678 密碼 abc123 想問產品")
        self.assertEqual(result.state["step"], "contact_bundle")
        self.assertIn("不要傳密碼", result.text)
        self.assertFalse(result.store_user_text)

    def test_natural_secret_phrases_are_rejected(self):
        for text in (
            "0912345678 我的密碼是 abc123，想問登入",
            "service@example.com 驗證碼是 123456，無法登入",
            "0912345678 卡號是 4111 1111 1111 1111，付款失敗",
            "service@example.com 身分證字號是 A123456789，想問補助",
        ):
            result = advance(self._open().state, text)
            self.assertFalse(result.store_user_text, text)
            self.assertEqual(result.state["step"], "contact_bundle", text)

    def test_sensitive_topic_without_secret_is_allowed(self):
        for text in (
            "0912345678 信用卡付款失敗", "buyer@corp.com 忘記密碼無法登入",
            "service@example.com password reset please",
            "service@example.com password incorrect, cannot login",
        ):
            result = advance(self._open().state, text)
            self.assertEqual(result.state["step"], "consent", text)

    def test_english_explicit_password_value_is_rejected(self):
        for text in (
            "service@example.com password is abc123, cannot login",
            "service@example.com password=abc123, cannot login",
        ):
            result = advance(self._open().state, text)
            self.assertFalse(result.store_user_text, text)

    def test_need_is_kept_when_contact_arrives_next_turn(self):
        first = advance(self._open().state, "想了解日照中心導入方案")
        second = advance(first.state, "service@example.com")
        self.assertEqual(second.state["step"], "consent")
        self.assertIn("日照中心導入方案", second.state["issue"])

    def test_category_is_inferred_and_both_contacts_are_summarized(self):
        result = advance(self._open().state, "0912345678 buyer@corp.com，想詢問100雙採購報價")
        self.assertEqual(result.state["category"], "方案報價")
        summary = contact_summary(result.state)
        self.assertIn("0912345678", summary)
        self.assertIn("buyer@corp.com", summary)

    def test_explicit_consent_completes_and_summary_has_no_required_name(self):
        pending = advance(self._open().state, "0912345678 想了解企業採購")
        done = advance(pending.state, "同意並送出")
        self.assertTrue(done.complete)
        summary = contact_summary(done.state)
        self.assertIn("姓名：未提供", summary)
        self.assertIn("想了解企業採購", summary)

    def test_cancel_never_completes(self):
        result = advance(self._open().state, "取消留言")
        self.assertTrue(result.cancelled)
        self.assertFalse(result.complete)

    def test_sixty_varied_contact_scenarios(self):
        needs = [
            "想了解家庭定位鞋墊方案", "APP 無法登入", "詢問機構導入方式",
            "想確認鞋墊尺寸", "需要企業採購報價", "定位器要安裝在哪裡",
        ]
        passed = 0
        for index in range(60):
            contact = (f"09{index % 10}2-34{index % 10}-67{index % 10}"
                       if index % 2 == 0 else f"user{index}@example.com")
            pending = advance(self._open().state, f"{contact}，{needs[index % len(needs)]}")
            self.assertEqual(pending.state["step"], "consent", index)
            self.assertIn("同意並送出", pending.options, index)
            done = advance(pending.state, "同意並送出")
            self.assertTrue(done.complete, index)
            self.assertIn(needs[index % len(needs)], contact_summary(done.state), index)
            passed += 1
        self.assertEqual(passed, 60)


class LineHandoffPersistenceTests(unittest.IsolatedAsyncioTestCase):
    class FakeStore:
        def __init__(self, flow):
            self.flow = flow
            self.saved = []
            self.created = []
            self.appended = []

        async def get_or_create_conversation(self, *_):
            return {"id": 7, "status": "bot", "preferred_lang": "zh-TW"}

        async def get_handoff_flow(self, _): return self.flow
        async def set_handoff_flow(self, _, state): self.flow = state
        async def save_message(self, *args, **kwargs): self.saved.append((args, kwargs))
        async def create_handoff(self, *args, **kwargs): self.created.append((args, kwargs))
        async def append_handoff_contact(self, *args): self.appended.append(args); return True

    async def test_consent_creates_ticket_and_appends_contact_summary(self):
        from app.channels import line_channel
        flow = advance(self._open_state(), "0912345678 想了解日照導入").state
        store = self.FakeStore(flow)
        app = SimpleNamespace(state=SimpleNamespace(store=store, core=None))
        event = {"source": {"userId": "U1"}, "message": {"text": "同意並送出"}, "replyToken": "R1"}
        tenant = Tenant(id=21, slug="uttec", name="UTTEC 有創科技")
        with patch.object(line_channel, "reply", new=AsyncMock(return_value=None)):
            await line_channel._handle_event(app, event, tenant, "token")
        self.assertEqual(len(store.created), 1)
        self.assertEqual(len(store.appended), 1)
        self.assertIn("日照導入", store.appended[0][1])

    async def test_actual_secret_is_not_saved_as_user_message(self):
        from app.channels import line_channel
        store = self.FakeStore({"step": "contact_bundle", "reason": "user_request"})
        app = SimpleNamespace(state=SimpleNamespace(store=store, core=None))
        event = {"source": {"userId": "U1"}, "message": {"text": "0912345678 密碼=abc123 想問登入"}, "replyToken": "R1"}
        tenant = Tenant(id=21, slug="uttec", name="UTTEC 有創科技")
        with patch.object(line_channel, "reply", new=AsyncMock(return_value=None)):
            await line_channel._handle_event(app, event, tenant, "token")
        user_contents = [args[2] for args, _ in store.saved if len(args) > 2 and args[1] == "user"]
        self.assertEqual(user_contents, [])
        self.assertFalse(any("abc123" in str(item) for item in store.saved))

    @staticmethod
    def _open_state():
        return advance(offer("user_request").state, "聯絡客服人員").state


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
