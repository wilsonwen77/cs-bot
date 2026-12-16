# -*- coding: utf-8 -*-
"""D3 步驟 2b 的接線與落點：兩個通道真的算出 policy 並交給核心；核心真的照它調整。

為什麼要真入口（Codex W6a r1 的教訓）：只測 helper 等於證明「函式會回東西」，
證明不了「顧客那句話走進來時，這個東西有被用到」。所以：
    通道層  LINE `_handle_event`／網頁 SSE 進入點，真 Store、真 PostgreSQL 累積狀態
    核心層  `ChatCore.handle` 用假檢索器，驗三條規則各自的落點
    隔離    後台試問／暖機那種 `policy=None` 的呼叫，行為與 2b 之前一模一樣
"""
from __future__ import annotations

import asyncio
import json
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
from app import decision_policy as dp  # noqa: E402
from app.chat_core import ChatCore  # noqa: E402
from app.store import Store  # noqa: E402
from app.tenants import Tenant  # noqa: E402

TENANT = Tenant(id=1, slug="uttec", name="尋易", min_relevance_score=0.5)


class NothingFound:
    """檢索撈不到東西——這正是會走到「回總選單／閒聊」那幾條分支的情況。"""

    async def search(self, *_a, **_k):
        return []

    async def build_bm25_index(self):
        return None


class CoreRulesWithoutADatabase(unittest.IsolatedAsyncioTestCase):
    """核心層：policy 的三個落點。不需要資料庫（policy 是參數，不是核心自己去查的東西）。"""

    def _core(self):
        return ChatCore(NothingFound(), pool=None, usage_pool=None)

    async def _handle(self, message, **kw):
        core = self._core()
        # 閒聊與服務恢復要呼叫雲端模型；這一組測的是「policy 讓流程走到哪一條分支」，
        # 不是模型講什麼。兩條都回 None＝模型沒話說，流程往下一條走。
        with patch.object(ChatCore, "_chitchat", new=AsyncMock(return_value=None)), \
             patch.object(ChatCore, "_service_recovery", new=AsyncMock(return_value=None)):
            return await core.handle(message, TENANT, history=[], lang="zh-TW",
                                     casual_streak=2, subject_kind="test", subject_id="t1", **kw)

    async def test_without_a_policy_the_third_casual_turn_still_goes_back_to_the_menu(self):
        """2b 之前的行為：連續閒聊第三輪 → 重新自我介紹＋請問想了解什麼。"""
        reply = await self._handle("哈哈哈")
        self.assertEqual("service-redirect", reply.model_used)

    async def test_on_a_service_route_the_same_turn_is_not_bounced_to_the_menu(self):
        policy = dp.Policy(skip_menu_fallback=True, reason="depth=2 goal=quote")
        reply = await self._handle("哈哈哈", policy=policy)
        self.assertNotEqual("service-redirect", reply.model_used,
                            "已經在談導入的顧客被丟回總選單，前面講的等於白講")

    async def test_a_policy_that_says_nothing_changes_nothing(self):
        """Policy() 全預設＝沒有調整，行為要跟 policy=None 一樣。"""
        reply = await self._handle("哈哈哈", policy=dp.Policy())
        self.assertEqual("service-redirect", reply.model_used)

    async def test_safety_rules_still_win_over_any_policy(self):
        """狀態是上一輪的，安全規則是這一句的。順序不能反。"""
        reply = await self._handle("我想自殺", policy=dp.Policy(skip_menu_fallback=True))
        self.assertEqual("safety-rule", reply.model_used)
        self.assertIn("1925", reply.text)


