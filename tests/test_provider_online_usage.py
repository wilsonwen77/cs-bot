from __future__ import annotations
import asyncio
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from openai.types import CompletionUsage

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import llm
from app import retrieval
from app.usage_ledger import UsageContext, UsageLedgerUnavailable


def response(content='{"answerable":true}', *, usage=True, deepseek_cache=None):
    details = SimpleNamespace(cached_tokens=2)
    completion = SimpleNamespace(reasoning_tokens=3)
    reported = SimpleNamespace(prompt_tokens=11, completion_tokens=7,
                               prompt_tokens_details=details,
                               completion_tokens_details=completion,
                               prompt_cache_hit_tokens=deepseek_cache) if usage else None
    return SimpleNamespace(
        id="provider-request-secret",
        model="deepseek-model",
        usage=reported,
        choices=[SimpleNamespace(
            finish_reason="stop",
            message=SimpleNamespace(content=content),
        )],
    )


class FakeCompletions:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    async def create(self, **kwargs):
        self.calls += 1
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class OnlineUsageContracts(unittest.TestCase):
    def context(self):
        return UsageContext(object(), 1, uuid4(), subject_kind="admin_preview",
                            subject_id=str(uuid4()))

    def test_llm_orders_pending_dispatch_provider_finalize_and_official_usage(self):
        completions = FakeCompletions(response("ok"))
        calls = []

        async def begin(*args, **kwargs):
            calls.append("begin")
            return uuid4()

        async def dispatch(*args, **kwargs):
            calls.append("dispatch")
            return True

        async def finish(*args, **kwargs):
            calls.append(("succeed", kwargs))
            return True

        with patch.object(llm, "begin", begin), patch.object(llm, "mark_dispatched", dispatch),              patch.object(llm, "succeed", finish),              patch.object(llm._client.chat, "completions", completions):
            value = asyncio.run(llm.complete(
                "system", [{"role": "user", "content": "private"}],
                usage_context=self.context(), operation="llm_rewrite"))

        self.assertEqual(value, "ok")
        self.assertEqual(calls[:2], ["begin", "dispatch"])
        self.assertEqual(calls[2][0], "succeed")
        usage = calls[2][1]
        self.assertEqual((usage["input_tokens"], usage["output_tokens"]), (11, 7))
        self.assertEqual((usage["cached_input_tokens"], usage["reasoning_tokens"]), (2, 3))
        self.assertNotIn("private", repr(usage))

    def test_begin_failure_prevents_provider_call(self):
        completions = FakeCompletions(response("never"))

        async def blocked(*args, **kwargs):
            raise UsageLedgerUnavailable("USAGE_LEDGER_BEGIN_FAILED")

        with patch.object(llm, "begin", blocked),              patch.object(llm._client.chat, "completions", completions):
            with self.assertRaisesRegex(UsageLedgerUnavailable, "USAGE_LEDGER_BEGIN_FAILED"):
                asyncio.run(llm.complete(
                    "system", [], usage_context=self.context(), operation="llm_main"))
        self.assertEqual(completions.calls, 0)

    def test_provider_success_is_finalized_before_customer_json_parse(self):
        completions = FakeCompletions(response("not-json"))
        finalized = AsyncMock(return_value=True)
        with patch.object(llm, "begin", AsyncMock(return_value=uuid4())),              patch.object(llm, "mark_dispatched", AsyncMock(return_value=True)),              patch.object(llm, "succeed", finalized),              patch.object(llm._client.chat, "completions", completions):
            parsed = asyncio.run(llm.complete_json(
                "system", [], usage_context=self.context(), operation="llm_chitchat"))
        self.assertFalse(parsed["answerable"])
        finalized.assert_awaited_once()

    def test_provider_without_usage_keeps_tokens_null(self):
        completions = FakeCompletions(response("ok", usage=False))
        finalized = AsyncMock(return_value=True)
        with patch.object(llm, "begin", AsyncMock(return_value=uuid4())),              patch.object(llm, "mark_dispatched", AsyncMock(return_value=True)),              patch.object(llm, "succeed", finalized),              patch.object(llm._client.chat, "completions", completions):
            asyncio.run(llm.complete(
                "system", [], usage_context=self.context(), operation="llm_main"))
        kwargs = finalized.await_args.kwargs
        self.assertEqual(kwargs["usage_state"], "not_reported")
        self.assertNotIn("input_tokens", kwargs)

    def test_deepseek_official_top_level_cache_usage_shape(self):
        shaped = response("ok", deepseek_cache=6)
        shaped.usage = CompletionUsage.model_validate({
            "prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18,
            "prompt_cache_hit_tokens": 6, "prompt_cache_miss_tokens": 5,
        })
        finalized = AsyncMock(return_value=True)
        with patch.object(llm, "begin", AsyncMock(return_value=uuid4())), \
             patch.object(llm, "mark_dispatched", AsyncMock(return_value=True)), \
             patch.object(llm, "succeed", finalized), \
             patch.object(llm._client.chat, "completions", FakeCompletions(shaped)):
            asyncio.run(llm.complete(
                "system", [], usage_context=self.context(), operation="llm_main"))
        self.assertEqual(finalized.await_args.kwargs["cached_input_tokens"], 6)

    def test_provider_attribution_uses_controlled_base_url_mapping(self):
        cases = {
            "https://api.deepseek.com": "deepseek",
            "https://dashscope.aliyuncs.com/compatible-mode/v1": "qwen",
            "https://generativelanguage.googleapis.com/v1beta/openai/": "gemini",
            "https://api.openai.com/v1": "openai",
            "https://private.example/v1": "openai-compatible",
        }
        for url, expected in cases.items():
            self.assertEqual(llm.configured_provider_code(url), expected)

    def test_provider_timeout_is_normalized_and_finalized(self):
        completions = FakeCompletions(TimeoutError("raw private timeout detail"))
        failed = AsyncMock(return_value=True)
        with patch.object(llm, "begin", AsyncMock(return_value=uuid4())), \
             patch.object(llm, "mark_dispatched", AsyncMock(return_value=True)), \
             patch.object(llm, "fail", failed), \
             patch.object(llm._client.chat, "completions", completions):
            with self.assertRaisesRegex(llm.ProviderCallFailed, "PROVIDER_CALL_FAILED:timeout") as raised:
                asyncio.run(llm.complete(
                    "system", [], usage_context=self.context(), operation="llm_main"))
        self.assertEqual(failed.await_args.args[2], "timeout")
        self.assertNotIn("raw private timeout detail", repr(failed.await_args))
        self.assertNotIn("raw private timeout detail", repr(raised.exception))
        self.assertIsNone(raised.exception.__cause__)

    def test_dispatch_false_prevents_provider_call(self):
        completions = FakeCompletions(response("never"))
        with patch.object(llm, "begin", AsyncMock(return_value=uuid4())), \
             patch.object(llm, "mark_dispatched", AsyncMock(return_value=False)), \
             patch.object(llm._client.chat, "completions", completions):
            with self.assertRaisesRegex(Exception, "USAGE_DISPATCH_TRANSITION_INVALID"):
                asyncio.run(llm.complete(
                    "system", [], usage_context=self.context(), operation="llm_main"))
        self.assertEqual(completions.calls, 0)

    def test_finalize_failure_is_explicit_after_exactly_one_provider_call(self):
        completions = FakeCompletions(response("answer"))
        async def finalize_blocked(*args, **kwargs):
            raise UsageLedgerUnavailable("USAGE_LEDGER_FINALIZE_FAILED")
        with patch.object(llm, "begin", AsyncMock(return_value=uuid4())), \
             patch.object(llm, "mark_dispatched", AsyncMock(return_value=True)), \
             patch.object(llm, "succeed", finalize_blocked), \
             patch.object(llm._client.chat, "completions", completions):
            with self.assertRaisesRegex(UsageLedgerUnavailable, "USAGE_LEDGER_FINALIZE_FAILED"):
                asyncio.run(llm.complete(
                    "system", [], usage_context=self.context(), operation="llm_main"))
        self.assertEqual(completions.calls, 1)

    def test_sdk_retry_is_disabled_and_online_channels_propagate_context(self):
        source = (ROOT / "app" / "llm.py").read_text(encoding="utf-8")
        line = (ROOT / "app" / "channels" / "line_channel.py").read_text(encoding="utf-8")
        web = (ROOT / "app" / "channels" / "web_channel.py").read_text(encoding="utf-8")
        admin = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
        self.assertIn("max_retries=0", source)
        self.assertIn('conversation_id=conv["id"]', line)
        self.assertIn('conversation_id=conv["id"]', web)
        self.assertIn('subject_kind="admin_preview"', admin)
        self.assertIn("usage_pool=request.app.state.pool", admin)
        self.assertIn("pool=None", admin)
        # 這裡原本還有一句 `assertNotIn("resp.text", line)`，2026-09-06 刪掉。
        #
        # 刪它不是因為那條規則不重要，是因為新的那條**嚴格更強**：
        # 舊的只認 `resp.text` 這一個拼法，換成 `response.text` 或
        # `r.text` 就看不見；而且它掃的是整份原始碼，所以哪天有人在註解裡
        # 寫「這裡不要記 resp.text」，它會永遠紅——懲罰把話講清楚的人。
        #
        # 新的 test_log_calls_never_carry_customer_text 抓的是「任何 logger
        # 呼叫的參數裡出現 .text／.content／.body／.json 屬性存取」，
        # 不管那個變數叫什麼，也不會被註解騙。留著舊的只會讓下一個人
        # 以為有兩道牆，而其中一道其實是紙做的。
        #
        # 「識別碼與問句不進 log」原本是兩句字串比對：
        #   assertNotIn('user=%s", user_id', line) 與 assertNotIn("search_query[:40]", chat_core)
        # 它們只擋得住一模一樣的那一行——把格式字串改成 "uid=%s"、切片改成 [:20]，
        # 或換成 f-string，就全部看不見。現在由 test_log_calls_never_carry_customer_text
        # 走語法樹逐個 logger 呼叫檢查（2026-09-06，T-4）。

    def test_log_calls_never_carry_customer_text(self):
        """兩支顧客路徑的檔案裡，任何一個 logger 呼叫的參數都不得帶顧客的識別碼或講的話。

        看的是 AST：每個 `logger.<level>(...)` 呼叫，格式字串以外的每一個參數子樹裡，
        不得出現 FORBIDDEN_NAMES 裡的名字、不得有 `.text` / `.content` / `.body` 屬性存取。
        `tenant.slug`、`resp.status_code`、`exc.code` 這種是允許的——它們識別的是品牌、
        狀態、錯誤，不是人。

        為什麼不做成行為測試：要真的驅動 LINE webhook 與整條 chat 流程才會產生這些 log，
        而 log 內容又取決於走到哪個分支，覆蓋不完。AST 一次看完所有呼叫點，
        代價是它只認名字——所以名字清單要跟著程式的命名習慣走，漏了要補。
        """
        import ast

        forbidden_names = {
            "user_id", "external_user_id", "line_user_id", "search_query", "query",
            "message", "user_message", "user_text", "text", "content", "question",
            "transcript", "history", "payload", "body", "event", "events", "data",
        }
        forbidden_attrs = {"text", "content", "body", "json"}
        offenders = []
        for rel in ("channels/line_channel.py", "chat_core.py"):
            tree = ast.parse((ROOT / "app" / rel).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and getattr(node.func.value, "id", None) == "logger"):
                    continue
                for arg in list(node.args[1:]) + [k.value for k in node.keywords]:
                    for inner in ast.walk(arg):
                        if isinstance(inner, ast.Name) and inner.id in forbidden_names:
                            offenders.append(f"{rel}:{node.lineno} 讀了 {inner.id}")
                        elif isinstance(inner, ast.Attribute) and inner.attr in forbidden_attrs:
                            offenders.append(f"{rel}:{node.lineno} 讀了 .{inner.attr}")
                # f-string 直接塞進格式字串位置的也要抓：那是最常見的偷渡法。
                if node.args and isinstance(node.args[0], ast.JoinedStr):
                    for inner in ast.walk(node.args[0]):
                        if isinstance(inner, ast.Name) and inner.id in forbidden_names:
                            offenders.append(f"{rel}:{node.lineno} f-string 內讀了 {inner.id}")
        self.assertEqual(offenders, [], (
            "這些 log 會把顧客的識別碼或講的話寫進日誌：" + "；".join(offenders)))

    def test_embedding_network_then_memory_cache_have_distinct_semantics(self):
        retrieval._EMBED_MEMO.clear()
        events = []

        class Response:
            def raise_for_status(self):
                return None
            def json(self):
                return [[0.1, 0.2]]

        class Client:
            calls = 0
            async def __aenter__(self):
                return self
            async def __aexit__(self, *_):
                return False
            async def post(self, *args, **kwargs):
                Client.calls += 1
                return Response()

        async def begin_event(_ctx, operation, provider, *_args, **kwargs):
            events.append(("begin", operation, provider, kwargs.get("cache_hit", False)))
            return uuid4()

        async def dispatch(*_args):
            events.append(("dispatch",))
            return True

        async def finish(*_args, **kwargs):
            events.append(("succeed", kwargs["usage_state"]))
            return True

        with patch.object(retrieval, "begin", begin_event), \
             patch.object(retrieval, "mark_dispatched", dispatch), \
             patch.object(retrieval, "succeed", finish), \
             patch.object(retrieval.httpx, "AsyncClient", lambda **_: Client()):
            first = asyncio.run(retrieval.embed_metered(
                "same private text", self.context(), "embedding_search"))
            second = asyncio.run(retrieval.embed_metered(
                "same private text", self.context(), "embedding_cache_lookup"))
            preview = asyncio.run(retrieval.embed_metered(
                "preview private text", self.context(), "embedding_search",
                use_memory_cache=False))

        self.assertEqual(first, second)
        self.assertEqual(preview, first)
        self.assertEqual(Client.calls, 2)
        self.assertNotIn("preview private text", retrieval._EMBED_MEMO)
        self.assertIn(("succeed", "not_reported"), events)
        self.assertIn(("succeed", "not_applicable"), events)
        self.assertNotIn("same private text", repr(events))

    def test_reranker_ledger_failure_is_not_hidden_by_quality_fallback(self):
        async def blocked(*args, **kwargs):
            raise UsageLedgerUnavailable("USAGE_LEDGER_BEGIN_FAILED")

        with patch.object(retrieval, "begin", blocked):
            with self.assertRaisesRegex(UsageLedgerUnavailable, "USAGE_LEDGER_BEGIN_FAILED"):
                asyncio.run(retrieval.rerank_metered(
                    "private query", ["private document"], self.context()))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
