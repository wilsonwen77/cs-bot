# -*- coding: utf-8 -*-
"""刀 B：工單事件、在線狀態、接手人記帳號 ID（sql/041），同名兩人不再互相算進去（真 PostgreSQL）。

Codex 異質審查 2026-09-10：agent_presence／handoffs／handoff_events 只記顯示名稱，
「我的帳號」把同名的人的工作算成自己的。守的是：
    心跳寫 user_id；接手、轉單、回覆、注記、結案的事件都帶 actor_user_id；接手人寫 assigned_user_id
    同名兩人：各自的「我的帳號」只算到自己的
    舊列（沒有 ID）照名字後備，不會憑空消失
    緊急救援權杖（user_id None）照舊能心跳、能接手
"""
from __future__ import annotations

import pathlib
import re
import sys
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import admin  # noqa: E402
from app.admin_auth import Actor  # noqa: E402
from app.store import Store  # noqa: E402


class HandoffActorIdTests(IsolatedSchemaTestCase):
    WHAT = "工單事件與接手人記帳號 ID，同名不互算"
    PREFIX = "actor_ids"
    EXTRA_MIGRATIONS = ("005-agent-presence.sql", "041-handoff-actor-ids.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval("INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id", f"ai-{stamp}", "s")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id", f"ai{stamp}", "品牌", sid)
            self.amy = await conn.fetchval(
                "INSERT INTO admin_users (username, display_name, role, password_hash) VALUES ($1,'小美','agent','x') RETURNING id",
                f"amy{stamp}")
            self.amy2 = await conn.fetchval(
                "INSERT INTO admin_users (username, display_name, role, password_hash) VALUES ($1,'小美','agent','x') RETURNING id",
                f"amy2{stamp}")
            self.conv = await conn.fetchval(
                "INSERT INTO conversations (tenant_id, channel, external_user_id) VALUES ($1,'line','U1') RETURNING id", self.tenant_id)
            self.handoff = await conn.fetchval(
                "INSERT INTO handoffs (conversation_id, reason, transcript, lang) VALUES ($1,'user_request','', 'zh-TW') RETURNING id",
                self.conv)
        self.store = Store(self.pool)
        self.session_a, self.session_b = uuid.uuid4(), uuid.uuid4()
        await self.store.heartbeat_agent(self.session_a, self.tenant_id, "online", display_name="小美", user_id=self.amy)
        await self.store.heartbeat_agent(self.session_b, self.tenant_id, "online", display_name="小美", user_id=self.amy2)

    async def _events(self):
        async with self.pool.acquire() as conn:
            return [dict(r) for r in await conn.fetch(
                "SELECT kind, actor, actor_user_id FROM handoff_events WHERE handoff_id=$1 ORDER BY id", self.handoff)]

    async def _me(self, user_id):
        actor = Actor(user_id, f"u{user_id}", "小美", "agent", frozenset({self.tenant_id}))
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            pool=self.pool, tenants=SimpleNamespace(all=lambda: [SimpleNamespace(id=self.tenant_id, name="品牌", slug="p")]))),
            cookies={}, headers={}, url=SimpleNamespace(path="/admin/me"))
        with patch.object(admin, "_authed", return_value=True), patch.object(admin, "actor_from_token", return_value=actor):
            body = (await admin.my_account(request, csbot_admin="x")).body.decode("utf-8")
        # 標籤當鍵：兩個統計同樣是 0 時，數字當鍵會互相蓋掉。
        stats = {label: int(n) for n, label in re.findall(r"<b>(\d+)</b><span>([^<]+)</span>", body)}
        return stats, body

    async def test_population(self):
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT session_id, user_id FROM agent_presence WHERE tenant_id=$1", self.tenant_id)
        self.assertEqual({self.amy, self.amy2}, {r["user_id"] for r in rows}, "心跳沒把帳號 ID 寫進去——量錯對象了")

    async def test_claim_records_the_user_id_on_the_ticket_and_the_event(self):
        self.assertEqual("CLAIMED", await self.store.claim_handoff(self.handoff, self.session_a))
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT assigned_agent_name, assigned_user_id FROM handoffs WHERE id=$1", self.handoff)
        self.assertEqual(("小美", self.amy), tuple(row))
        self.assertEqual([("claim", "小美", self.amy)], [(e["kind"], e["actor"], e["actor_user_id"]) for e in await self._events()])

    async def test_reassign_reply_note_resolve_all_carry_ids(self):
        await self.store.claim_handoff(self.handoff, self.session_a)
        self.assertEqual("REASSIGNED", await self.store.reassign_handoff(self.handoff, self.session_a, self.session_b))
        async with self.pool.acquire() as conn:
            self.assertEqual(self.amy2, await conn.fetchval("SELECT assigned_user_id FROM handoffs WHERE id=$1", self.handoff))
        identity = await self.store.agent_identity(self.session_b)
        self.assertEqual(("小美", self.amy2), identity)
        await self.store.add_handoff_event(self.handoff, identity[0], "reply", "回", actor_user_id=identity[1])
        await self.store.add_handoff_event(self.handoff, "小美", "note", "注", actor_user_id=self.amy2)
        await self.store.resolve_handoff_and_resume_bot(self.handoff, "solved", actor="小美", actor_user_id=self.amy2)
        kinds = [(e["kind"], e["actor_user_id"]) for e in await self._events()]
        self.assertEqual([("claim", self.amy), ("reassign", self.amy), ("reply", self.amy2), ("note", self.amy2),
                          ("resolve", self.amy2)], kinds)

    async def test_namesakes_no_longer_see_each_others_work(self):
        await self.store.claim_handoff(self.handoff, self.session_a)
        await self.store.add_handoff_event(self.handoff, "小美", "reply", "回", actor_user_id=self.amy)
        mine, body = await self._me(self.amy)
        other, _ = await self._me(self.amy2)
        self.assertEqual(1, mine["我手上未結案"])
        self.assertEqual(0, other["我手上未結案"], "同名的另一個人把別人的工單算成自己的")
        self.assertEqual(1, mine["今天接手"])
        self.assertEqual(0, other["今天接手"])
        self.assertEqual(1, mine["今天回覆"])
        self.assertEqual(0, other["今天回覆"])

    async def test_legacy_rows_without_ids_still_count_by_name(self):
        """部署前寫的列沒有 ID：照名字後備，不能讓舊的工作紀錄憑空消失。"""
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE handoffs SET assigned_session_id=$2, assigned_agent_name='小美', assigned_at=NOW() WHERE id=$1",
                               self.handoff, self.session_a)
            await conn.execute("INSERT INTO handoff_events(handoff_id, actor, kind) VALUES ($1, '小美', 'claim')", self.handoff)
        mine, _ = await self._me(self.amy)
        self.assertEqual(1, mine["我手上未結案"])
        self.assertEqual(1, mine["今天接手"])

    async def test_a_session_bound_to_one_account_refuses_another(self):
        """Codex r2 Major：agent cookie 被拿到另一個登入去用時，心跳不能把在線列改成第二個人。"""
        with self.assertRaises(ValueError) as caught:
            await self.store.heartbeat_agent(self.session_a, self.tenant_id, "online", display_name="小美", user_id=self.amy2)
        self.assertEqual("AGENT_SESSION_MISMATCH", str(caught.exception))
        self.assertEqual(("小美", self.amy), await self.store.agent_identity(self.session_a), "在線列被改成別人了")
        # 同一個人再心跳照常；沒有帳號（救援權杖）的心跳不會把已綁的 ID 洗掉
        await self.store.heartbeat_agent(self.session_a, self.tenant_id, "busy", display_name="小美", user_id=self.amy)
        await self.store.heartbeat_agent(self.session_a, self.tenant_id, "online", display_name="小美")
        self.assertEqual(("小美", self.amy), await self.store.agent_identity(self.session_a))

    async def test_the_upsert_itself_refuses_to_rebind_a_session(self):
        """Codex r3 M2：兩個帳號同時對還沒綁定的列心跳，前置檢查都看到 NULL——
        最後一道是 UPSERT 的 WHERE，直接對它送「已綁 A、送 B」，要更新 0 列。"""
        from app import store as store_module
        async with self.pool.acquire() as conn:
            result = await conn.execute(store_module.PRESENCE_UPSERT_SQL, self.session_a, "小美", "busy", self.tenant_id, self.amy2)
            self.assertEqual("INSERT 0 0", result, "已綁定的列被另一個帳號改寫了")
            row = await conn.fetchrow("SELECT user_id, status FROM agent_presence WHERE session_id=$1 AND tenant_id=$2",
                                      self.session_a, self.tenant_id)
            self.assertEqual((self.amy, "online"), tuple(row))
            # 同一個人、或沒有帳號（救援權杖）的心跳照常更新
            self.assertEqual("INSERT 0 1", await conn.execute(store_module.PRESENCE_UPSERT_SQL, self.session_a, "小美", "busy", self.tenant_id, self.amy))
            self.assertEqual("INSERT 0 1", await conn.execute(store_module.PRESENCE_UPSERT_SQL, self.session_a, "小美", "online", self.tenant_id, None))
            self.assertEqual(self.amy, await conn.fetchval("SELECT user_id FROM agent_presence WHERE session_id=$1 AND tenant_id=$2",
                                                           self.session_a, self.tenant_id), "NULL 心跳把已綁的 ID 洗掉了")

    async def test_reassign_event_names_the_operator_not_the_old_ticket_row(self):
        """Codex r2 Major：部署前接手的工單 assigned_user_id 是 NULL；轉派事件要記按下轉派的人。"""
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE handoffs SET assigned_session_id=$2, assigned_agent_name='舊名', assigned_at=NOW() WHERE id=$1",
                               self.handoff, self.session_a)
        self.assertEqual("REASSIGNED", await self.store.reassign_handoff(self.handoff, self.session_a, self.session_b))
        self.assertEqual([("reassign", "小美", self.amy)], [(e["kind"], e["actor"], e["actor_user_id"]) for e in await self._events()])

    async def test_ticket_routes_refuse_a_session_bound_to_someone_else(self):
        """Codex r3 M1：UUID 不是祕密（轉派選單列著同事的）；拿 A 的 UUID 配 B 的登入不能以 A 身分接手。"""
        from fastapi import HTTPException
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(pool=self.pool, store=self.store)))
        amy2 = Actor(self.amy2, "amy2", "小美", "agent", frozenset({self.tenant_id}))
        with patch.object(admin, "_authed", return_value=True), patch.object(admin, "actor_from_token", return_value=amy2), \
             patch.object(admin, "_agent_session", return_value=self.session_a):
            with self.assertRaises(HTTPException) as caught:
                await admin.claim_handoff(self.handoff, request, return_to="", csbot_admin="x", csbot_agent_session="y")
        self.assertEqual(409, caught.exception.status_code)
        self.assertIn("AGENT_SESSION_MISMATCH", caught.exception.detail)   # 人話＋括號代碼（test_claim_discoverability 守著不丟裸代碼）
        self.assertEqual([], await self._events(), "被擋了卻還是接手了")
        # 本人配本人：照常接手，事件記本人的 ID
        amy = Actor(self.amy, "amy", "小美", "agent", frozenset({self.tenant_id}))
        with patch.object(admin, "_authed", return_value=True), patch.object(admin, "actor_from_token", return_value=amy), \
             patch.object(admin, "_agent_session", return_value=self.session_a), \
             patch.object(admin, "_announce_agent_takeover", return_value=None):
            response = await admin.claim_handoff(self.handoff, request, return_to="", csbot_admin="x", csbot_agent_session="y")
        self.assertEqual(303, response.status_code)
        self.assertEqual([("claim", self.amy)], [(e["kind"], e["actor_user_id"]) for e in await self._events()])

    async def test_a_ticket_action_binds_an_unbound_session_before_anyone_else_can(self):
        """Codex r5 F3：核對時沒綁定的 UUID 要當場綁到登入者，別人之後的心跳才會被擋。"""
        from fastapi import HTTPException
        session = uuid.uuid4()
        await self.store.heartbeat_agent(session, self.tenant_id, "online", display_name="小美")   # 未綁定（救援式）
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(pool=self.pool, store=self.store)))
        amy2 = Actor(self.amy2, "amy2", "小美", "agent", frozenset({self.tenant_id}))
        with patch.object(admin, "_authed", return_value=True), patch.object(admin, "actor_from_token", return_value=amy2), \
             patch.object(admin, "_agent_session", return_value=session), \
             patch.object(admin, "_announce_agent_takeover", return_value=None):
            response = await admin.claim_handoff(self.handoff, request, return_to="", csbot_admin="x", csbot_agent_session="y")
        self.assertEqual(303, response.status_code)
        self.assertEqual(("小美", self.amy2), await self.store.agent_identity(session), "核對時沒把 UUID 綁到登入者")
        self.assertEqual([("claim", self.amy2)], [(e["kind"], e["actor_user_id"]) for e in await self._events()])
        # 綁定之後，另一個人的心跳就進不來了
        with self.assertRaises(ValueError):
            await self.store.heartbeat_agent(session, self.tenant_id, "online", display_name="小美", user_id=self.amy)
        with patch.object(admin, "_authed", return_value=True), \
             patch.object(admin, "actor_from_token", return_value=Actor(self.amy, "amy", "小美", "agent", frozenset({self.tenant_id}))), \
             patch.object(admin, "_agent_session", return_value=session):
            with self.assertRaises(HTTPException) as caught:
                await admin.resolve(self.handoff, request, resolution_status="solved", return_to="", csbot_admin="x", csbot_agent_session="y")
        self.assertEqual(409, caught.exception.status_code)

    async def test_a_session_with_no_presence_row_cannot_act_on_tickets(self):
        """Codex r6 F3：UUID 一列在線紀錄都沒有＝沒有東西可綁，放行會留「別人先心跳綁走」的窗口。"""
        from fastapi import HTTPException
        ghost = uuid.uuid4()
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(pool=self.pool, store=self.store)))
        amy = Actor(self.amy, "amy", "小美", "agent", frozenset({self.tenant_id}))
        with patch.object(admin, "_authed", return_value=True), patch.object(admin, "actor_from_token", return_value=amy), \
             patch.object(admin, "_agent_session", return_value=ghost):
            with self.assertRaises(HTTPException) as caught:
                await admin.claim_handoff(self.handoff, request, return_to="", csbot_admin="x", csbot_agent_session="y")
        self.assertEqual(409, caught.exception.status_code)
        self.assertIn("AGENT_SESSION_INVALID", caught.exception.detail)
        self.assertEqual([], await self._events())
        # 交錯的後半：別人（amy2）拿同一個 UUID 心跳、綁走了；小美再用它接手仍然不行——不能記成 amy2 接的。
        await self.store.heartbeat_agent(ghost, self.tenant_id, "online", display_name="小美", user_id=self.amy2)
        with patch.object(admin, "_authed", return_value=True), patch.object(admin, "actor_from_token", return_value=amy), \
             patch.object(admin, "_agent_session", return_value=ghost):
            with self.assertRaises(HTTPException) as caught:
                await admin.claim_handoff(self.handoff, request, return_to="", csbot_admin="x", csbot_agent_session="y")
        self.assertEqual(409, caught.exception.status_code)
        self.assertIn("AGENT_SESSION_MISMATCH", caught.exception.detail)   # 人話＋括號代碼（test_claim_discoverability 守著不丟裸代碼）
        self.assertEqual([], await self._events())
        async with self.pool.acquire() as conn:
            self.assertIsNone(await conn.fetchval("SELECT assigned_user_id FROM handoffs WHERE id=$1", self.handoff))

    async def test_emergency_token_without_an_account_still_works(self):
        session = uuid.uuid4()
        await self.store.heartbeat_agent(session, self.tenant_id, "online", display_name="系統救援")
        self.assertEqual("CLAIMED", await self.store.claim_handoff(self.handoff, session))
        async with self.pool.acquire() as conn:
            self.assertIsNone(await conn.fetchval("SELECT assigned_user_id FROM handoffs WHERE id=$1", self.handoff))
        self.assertEqual([("claim", "系統救援", None)], [(e["kind"], e["actor"], e["actor_user_id"]) for e in await self._events()])


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
