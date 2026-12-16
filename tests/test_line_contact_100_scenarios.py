import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.channels.line_channel import LINE_WAITING_AGENT_STEP, _is_support_command
from app.handoff_flow import with_started_at as _with_started_at  # noqa: E402
from app.tenants import Tenant
from app.handoff_flow import PHONE_RE, advance, contact_summary, offer


class LineContactHundredScenarioPlan(unittest.TestCase):
    """100+ 場景測試計劃：把 團隊 的 LINE 留言痛點固定成可回歸測試。"""

    def _open(self):
        """把流程開到「正在收聯絡方式」那一關。

        2026-09-09 起 `user_request`／`contact_start` 跳過 confirm，`offer()` 直接
        回 `contact_bundle`，所以這裡不再需要模擬顧客按「確認聯絡客服」。

        原本多的那一步不是無害的：`advance({step: contact_bundle}, "確認聯絡客服")`
        會把那句話當成**需求文字**吃進去，整個狀態機偏移一格，
        於是 15 個情境全部停在 contact_bundle 而不是 consent——
        **紅得對，但原因是 helper 模擬了一個已經不存在的步驟。**
        """
        return offer("user_request")

    def test_001_to_012_support_entry_phrases_start_support_path(self):
        phrases = [
            "👩‍💼 聯絡客服", "聯絡客服", "聯絡客服人員", "人工客服",
            "轉人工", "轉人工客服", "請轉人工", "請轉人工客服",
            "確認聯絡客服", "  👩‍💼   聯絡客服  ", "轉人工客服！", "請轉人工客服。",
        ]
        for index, phrase in enumerate(phrases, 1):
            with self.subTest(index=index, phrase=phrase):
                self.assertTrue(_is_support_command(phrase))

    def test_013_to_072_one_message_contact_and_need_reaches_consent(self):
        needs = [
            "想了解定位鞋墊家庭方案", "問照護問題", "家裡長輩容易走失想了解",
            "想問日照中心導入", "要詢問物流定位方案", "APP 不知道怎麼下載",
            "鞋墊怎麼安裝", "想知道尺寸怎麼選", "想了解補助申請",
            "機構想大量採購", "需要企業報價", "想問保固維修",
        ]
        contacts = [
            "0912-345-678", "0912345678", "090000000065", "+886 912 345 678",
            "02-2345-6789", "service@example.com", "buyer@corp.com",
            "care.manager@uttec.example", "0988 765 432", "07-1234-5678",
        ]
        cases = [
            f"{contacts[index % len(contacts)]}，{needs[index % len(needs)]}"
            for index in range(60)
        ]
        for index, text in enumerate(cases, 13):
            with self.subTest(index=index, text=text):
                result = advance(self._open().state, text)
                self.assertEqual(result.state["step"], "consent")
                self.assertIn("同意並送出", result.options)
                self.assertIn(needs[(index - 13) % len(needs)], result.text)

    def test_073_to_087_split_contact_then_need_reaches_consent(self):
        contacts = [
            "090000000065", "0912345678", "service@example.com", "buyer@corp.com",
            "+886 912 345 678", "02-2345-6789", "0988 765 432",
            "care@example.com", "07-1234-5678", "0912-345-678",
            "agency@example.com", "0933 455 355", "03-9876-5432",
            "family@example.com", "0900-111-222",
        ]
        for offset, contact in enumerate(contacts):
            with self.subTest(index=73 + offset, contact=contact):
                first = advance(self._open().state, contact)
                self.assertEqual(first.state["step"], "contact_bundle")
                self.assertIn("想被協助的事", first.text)
                second = advance(first.state, "問照護問題")
                self.assertEqual(second.state["step"], "consent")
                self.assertIn("問照護問題", second.text)
                self.assertIn("同意並送出", second.options)

    def test_088_to_097_missing_fields_are_guided_not_completed(self):
        cases = [
            ("想問照護問題", "電話或 Email"),
            ("請客服回覆我", "電話或 Email"),
            ("090000000065", "想被協助的事"),
            ("service@example.com", "想被協助的事"),
            ("", "電話或 Email"),
            ("   ", "電話或 Email"),
            ("問方案", "電話或 Email"),
            ("我要買", "電話或 Email"),
            ("先留下資料", "電話或 Email"),
            ("電話：", "電話或 Email"),
        ]
        for offset, (text, expected) in enumerate(cases):
            with self.subTest(index=88 + offset, text=text):
                result = advance(self._open().state, text)
                self.assertFalse(result.complete)
                self.assertIn(expected, result.text)

    def test_098_to_107_sensitive_or_invalid_contacts_are_not_accepted_as_final(self):
        cases = [
            "0912345678 密碼是 abc123 想問登入",
            "service@example.com 驗證碼是 123456 無法登入",
            "0912345678 卡號是 4111 1111 1111 1111 付款失敗",
            "service@example.com 身分證字號是 A123456789 想問補助",
            "4111111111111111 想問付款",
            "1234567 想問照護",
            "not-an-email 想問照護",
            "0912345678901234 想問照護",
            "cvv=123 想問付款",
            "password is abc123 service@example.com",
        ]
        for offset, text in enumerate(cases):
            with self.subTest(index=98 + offset, text=text):
                result = advance(self._open().state, text)
                self.assertFalse(result.complete)
                if any(marker in text.lower() for marker in ("密碼", "驗證碼", "卡號", "身分證", "cvv", "password")):
                    self.assertFalse(result.store_user_text)

    def test_108_to_112_category_inference_for_customer_summary(self):
        cases = [
            ("0912345678 想問日照中心導入", "機構導入"),
            ("0912345678 想問物流定位方案", "機構導入"),
            ("0912345678 想問代理合作", "合作洽詢"),
            ("0912345678 想問 APP 下載", "APP 功能"),
            ("0912345678 想問尺寸規格", "規格尺寸"),
        ]
        for offset, (text, category) in enumerate(cases):
            with self.subTest(index=108 + offset, text=text):
                result = advance(self._open().state, text)
                done = advance(result.state, "同意並送出")
                summary = contact_summary(done.state)
                self.assertIn(f"問題類型：{category}", summary)

    def test_113_to_116_phone_regex_boundaries(self):
        accepted = ["090000000065", "0912345678", "+886 912 345 678"]
        rejected = ["1234567", "0912345678901234"]
        for phone in accepted:
            with self.subTest(phone=phone):
                self.assertIsNotNone(PHONE_RE.search(phone))
        for phone in rejected:
            with self.subTest(phone=phone):
                self.assertIsNone(PHONE_RE.search(phone))


