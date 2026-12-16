import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import chat_core
from app.chat_core import ChatCore
from app.usage_ledger import UsageContext


def usage_context() -> UsageContext:
    return UsageContext(object(), 21, uuid4(), conversation_id=1001,
                        subject_kind="customer_chat")


class LocalShortAnswerArbitrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_by_default_keeps_existing_chitchat_path(self):
        core = object.__new__(ChatCore)
        local = AsyncMock(return_value={
            "answerable": True,
            "kind": "chitchat",
            "reply": "我在，您慢慢說。",
        })
        external = AsyncMock(return_value={
            "answerable": True,
            "kind": "chitchat",
            "reply": "我有收到，您可以慢慢說。",
        })

        with patch.object(chat_core.settings, "local_short_answer_enabled", False), \
             patch("app.chat_core.llm.complete_json_local_qwen", new=local), \
             patch("app.chat_core.llm.complete_json", new=external):
            reply = await core._chitchat("哈囉你在嗎", [], "zh-TW", usage_context())

        local.assert_not_awaited()
        external.assert_awaited_once()
        self.assertIn("尋易客服小幫手", reply)

    async def test_safe_short_casual_question_can_use_local_qwen_first(self):
        core = object.__new__(ChatCore)
        local = AsyncMock(return_value={
            "answerable": True,
            "kind": "chitchat",
            "reply": "我在，剛好可以陪您接一句。",
        })

        with patch.object(chat_core.settings, "local_short_answer_enabled", True), \
             patch.object(chat_core.settings, "local_short_answer_timeout_sec", 3.5), \
             patch("app.chat_core.llm.complete_json_local_qwen", new=local), \
             patch("app.chat_core.llm.complete_json", new=AsyncMock(side_effect=AssertionError("EXTERNAL_MODEL_SHOULD_NOT_RUN"))):
            reply = await core._chitchat("你有睡飽嗎", [], "zh-TW", usage_context())

        local.assert_awaited_once()
        self.assertIn("我在", reply)
        self.assertIn("尋易客服小幫手", reply)

    async def test_service_question_bypasses_local_short_answer(self):
        core = object.__new__(ChatCore)
        local = AsyncMock(side_effect=AssertionError("LOCAL_QWEN_SHOULD_NOT_RUN_FOR_SERVICE"))
        external = AsyncMock(return_value={"answerable": False, "kind": "service", "reply": ""})

        with patch.object(chat_core.settings, "local_short_answer_enabled", True), \
             patch("app.chat_core.llm.complete_json_local_qwen", new=local), \
             patch("app.chat_core.llm.complete_json", new=external):
            reply = await core._chitchat("產品價格多少錢", [], "zh-TW", usage_context())

        local.assert_not_awaited()
        self.assertIsNone(reply)

    async def test_recent_service_history_bypasses_local_short_answer(self):
        core = object.__new__(ChatCore)
        local = AsyncMock(side_effect=AssertionError("LOCAL_QWEN_SHOULD_NOT_RUN_IN_SERVICE_FLOW"))
        external = AsyncMock(return_value={"answerable": False, "kind": "service", "reply": ""})

        with patch.object(chat_core.settings, "local_short_answer_enabled", True), \
             patch("app.chat_core.llm.complete_json_local_qwen", new=local), \
             patch("app.chat_core.llm.complete_json", new=external):
            reply = await core._chitchat(
                "都有",
                [{"role": "assistant", "content": "請問您想了解定位鞋墊、App 還是照護方案？"}],
                "zh-TW",
                usage_context(),
            )

        local.assert_not_awaited()
        self.assertIsNone(reply)

    async def test_local_qwen_timeout_falls_back_to_existing_chitchat(self):
        core = object.__new__(ChatCore)
        local = AsyncMock(side_effect=TimeoutError("private local timeout"))
        external = AsyncMock(return_value={
            "answerable": True,
            "kind": "chitchat",
            "reply": "我有收到，您可以先輕鬆說。",
        })

        with patch.object(chat_core.settings, "local_short_answer_enabled", True), \
             patch.object(chat_core.settings, "local_short_answer_timeout_sec", 0.01), \
             patch("app.chat_core.llm.complete_json_local_qwen", new=local), \
             patch("app.chat_core.llm.complete_json", new=external):
            reply = await core._chitchat("今天有點累", [], "zh-TW", usage_context())

        local.assert_awaited_once()
        external.assert_awaited_once()
        self.assertIn("輕鬆", reply)

    async def test_local_qwen_fact_like_reply_is_rejected_before_customer(self):
        core = object.__new__(ChatCore)
        local = AsyncMock(return_value={
            "answerable": True,
            "kind": "chitchat",
            "reply": "產品價格一定很優惠，客戶都很喜歡。",
        })
        external = AsyncMock(return_value={
            "answerable": True,
            "kind": "chitchat",
            "reply": "這句我先陪您接住，慢慢來就好。",
        })

        with patch.object(chat_core.settings, "local_short_answer_enabled", True), \
             patch("app.chat_core.llm.complete_json_local_qwen", new=local), \
             patch("app.chat_core.llm.complete_json", new=external):
            reply = await core._chitchat("你覺得呢", [], "zh-TW", usage_context())

        local.assert_awaited_once()
        external.assert_awaited_once()
        self.assertNotIn("價格", reply)
        self.assertIn("慢慢來", reply)

    async def test_local_qwen_accepts_safe_chitchat_even_if_answerable_flag_is_wrong(self):
        core = object.__new__(ChatCore)
        local = AsyncMock(return_value={
            "answerable": False,
            "kind": "chitchat",
            "reply": "我在，您慢慢說就好。",
        })

        with patch.object(chat_core.settings, "local_short_answer_enabled", True), \
             patch("app.chat_core.llm.complete_json_local_qwen", new=local), \
             patch("app.chat_core.llm.complete_json", new=AsyncMock(side_effect=AssertionError("EXTERNAL_MODEL_SHOULD_NOT_RUN"))):
            reply = await core._chitchat("今天有點累", [], "zh-TW", usage_context())

        self.assertIn("慢慢說", reply)

    async def test_core_does_not_touch_local_qwen_for_menu_or_handoff_routes(self):
        core = ChatCore(retriever=SimpleNamespace())
        tenant = SimpleNamespace(
            id=21, categories=[], relevance_threshold=0.5, settings={},
            extra_high_risk_keywords=[], extra_handoff_keywords=[],
        )
        local = AsyncMock(side_effect=AssertionError("LOCAL_QWEN_SHOULD_NOT_RUN_BEFORE_DETERMINISTIC_ROUTES"))

        with patch.object(chat_core.settings, "local_short_answer_enabled", True), \
             patch("app.chat_core.llm.complete_json_local_qwen", new=local):
            product = await core.handle("產品", tenant, casual_streak=0)
            handoff = await core.handle("轉人工客服", tenant, casual_streak=0)

        local.assert_not_awaited()
        self.assertEqual(product.model_used, "local-menu")
        self.assertTrue(handoff.handoff)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
