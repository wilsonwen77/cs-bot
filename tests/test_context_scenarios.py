import pathlib
import os
import sys
import unittest

from fastapi.responses import Response
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.tenants import Tenant

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if pathlib.Path(sys.argv[0]).name == "test_context_scenarios.py":
    os.environ.setdefault("PYTHON_DOTENV_DISABLED", "1")
# 這裡原本在模組層設 PYTHON_DOTENV_DISABLED=1，但 pytest 是同一個 process，
# 那會外洩到整個測試 session，害 test_llm_config_env（斷言 dotenv 有被載入）
# 與 realfeel 情境一起變紅。本檔不需要這個旗標，直接移除。
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))


class ScenarioStore:
    def __init__(self):
        self.history = []
        self.flow = None
        self.status = "bot"
        self.saved = []

    async def get_or_create_conversation(self, *_):
        return {"id": 7, "status": self.status, "preferred_lang": "zh-TW"}

    async def get_handoff_flow(self, _):
        return self.flow

    async def set_handoff_flow(self, _, state):
        self.flow = state

    async def set_status(self, _, status):
        self.status = status

    async def get_history(self, *_args, **_kwargs):
        return self.history

    async def get_context_history(self, *_args, **_kwargs):
        return self.history

    async def count_recent_low_score(self, *_args):
        return 0

    async def count_recent_casual_replies(self, *_args):
        return sum(1 for _args, kwargs in self.saved if kwargs.get("model_used") == "smalltalk")

    async def refresh_conversation_memory(self, *_args):
        return None

    async def save_message(self, *args, **kwargs):
        self.saved.append((args, kwargs))
        if len(args) >= 3 and args[1] in {"user", "assistant", "system"}:
            self.history.append({"role": args[1], "content": args[2]})

    async def create_handoff(self, *_args, **_kwargs):
        return None

    async def append_handoff_contact(self, *_args):
        return True


class ContextScenarioTests(unittest.IsolatedAsyncioTestCase):
    def _app(self, store):
        core = SimpleNamespace(handle=AsyncMock(side_effect=AssertionError("scenario should stay local")))
        return SimpleNamespace(state=SimpleNamespace(store=store, core=core))

    def _tenant(self):
        return Tenant(id=21, slug="uttec", name="UTTEC", min_relevance_score=0.5)

    async def _line_turn(self, store, message):
        from app.channels import line_channel

        event = {"source": {"userId": "U1"}, "message": {"text": message}, "replyToken": "R1"}
        with patch.object(line_channel, "reply", new=AsyncMock(return_value=None)) as sent:
            await line_channel._handle_event(self._app(store), event, self._tenant(), "token")
        return sent.await_args.args[1], sent.await_args.args[3]

    async def _quick_turn(self, store, message):
        from app.channels.web_channel import web_chat_quick

        tenants = SimpleNamespace(by_slug=lambda slug: self._tenant() if slug == "uttec" else None)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(store=store, tenants=tenants)))
        return await web_chat_quick(request, Response(), session_id="context-scenario", message=message, tenant="uttec")

    def _last_assistant_model(self, store):
        for args, kwargs in reversed(store.saved):
            if len(args) >= 2 and args[1] == "assistant":
                return kwargs.get("model_used")
        return None

    async def test_short_outdoor_followup_uses_previous_context(self):
        store = ScenarioStore()

        first_text, first_options = await self._line_turn(store, "外出安全")
        self.assertIn("外出安全通常包含", first_text)
        self.assertIn("聯絡客服人員", first_options)

        followup_text, followup_options = await self._line_turn(store, "都有")
        self.assertIn("導入與報價", followup_text)
        self.assertIn("電話或 Email", followup_text)
        self.assertIn("聯絡客服人員", followup_options)

    async def test_long_institution_quote_path_keeps_twelve_turn_context(self):
        store = ScenarioStore()

        for message in ("方案報價", "機構導入", "日照", "外出安全"):
            text, _options = await self._line_turn(store, message)
            self.assertIn("目前狀態：智能客服", text)

        final_text, final_options = await self._line_turn(store, "都有")
        self.assertIn("導入與報價", final_text)
        self.assertIn("電話或 Email", final_text)
        self.assertIn("聯絡客服人員", final_options)
        self.assertTrue(any(kwargs.get("model_used") == "local-menu" for _args, kwargs in store.saved))

    async def test_product_intro_can_return_to_bot_without_handoff(self):
        store = ScenarioStore()

        product_text, product_options = await self._line_turn(store, "我想知道你們的商品")
        self.assertIn("AI 智慧定位鞋墊", product_text)
        self.assertNotIn("人工客服留言流程", product_text)
        self.assertNotEqual(store.status, "handoff")

        continue_text, continue_options = await self._line_turn(store, "繼續問智能客服")
        self.assertIn("先留在智能客服", continue_text)
        self.assertIn("定位鞋墊", continue_options)
        self.assertNotEqual(store.status, "handoff")

    async def test_sales_reputation_can_return_to_bot_without_handoff(self):
        store = ScenarioStore()

        sales_text, sales_options = await self._line_turn(store, "你們賣得如何")
        self.assertIn("詢問度不錯", sales_text)
        self.assertIn("不會亂報實際銷量", sales_text)
        self.assertIn("家庭照護使用", sales_options)

        continue_text, continue_options = await self._line_turn(store, "繼續問智能客服")
        self.assertIn("先留在智能客服", continue_text)
        self.assertIn("方案報價", continue_options)
        self.assertNotEqual(store.status, "handoff")

    async def test_two_smalltalk_turns_then_service_request_returns_to_main_service(self):
        """No-space greeting plus availability question stays in smalltalk."""
        store = ScenarioStore()

        greeting = await self._quick_turn(store, "哈囉你在線嗎")
        self.assertTrue(greeting["hit"])
        self.assertIn(self._last_assistant_model(store), {"smalltalk", "service-redirect"})
        self.assertNotIn("人工客服", greeting["text"])

        meal = await self._quick_turn(store, "你吃飯了嗎")
        self.assertTrue(meal["hit"])
        self.assertIn(self._last_assistant_model(store), {"smalltalk", "service-redirect"})
        self.assertNotIn("人工客服", meal["text"])

        service_text, service_options = await self._line_turn(store, "我想了解服務")
        self.assertEqual(self._last_assistant_model(store), "local-menu")
        self.assertTrue(any(term in service_text for term in ("尋易", "定位鞋墊", "App", "照護", "方案", "服務")))
        self.assertNotIn("人工客服", service_text)
        self.assertTrue(any("聯絡客服" in option for option in service_options))

    async def test_service_scope_variants_route_to_service_menu_not_smalltalk(self):
        from app import line_menu, smalltalk

        for message in ("我想了解服務", "我想了解你們的服務", "想了解一下服務", "我想問一下服務"):
            with self.subTest(message=message):
                self.assertIsNone(smalltalk.detect(message))
                self.assertEqual(line_menu.detect(message), "service_scope")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
