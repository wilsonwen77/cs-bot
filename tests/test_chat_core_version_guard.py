# -*- coding: utf-8 -*-
"""顧客對話路徑的快取版本防線：舊檢索結果不可以蓋著新版本戳記寫進快取。

暖機路徑的同型洞已在 654241c 修掉；這裡守的是顧客那條——問題在 v10 下
檢索、生成期間管理員把知識庫升到 v11，寫入必須被拒。設計與案例由 Codex
產出（它自己上一輪審查開的第二案），主線逐錨點驗證後落地。

三條測試各守一個邊：版本沒動要寫入、版本動了要拒寫、
「多輪但不需改寫」這條從不查快取的路徑要在檢索**前**捕捉版本。
"""
import pathlib
import sys
import unittest
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import chat_core
from app.chat_core import ChatCore
from app.retrieval import Chunk, ScoredChunk


TENANT = SimpleNamespace(
    id=21,
    slug="uttec",
    name="UT 測試品牌",
    relevance_threshold=0.5,
    extra_high_risk_keywords=[],
    categories=[],
    free_shipping_hint="",
)


class RecordingRetriever:
    def __init__(self, events=None):
        self.events = events if events is not None else []

    async def search(self, query, tenant_id, **kwargs):
        self.events.append("search")
        return [
            ScoredChunk(
                chunk=Chunk(
                    id=101,
                    content="標準運費為 60 元，滿 1000 元免運。",
                    title="運費說明",
                    source_url="https://example.com/shipping",
                ),
                score=0.85,
                fused_rank=1,
            )
        ]


async def good_llm(*args, **kwargs):
    return {
        "answerable": True,
        "answer": "標準運費為 60 元 [chunk:101]。",
        "cited_chunk_ids": [101],
        "confidence": 0.9,
    }


class ChatCoreCacheVersionGuardTests(unittest.IsolatedAsyncioTestCase):
    async def _run_turn(self, *, lookup_version, actual_version, history=None, events=None):
        inserted = []
        store_calls = []

        async def fake_lookup_with_version(*args, **kwargs):
            return None, lookup_version

        async def fake_store(pool, tenant_id, question, answer, *args, **kwargs):
            expect_version = kwargs.get("expect_version")
            store_calls.append(expect_version)
            if expect_version != actual_version:
                return None
            inserted.append((tenant_id, question, answer, expect_version))
            return 99

        core = ChatCore(RecordingRetriever(events), pool=object())
        with patch.object(chat_core.cache, "lookup_with_version", new=AsyncMock(side_effect=fake_lookup_with_version)), \
             patch.object(chat_core.cache, "store", new=AsyncMock(side_effect=fake_store)), \
             patch.object(chat_core.cache, "current_version", new=AsyncMock(side_effect=AssertionError("SHOULD_REUSE_LOOKUP_VERSION"))), \
             patch.object(chat_core.settings, "qwen_grounded_rewrite_enabled", False), \
             patch.object(chat_core.llm, "complete_json", new=AsyncMock(side_effect=good_llm)):
            reply = await core.handle(
                "運費多少",
                TENANT,
                history=history or [],
                lang="zh-TW",
                request_id=uuid4(),
                conversation_id=7,
            )

        return reply, store_calls, inserted

    async def test_cache_store_writes_when_lookup_version_still_matches(self):
        reply, store_calls, inserted = await self._run_turn(
            lookup_version=8,
            actual_version=8,
        )

        self.assertEqual(store_calls, [8])
        self.assertEqual(len(inserted), 1)
        self.assertEqual(inserted[0][0], 21)
        self.assertEqual(inserted[0][3], 8)

    async def test_cache_store_refuses_when_version_moves_during_generation(self):
        reply, store_calls, inserted = await self._run_turn(
            lookup_version=8,
            actual_version=9,
        )

        self.assertEqual(store_calls, [8], "寫入時必須帶檢索當下的版本，不是當下版本")
        self.assertEqual(inserted, [], "版本移動後寫入必須被拒")
        self.assertTrue(reply.text, "拒寫只影響快取，顧客照樣要拿到回覆")

    async def test_multiturn_without_lookup_captures_version_before_retrieval(self):
        events = []
        inserted = []
        store_calls = []

        async def fake_current_version(*args, **kwargs):
            events.append("version")
            return 12

        async def fake_store(pool, tenant_id, question, answer, *args, **kwargs):
            store_calls.append(kwargs.get("expect_version"))
            inserted.append(question)
            return 99

        core = ChatCore(RecordingRetriever(events), pool=object())
        with patch.object(chat_core.cache, "lookup_with_version", new=AsyncMock(side_effect=AssertionError("NO_LOOKUP_EXPECTED"))), \
             patch.object(chat_core.cache, "current_version", new=AsyncMock(side_effect=fake_current_version)), \
             patch.object(chat_core.cache, "store", new=AsyncMock(side_effect=fake_store)), \
             patch.object(chat_core.settings, "qwen_grounded_rewrite_enabled", False), \
             patch.object(chat_core.llm, "complete_json", new=AsyncMock(side_effect=good_llm)):
            reply = await core.handle(
                "晚霜怎麼用",
                TENANT,
                history=[{"role": "user", "content": "我想看保養品"}],
                lang="zh-TW",
                request_id=uuid4(),
                conversation_id=7,
            )

        self.assertEqual(events[:2], ["version", "search"],
                         "版本必須在檢索之前捕捉，否則防的是已經發生完的競態")
        self.assertEqual(store_calls, [12])
        self.assertEqual(inserted, ["晚霜怎麼用"])


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
