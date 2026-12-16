# -*- coding: utf-8 -*-
"""關卡 2／4 基線（W6a，2026-09-14）：第 13 則之後早先講過的事怎麼進下一輪的生成上下文；受控改寫走不走真入口。不改產品。

三層都走真的路（Codex W6a r1：不能只測 helper）：
    儲存層  每則顧客訊息後 `Store.refresh_conversation_memory`（關鍵詞摘要，不呼叫模型）→ `Store.get_context_history(limit=12)`
    通道層  LINE `_handle_event` 用真 Store，把 **history[:-1]**（卡＋摘要＋11 則，當前那句另外傳）交給 core
    核心層  `ChatCore.handle` 組給模型的訊息＝卡＋摘要＋11 則＋當前問題＝14 項；接地改寫採用→不叫雲端，拒絕→走既有生成

基線釘住的事實：
    超過 12 則後，第 1 則的「類別」（機構導入／報價）經摘要仍進上下文；第 1 則本身已滾出最近 12 則
    記憶永遠只帶最新的一張卡＋一份摘要；儲存前綴與 decision_state 都不漏進模型
    已知限制：摘要只留類別＋最近 4 句顧客話，第 1 則的**具體數字**（30 位長輩）目前**不**保留——assertFalse 釘住，
    哪天摘要器改了會翻紅，屆時改成正向斷言並更新 v3 §3.2
"""
from __future__ import annotations

import pathlib
import sys
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import chat_core  # noqa: E402
from app.chat_core import ChatCore  # noqa: E402
from app.qwen_grounded_rewriter import RewriteOutcome  # noqa: E402
from app.retrieval import Chunk, ScoredChunk  # noqa: E402
from app.store import Store, SUMMARY_PREFIX, CUSTOMER_CARD_PREFIX  # noqa: E402
from app.tenants import Tenant  # noqa: E402

FIRST = "我們是日照中心，有 30 位長輩，想導入並請報價"
FOLLOWUPS = ["好", "還有嗎", "了解", "那使用方式呢", "手機要裝什麼", "充電多久", "謝謝"]
CATEGORY = "機構導入或報價意願"