class LineContactHundredScenarioAsyncPlan(unittest.IsolatedAsyncioTestCase):
    class FakeStore:
        def __init__(self, flow=None, status="handoff"):
            # 真的 Store.set_handoff_flow 會替沒帶時戳的狀態補上 started_at
            # （app/store.py:445）。這個替身以前只是 `self.flow = state`，
            # 於是它產生的是**真實系統不會出現的形狀**：一個沒有起點的進行中流程。
            # 2026-09-08 加上留言流程 TTL 之後，那種形狀一律被判成已放棄，
            # 這裡的四條情境就整組紅了——紅的不是產品，是這個替身。
            # 修法是讓替身跟真的一樣，不是把 TTL 規則放寬。
            self.flow = _with_started_at(flow) if flow else flow
            self.status = status
            self.saved = []
            self.created = []
            self.appended = []

        async def get_or_create_conversation(self, *_):
            return {"id": 7, "status": self.status, "preferred_lang": "zh-TW"}

        async def get_handoff_flow(self, _): return self.flow
        async def set_handoff_flow(self, _, state):
            self.flow = _with_started_at(state)   # 同真的 Store（app/store.py:445）
        async def get_history(self, *_args, **_kwargs): return []
        async def save_message(self, *args, **kwargs): self.saved.append((args, kwargs))
        async def create_handoff(self, *args, **kwargs): self.created.append((args, kwargs))
        async def append_handoff_contact(self, *args): self.appended.append(args); return True

    async def test_117_support_button_reply_starts_waiting_state(self):
        from app.channels import line_channel
        store = self.FakeStore(status="bot")
        app = SimpleNamespace(state=SimpleNamespace(store=store, core=None))
        event = {"source": {"userId": "U1"}, "message": {"text": "👩‍💼 聯絡客服"}, "replyToken": "R1"}
        tenant = Tenant(id=21, slug="uttec", name="UTTEC 有創科技")

        async def no_wait_task(*_args, **_kwargs): return None

        with patch.object(line_channel, "_line_handoff_waiting_nudges", new=no_wait_task), \
             patch.object(line_channel, "service_status",
                          new=AsyncMock(return_value={"agent_online": True})), \
             patch.object(line_channel, "reply", new=AsyncMock(return_value=None)) as sent:
            await line_channel._handle_event(app, event, tenant, "token")
        self.assertEqual(store.flow["step"], LINE_WAITING_AGENT_STEP)
        self.assertIn("每 10 秒", sent.await_args.args[1])

    async def test_118_timeout_moves_waiting_state_to_contact_bundle(self):
        from app.channels import line_channel
        store = self.FakeStore({"step": LINE_WAITING_AGENT_STEP, "reason": "user_request"})
        app = SimpleNamespace(state=SimpleNamespace(store=store))
        with patch.object(line_channel.asyncio, "sleep", new=AsyncMock(return_value=None)), \
             patch.object(line_channel, "push", new=AsyncMock(return_value=True)) as pushed:
            await line_channel._line_handoff_waiting_nudges(app, 7, "U1", "token")
        self.assertEqual(store.flow["step"], "contact_bundle")
        self.assertIn("電話或 Email", pushed.await_args_list[-1].args[1])

    async def test_119_contact_bundle_wins_even_when_conversation_is_handoff(self):
        from app.channels import line_channel
        store = self.FakeStore({"step": "contact_bundle", "reason": "user_request"}, status="handoff")
        core = SimpleNamespace(_chitchat=AsyncMock(side_effect=AssertionError("form must win")))
        app = SimpleNamespace(state=SimpleNamespace(store=store, core=core))
        event = {"source": {"userId": "U1"}, "message": {"text": "090000000065 問照護問題"}, "replyToken": "R1"}
        tenant = Tenant(id=21, slug="uttec", name="UTTEC 有創科技")
        with patch.object(line_channel, "reply", new=AsyncMock(return_value=None)) as sent:
            await line_channel._handle_event(app, event, tenant, "token")
        self.assertEqual(store.flow["step"], "consent")
        self.assertIn("同意並送出", sent.await_args.args[3])
        core._chitchat.assert_not_called()

    async def test_120_split_line_messages_reach_consent_under_handoff_status(self):
        from app.channels import line_channel
        store = self.FakeStore({"step": "contact_bundle", "reason": "user_request"}, status="handoff")
        app = SimpleNamespace(state=SimpleNamespace(store=store, core=None))
        tenant = Tenant(id=21, slug="uttec", name="UTTEC 有創科技")
        with patch.object(line_channel, "reply", new=AsyncMock(return_value=None)):
            await line_channel._handle_event(app, {"source": {"userId": "U1"}, "message": {"text": "090000000065"}, "replyToken": "R1"}, tenant, "token")
            await line_channel._handle_event(app, {"source": {"userId": "U1"}, "message": {"text": "問照護問題"}, "replyToken": "R2"}, tenant, "token")
        self.assertEqual(store.flow["step"], "consent")
        self.assertEqual(len(store.created), 0)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