class ChannelsHandTheirPolicyToTheCore(IsolatedSchemaTestCase):
    """通道層：真的對話累積出狀態，兩個通道各自把 policy 交出去。"""

    WHAT = "LINE 與網頁把決策政策交給核心"
    PREFIX = "decision_policy_ch"
    EXTRA_MIGRATIONS = ("005-agent-presence.sql", "041-handoff-actor-ids.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval("INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id", f"dpc-{stamp}", "s")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id", "uttec", "尋易", sid)
        self.store = Store(self.pool)
        self.tenant = Tenant(id=self.tenant_id, slug="uttec", name="尋易", min_relevance_score=0.5)
        self.stamp = stamp

    async def _service_conversation(self, channel: str, external_id: str) -> int:
        """兩輪接地回答＝在服務路線上、目標認得出來。

        刻意用「怎麼用／怎麼洗」這種產品問題，不用「機構想報價」：後者會讓通道在
        呼叫核心之前就先走留資整理的捷徑，那條路根本不經過 policy，測不到接線。
        """
        conv = await self.store.get_or_create_conversation(self.tenant_id, channel, external_id)
        cid = conv["id"]
        for question, answer in (("鞋墊怎麼用", "放進鞋內即可"), ("那要怎麼清洗", "用清水擦拭")):
            await self.store.save_message(cid, "user", question)
            await self.store.save_message(cid, "assistant", answer, model_used="pro")
        return cid

    async def test_the_line_entry_computes_the_policy_and_hands_it_over(self):
        from app.channels import line_channel
        user_id = f"U{self.stamp}"
        await self._service_conversation("line", user_id)
        core = SimpleNamespace(handle=AsyncMock(return_value=chat_core.Reply(text="好的，請說。", model_used="flash")))
        app = SimpleNamespace(state=SimpleNamespace(store=self.store, core=core, pool=self.pool))
        event = {"source": {"userId": user_id}, "message": {"text": "這個我還想再問一下細節"}, "replyToken": "R1"}
        with patch.object(line_channel, "reply", new=AsyncMock(return_value=None)), \
             patch.object(line_channel, "show_loading", new=AsyncMock(return_value=None)):
            await line_channel._handle_event(app, event, self.tenant, "token")

        self.assertEqual(1, core.handle.await_count)
        policy = core.handle.await_args.kwargs["policy"]
        self.assertTrue(policy.skip_menu_fallback, f"LINE 沒把服務路線的狀態交出去：{policy}")
        self.assertIn("depth=2", policy.reason, policy.reason)

    async def test_the_web_entry_computes_the_policy_and_hands_it_over(self):
        """網頁走真的 FastAPI 進入點（POST /api/chat 的 SSE），不是自己組一個函式呼叫。"""
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient
        from app.channels import web_channel

        session = f"web-{self.stamp}"
        await self._service_conversation("web", session)
        core = SimpleNamespace(handle=AsyncMock(return_value=chat_core.Reply(text="好的，請說。", model_used="flash")))
        app = FastAPI()
        app.include_router(web_channel.router)
        app.state.store = self.store
        app.state.core = core
        app.state.pool = self.pool
        app.state.tenants = SimpleNamespace(by_slug=lambda _s: self.tenant)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/api/chat", json={"message": "這個我還想再問一下細節",
                                                            "session_id": session, "tenant": "uttec"})
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual(1, core.handle.await_count, response.text)
        policy = core.handle.await_args.kwargs["policy"]
        self.assertTrue(policy.skip_menu_fallback, f"網頁沒把服務路線的狀態交出去：{policy}")

    async def test_a_human_taking_over_between_two_messages_stands_the_policy_down(self):
        """真人在這兩句話之間接手：通道算出來的 policy 要是「什麼都不調整」。"""
        from app.channels import line_channel
        user_id = f"U2{self.stamp}"
        cid = await self._service_conversation("line", user_id)
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO handoffs(conversation_id, reason, transcript, lang, assigned_session_id)"
                " VALUES($1,$2,$3,$4,$5)", cid, "user_request", "顧客：想報價", "zh-TW", uuid.uuid4())
        core = SimpleNamespace(handle=AsyncMock(return_value=chat_core.Reply(text="好的", model_used="flash")))
        app = SimpleNamespace(state=SimpleNamespace(store=self.store, core=core, pool=self.pool))
        event = {"source": {"userId": user_id}, "message": {"text": "再問一下"}, "replyToken": "R2"}
        with patch.object(line_channel, "reply", new=AsyncMock(return_value=None)), \
             patch.object(line_channel, "show_loading", new=AsyncMock(return_value=None)):
            await line_channel._handle_event(app, event, self.tenant, "token")

        # Codex r1 Minor：不可以寫成「有呼叫才檢查」——入口若因為別的原因提早 return，
        # 那種測試會安靜地綠。這裡明確斷言：核心有被呼叫，而且拿到的 policy 什麼都不調整。
        self.assertEqual(1, core.handle.await_count, "真人接手時這一句仍走核心（工單旁路在更前面的分支）")
        policy = core.handle.await_args.kwargs["policy"]
        self.assertFalse(policy.skip_menu_fallback, policy.reason)
        self.assertIn("human", policy.reason)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