class RollingSummaryBaseline(IsolatedSchemaTestCase):
    WHAT = "第 13 則之後的滾動摘要基線"
    PREFIX = "rolling_summary"
    EXTRA_MIGRATIONS = ("005-agent-presence.sql", "041-handoff-actor-ids.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval("INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id", f"rs-{stamp}", "s")
            # 隔離 schema 裡可以安全用正式的 slug：顧客卡分類照品牌走，uttec 才吃 UT 的詞表（Codex W6a r1 Minor）
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id", "uttec", "尋易", sid)
        self.store = Store(self.pool)
        self.user_id = f"U{stamp}"
        conv = await self.store.get_or_create_conversation(self.tenant_id, "line", self.user_id)
        self.cid = conv["id"]

    async def _talk(self, user_messages: list[str]):
        """照通道的順序：存顧客訊息 → 重算記憶 → 存機器人回覆。"""
        for i, text in enumerate(user_messages):
            await self.store.save_message(self.cid, "user", text)
            await self.store.refresh_conversation_memory(self.cid)
            await self.store.save_message(self.cid, "assistant", f"回覆 {i + 1}", model_used="local-menu")

    async def test_the_first_turns_category_survives_past_twelve_turns_through_the_summary(self):
        await self._talk([FIRST, *FOLLOWUPS])          # 8 顧客 + 8 機器人 = 16 則對話
        context = await self.store.get_context_history(self.cid, limit=12)
        memory = [m for m in context if m["role"] == "system"]
        dialogue = [m for m in context if m["role"] != "system"]
        self.assertEqual(12, len(dialogue), "最近 12 則要完整")
        self.assertNotIn(FIRST, [m["content"] for m in dialogue], "第 1 則已經滾出最近 12 則")
        self.assertEqual(["還有嗎", "謝謝", "回覆 8"], [dialogue[0]["content"], dialogue[-2]["content"], dialogue[-1]["content"]],
                         "順序與邊界：從第 5 則（顧客第 3 句「還有嗎」）到第 16 則")
        summary = next((m["content"] for m in memory if m["content"].startswith("【對話摘要】")), "")
        self.assertIn(CATEGORY, summary, "第 1 則的類別要經摘要留下來")
        self.assertIn("最近提到：那使用方式呢；手機要裝什麼；充電多久；謝謝", summary, "摘要尾巴＝最近 4 句顧客話")

    async def test_the_line_entry_hands_core_the_card_the_summary_and_eleven_turns(self):
        """真入口：LINE 通道用真 Store 撈 12 則，交給 core 的是 history[:-1]（當前那句另外以 text 傳）。"""
        from app.channels import line_channel
        await self._talk([FIRST, *FOLLOWUPS])
        current = "這個我還想再問一下細節"
        core = SimpleNamespace(handle=AsyncMock(return_value=chat_core.Reply(text="好的，請說。", model_used="flash")))
        app = SimpleNamespace(state=SimpleNamespace(store=self.store, core=core, pool=self.pool))
        tenant = Tenant(id=self.tenant_id, slug="uttec", name="尋易", min_relevance_score=0.5)
        event = {"source": {"userId": self.user_id}, "message": {"text": current}, "replyToken": "R1"}
        with patch.object(line_channel, "reply", new=AsyncMock(return_value=None)) as sent, \
             patch.object(line_channel, "show_loading", new=AsyncMock(return_value=None)):
            await line_channel._handle_event(app, event, tenant, "token")
        self.assertEqual(1, core.handle.await_count, "這句要走到 core（不是本地選單）")
        handed = core.handle.await_args.kwargs["history"]
        memory = [m for m in handed if m["role"] == "system"]
        dialogue = [m for m in handed if m["role"] != "system"]
        self.assertEqual((2, 11), (len(memory), len(dialogue)), "卡＋摘要＋11 則：當前那句不在 history 裡、另外以 text 傳")
        self.assertEqual(current, core.handle.await_args.args[0])
        self.assertNotIn(current, [m["content"] for m in dialogue])
        self.assertEqual("回覆 3", dialogue[0]["content"], "11 則從第 6 則開始")
        self.assertEqual("回覆 8", dialogue[-1]["content"])
        self.assertTrue(any(CATEGORY in m["content"] for m in memory), "類別經摘要到了 core 手上")
        self.assertIn("好的，請說。", sent.await_args.args[1], "core 的回覆真的送回 LINE（前面會加狀態列）")

    async def test_memory_never_accumulates_and_prefixes_never_leak(self):
        await self._talk([FIRST, *FOLLOWUPS])
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT model_used, count(*) AS n FROM messages WHERE conversation_id=$1 AND role='system'"
                                    " GROUP BY model_used ORDER BY model_used", self.cid)
        counts = {r["model_used"]: r["n"] for r in rows}
        self.assertEqual({"decision-state": 8, "memory-card": 8, "memory-summary": 8}, counts,
                         "每則顧客訊息寫一張卡＋一份摘要（8＋8，歷史留著）；每則機器人回覆寫一筆決策狀態（D3 2a）")
        context = await self.store.get_context_history(self.cid, limit=12)
        memory = [m for m in context if m["role"] == "system"]
        self.assertEqual(2, len(memory), "上下文只帶最新的一張卡＋一份摘要")
        for m in memory:
            self.assertFalse(m["content"].startswith((SUMMARY_PREFIX, CUSTOMER_CARD_PREFIX)), "儲存前綴不能漏進模型")
        self.assertTrue(memory[0]["content"].startswith("【顧客卡】"))
        self.assertTrue(memory[1]["content"].startswith("【對話摘要】"))
        self.assertFalse(any("decision_state" in m["content"] for m in context), "決策狀態列不進模型上下文")

    async def test_known_limit_specific_numbers_from_turn_one_are_not_kept(self):
        """已知限制（基線）：摘要只留類別＋最近 4 句顧客話，第 1 則的「30 位長輩」滾出 12 則後就不在上下文裡。
        這條翻紅＝摘要器變聰明了，請改成正向斷言並更新 v3 §3.2 關卡 2。"""
        await self._talk([FIRST, *FOLLOWUPS])
        context = await self.store.get_context_history(self.cid, limit=12)
        self.assertFalse(any("30 位" in m["content"] for m in context), "目前不保留具體數字（已知限制）")

    async def test_before_the_thirteenth_turn_nothing_is_lost(self):
        await self._talk([FIRST, "好", "還有嗎"])       # 6 則對話，全部在 12 則內
        context = await self.store.get_context_history(self.cid, limit=12)
        dialogue = [m for m in context if m["role"] != "system"]
        self.assertEqual(FIRST, dialogue[0]["content"], "還沒滿 12 則時第 1 則原文就在")
        self.assertTrue(any("30 位" in m["content"] for m in dialogue))


# ---------------------------------------------------------------- 核心層（不需資料庫）
TENANT = SimpleNamespace(id=21, slug="uttec", name="尋易", relevance_threshold=0.5,
                         extra_high_risk_keywords=[], categories=[], free_shipping_hint="")


