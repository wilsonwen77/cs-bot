from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import llm
from app.usage_ledger import UsageContext


def usage_context() -> UsageContext:
    return UsageContext(object(), 1, uuid4(), subject_kind="admin_preview",
                        subject_id=str(uuid4()))


class FakeOllamaResponse:
    def __init__(self, body: dict, *, status_code: int = 200):
        self._body = body
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            exc = RuntimeError("provider private failure")
            exc.status_code = self.status_code
            raise exc

    def json(self):
        return self._body


class FakeOllamaClient:
    """假的 HTTP client。

    2026-09-02：攔截點從 `llm.httpx.AsyncClient` 換成 `llm.http_client.get_client`。
    原因是連線池改成共用的了——每次呼叫都重建 client 實測要 307ms，
    共用只要 30ms（見 app/http_client.py）。逾時也跟著從「建 client 時給」
    改成「每次請求給」，所以這裡改記錄 per-request 的逾時。

    這幾條測試問的是「送出去的請求長什麼樣、有沒有洩漏金鑰」，
    跟連線池怎麼管理無關——換接縫不該讓它們失去意義。
    """

    def __init__(self, response):
        self.response = response
        self.requests = []
        self.timeout = None

    def factory(self, **kwargs):
        """給 `http_client.get_client` 用：它不收參數，直接回這個假物件。"""
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def post(self, url, *, json, timeout=None):
        self.timeout = timeout
        self.requests.append((url, json))
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response


class FakeCompletions:
    def __init__(self, content: str):
        self.content = content
        self.calls = 0

    async def create(self, **_kwargs):
        self.calls += 1
        return SimpleNamespace(
            id="fallback-request-id",
            model="deepseek-v4-flash",
            usage=None,
            choices=[SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(content=self.content),
            )],
        )


class QwenOllamaProviderContracts(unittest.TestCase):
    def test_default_provider_remains_openai_compatible(self):
        with patch.object(llm.settings, "llm_provider", "openai-compatible"):
            self.assertFalse(llm._use_ollama_native())
            self.assertFalse(llm._use_ollama_hybrid())

    def test_local_ollama_base_url_maps_to_ollama_provider(self):
        self.assertEqual(llm.configured_provider_code("http://127.0.0.1:11434"), "ollama")
        self.assertEqual(llm.configured_provider_code("http://localhost:11434/v1"), "ollama")

    def test_ollama_native_request_shape_uses_api_chat_and_think_false(self):
        body = {
            "model": "qwen2.5:3b-instruct",
            "message": {"content": "您好，我在。"},
            "prompt_eval_count": 12,
            "eval_count": 8,
            "done_reason": "stop",
        }
        client = FakeOllamaClient(FakeOllamaResponse(body))
        finalized = AsyncMock(return_value=True)
        with patch.object(llm.settings, "llm_provider", "ollama"), \
             patch.object(llm.settings, "ollama_base_url", "http://127.0.0.1:11434"), \
             patch.object(llm.settings, "ollama_model_flash", "qwen2.5:3b-instruct"), \
             patch.object(llm.settings, "ollama_keep_alive", "30m"), \
             patch.object(llm.settings, "ollama_num_ctx", 1024), \
             patch.object(llm.settings, "ollama_num_predict", 120), \
             patch.object(llm.settings, "ollama_num_thread", 18), \
             patch.object(llm.settings, "ollama_think", False), \
             patch.object(llm.http_client, "get_client", client.factory), \
             patch.object(llm, "begin", AsyncMock(return_value=uuid4())) as started, \
             patch.object(llm, "mark_dispatched", AsyncMock(return_value=True)), \
             patch.object(llm, "succeed", finalized):
            answer = asyncio.run(llm.complete(
                "system", [{"role": "user", "content": "private customer text"}],
                max_tokens=300, usage_context=usage_context(), operation="llm_chitchat"))

        self.assertEqual(answer, "您好，我在。")
        self.assertEqual(client.timeout, llm.settings.ollama_timeout_sec)
        url, payload = client.requests[0]
        self.assertEqual(url, "http://127.0.0.1:11434/api/chat")
        self.assertFalse(payload["think"])
        self.assertFalse(payload["stream"])
        self.assertEqual(payload["keep_alive"], "30m")
        self.assertEqual(payload["options"]["num_ctx"], 1024)
        self.assertEqual(payload["options"]["num_predict"], 120)
        self.assertEqual(payload["options"]["num_thread"], 18)
        self.assertNotIn("api_key", repr(payload).lower())
        started.assert_awaited_once()
        self.assertEqual(started.await_args.args[2], "ollama")
        self.assertEqual(finalized.await_args.kwargs["usage_state"], "reported")
        self.assertEqual(finalized.await_args.kwargs["input_tokens"], 12)
        self.assertNotIn("private customer text", repr(finalized.await_args))

    def test_ollama_native_json_uses_format_json_and_safe_parser(self):
        body = {
            "model": "qwen2.5:3b-instruct",
            "message": {
                "content": '{"answerable":true,"answer":"可以，我幫您整理。","cited_chunk_ids":[],"confidence":0.9}'
            },
            "done_reason": "stop",
        }
        client = FakeOllamaClient(FakeOllamaResponse(body))
        with patch.object(llm.settings, "llm_provider", "ollama"), \
             patch.object(llm.http_client, "get_client", client.factory), \
             patch.object(llm, "begin", AsyncMock(return_value=uuid4())), \
             patch.object(llm, "mark_dispatched", AsyncMock(return_value=True)), \
             patch.object(llm, "succeed", AsyncMock(return_value=True)):
            parsed = asyncio.run(llm.complete_json(
                "system", [{"role": "user", "content": "方案"}],
                usage_context=usage_context(), operation="llm_main"))

        self.assertTrue(parsed["answerable"])
        self.assertEqual(client.requests[0][1]["format"], "json")

    def test_ollama_timeout_is_normalized_without_logging_customer_text(self):
        client = FakeOllamaClient(TimeoutError("private timeout text"))
        failed = AsyncMock(return_value=True)
        with patch.object(llm.settings, "llm_provider", "ollama"), \
             patch.object(llm.http_client, "get_client", client.factory), \
             patch.object(llm, "begin", AsyncMock(return_value=uuid4())), \
             patch.object(llm, "mark_dispatched", AsyncMock(return_value=True)), \
             patch.object(llm, "fail", failed):
            with self.assertRaisesRegex(llm.ProviderCallFailed, "PROVIDER_CALL_FAILED:timeout") as raised:
                asyncio.run(llm.complete(
                    "system", [{"role": "user", "content": "private customer text"}],
                    usage_context=usage_context(), operation="llm_main"))

        self.assertEqual(failed.await_args.args[2], "timeout")
        self.assertNotIn("private timeout text", repr(raised.exception))
        self.assertNotIn("private customer text", repr(failed.await_args))

    def test_hybrid_falls_back_to_openai_compatible_when_ollama_fails(self):
        completions = FakeCompletions("fallback ok")
        with patch.object(llm.settings, "llm_provider", "hybrid"), \
             patch.object(llm, "_ollama_native_chat", AsyncMock(side_effect=llm.ProviderCallFailed("timeout"))), \
             patch.object(llm, "begin", AsyncMock(return_value=uuid4())), \
             patch.object(llm, "mark_dispatched", AsyncMock(return_value=True)), \
             patch.object(llm, "succeed", AsyncMock(return_value=True)), \
             patch.object(llm._client.chat, "completions", completions):
            answer = asyncio.run(llm.complete(
                "system", [], usage_context=usage_context(), operation="llm_main"))

        self.assertEqual(answer, "fallback ok")
        self.assertEqual(completions.calls, 1)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