class OneHitRetriever:
    async def search(self, query, tenant_id, **kwargs):
        return [ScoredChunk(chunk=Chunk(id=101, content="標準運費為 60 元，滿 1000 元免運。", title="運費說明",
                                        source_url="https://example.com/shipping"), score=0.85, fused_rank=1)]


def _channel_history() -> list[dict]:
    """通道交給 core 的形狀：卡＋摘要＋11 則（第 12 則＝當前問題，另外傳）。"""
    memory = [{"role": "system", "content": "【顧客卡】身分：機構；最近來訪：2026-09-14"},
              {"role": "system", "content": f"【對話摘要】顧客可能有{CATEGORY}。最近提到：好；還有嗎；了解；那使用方式呢"}]
    dialogue = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"第 {i + 1} 則"} for i in range(11)]
    return memory + dialogue


class PromptAssemblyAndRewriteThroughChatCore(unittest.IsolatedAsyncioTestCase):
    async def _turn(self, *, rewrite_enabled: bool, rewrite: RewriteOutcome | None = None, llm):
        core = ChatCore(OneHitRetriever(), pool=None)     # pool=None：不碰快取與用量帳，只看組訊息與路徑
        with patch.object(chat_core.settings, "qwen_grounded_rewrite_enabled", rewrite_enabled), \
             patch.object(chat_core.qwen_grounded_rewriter, "rewrite", new=AsyncMock(return_value=rewrite)) as rw, \
             patch.object(chat_core.llm, "complete_json", new=AsyncMock(side_effect=llm)) as cloud:
            reply = await core.handle("運費多少", TENANT, history=_channel_history(), lang="zh-TW")
        return reply, rw, cloud

    async def test_the_model_receives_card_summary_eleven_turns_and_the_question(self):
        captured = {}

        async def cloud(system_prompt, messages, **kwargs):
            captured["messages"] = messages
            return {"answerable": True, "answer": "標準運費為 60 元 [chunk:101]。", "cited_chunk_ids": [101], "confidence": 0.9}

        reply, _rw, _cloud = await self._turn(rewrite_enabled=False, llm=cloud)
        messages = captured["messages"]
        self.assertEqual(14, len(messages), "卡＋摘要＋11 則＋當前問題＝14")
        self.assertEqual(["system", "system"], [m["role"] for m in messages[:2]])
        self.assertIn(CATEGORY, messages[1]["content"], "摘要裡的類別真的進了模型的 prompt")
        self.assertEqual([f"第 {i + 1} 則" for i in range(11)], [m["content"] for m in messages[2:13]], "11 則原樣、順序不變")
        self.assertEqual("user", messages[-1]["role"])
        self.assertIn("使用者問題：運費多少", messages[-1]["content"])
        self.assertIn("60 元", reply.text)

    async def test_grounded_rewrite_accepted_labels_the_reply_and_never_calls_the_cloud(self):
        reply, rw, cloud = await self._turn(
            rewrite_enabled=True,
            rewrite=RewriteOutcome(True, "標準運費 60 元，滿千免運。", "shipping", 0.9),
            llm=AsyncMock(side_effect=AssertionError("改寫已採用，雲端生成不該被叫")))
        self.assertEqual("qwen-grounded", reply.model_used)
        self.assertEqual("標準運費 60 元，滿千免運。", reply.text)
        self.assertEqual([], list(reply.sources or []), "改寫路徑不附來源網址（沒有 cited_chunk_ids 可證明）")
        self.assertEqual(1, rw.await_count)
        self.assertEqual(0, cloud.await_count)
        kw = rw.await_args.kwargs
        self.assertEqual(("uttec", "zh-TW"), (kw["tenant_slug"], kw["lang"]), "品牌與語言真的傳進改寫器")

    async def test_grounded_rewrite_rejected_falls_back_to_the_existing_generation(self):
        async def cloud(system_prompt, messages, **kwargs):
            return {"answerable": True, "answer": "標準運費為 60 元 [chunk:101]。", "cited_chunk_ids": [101], "confidence": 0.9}

        for reasons in (("timeout",), ("model_declined",), ("simplified_chinese",)):
            reply, rw, cloud_mock = await self._turn(rewrite_enabled=True,
                                                     rewrite=RewriteOutcome(False, "", "shipping", 0.0, reasons), llm=cloud)
            self.assertIn(reply.model_used, ("pro", "flash"), reasons)
            self.assertEqual(1, cloud_mock.await_count, "改寫被擋下就走既有生成，顧客照樣拿到回覆")
            self.assertIn("60 元", reply.text)


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
