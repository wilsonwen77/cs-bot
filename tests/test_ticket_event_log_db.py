"""刀 B：工單事件流——誰、何時、做了什麼、怎麼結的，全部可回放。

在真 PostgreSQL 隔離 schema 上驗全流程：建單→顧客催促→接手→回覆→注記→結案，
事件序與 resolution_status 都要對；「誰處理過」聚合另以純函式釘住。
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import db_isolated_schema
from app.admin import RESOLUTION_LABELS, _handled_by
from app.store import Store

WHAT = "工單事件流與結案狀態，"


class HandledByTests(unittest.TestCase):
    def _e(self, kind, actor):
        return {"kind": kind, "actor": actor}

    def test_claim_reply_note_actors_count_once_in_order(self):
        events = [self._e("created", "system"), self._e("claim", "小美"),
                  self._e("reply", "小美"), self._e("note", "阿強"),
                  self._e("escalate", "customer"), self._e("reply", "小美")]
        self.assertEqual(_handled_by(events), ["小美", "阿強"])

    def test_system_and_customer_are_not_handlers(self):
        events = [self._e("created", "system"), self._e("escalate", "customer"),
                  self._e("resolve", "小美")]
        self.assertEqual(_handled_by(events), [])

    def test_empty_is_empty(self):
        self.assertEqual(_handled_by([]), [])
        self.assertEqual(_handled_by(None), [])


class ResolutionLabelTests(unittest.TestCase):
    def test_the_five_outcomes_wilson_asked_for_exist(self):
        for key in ("solved", "no_response", "duplicate", "transferred", "needs_followup"):
            self.assertIn(key, RESOLUTION_LABELS)


class EventFlowDbTests(db_isolated_schema.IsolatedSchemaTestCase):
    WHAT = WHAT
    PREFIX = "qf_events"
    EXTRA_MIGRATIONS = ("005-agent-presence.sql", "041-handoff-actor-ids.sql",)   # claim 需要客服在線表

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.pool.acquire() as conn:
            service = await conn.fetchval("SELECT id FROM services ORDER BY id LIMIT 1")
            self.tenant = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'events-a','Events A','{}') RETURNING id", service)
        self.store = Store(self.pool)
        self._notify_patch = patch("app.store._notify_safely",
                                   new=self._swallow_notify)
        self._notify_patch.start()
        self.addCleanup(self._notify_patch.stop)

    @staticmethod
    async def _swallow_notify(tenant, reason, question, transcript):
        return None

    async def _conversation(self, ext: str) -> int:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "INSERT INTO conversations(tenant_id,channel,external_user_id,preferred_lang)"
                " VALUES($1,'line',$2,'zh-TW') RETURNING id", self.tenant, ext)

    async def _agent_session(self, name: str):
        session = uuid4()
        await self.store.heartbeat_agent(session, self.tenant, "online", name)
        return session

    async def test_the_full_story_is_replayable(self):
        conv = await self._conversation("U-story")
        await self.store.create_handoff(conv, "user_request", "zh-TW")
        await self.store.create_handoff(conv, "user_request", "zh-TW")  # 催促
        async with self.pool.acquire() as conn:
            handoff_id = await conn.fetchval("SELECT id FROM handoffs")
        session = await self._agent_session("小美")
        self.assertEqual(await self.store.claim_handoff(handoff_id, session), "CLAIMED")
        await self.store.add_handoff_event(handoff_id, "小美", "reply", "已回覆顧客")
        await self.store.add_handoff_event(handoff_id, "阿強", "note", "此客是老客戶")
        await self.store.resolve_handoff_and_resume_bot(
            handoff_id, resolution_status="needs_followup", actor="小美")
        await asyncio.sleep(0)

        events = (await self.store.handoff_events([handoff_id]))[handoff_id]
        kinds = [e["kind"] for e in events]
        self.assertEqual(kinds, ["created", "escalate", "claim", "reply", "note", "resolve"])
        self.assertEqual(events[2]["actor"], "小美")
        self.assertEqual(events[-1]["detail"], "needs_followup")
        self.assertEqual(_handled_by(events), ["小美", "阿強"])
        async with self.pool.acquire() as conn:
            status = await conn.fetchval("SELECT resolution_status FROM handoffs WHERE id=$1",
                                         handoff_id)
        self.assertEqual(status, "needs_followup")

    async def test_a_failed_event_does_not_kill_the_main_transaction(self):
        # Codex 審查（Major）的活證：交易內事件 INSERT 失敗（違反 kind CHECK），
        # SAVEPOINT 只回滾事件自己——同交易的主體寫入照樣 commit。
        conv = await self._conversation("U-savepoint")
        await self.store.create_handoff(conv, "user_request", "zh-TW")
        async with self.pool.acquire() as conn:
            handoff_id = await conn.fetchval("SELECT id FROM handoffs")
            async with conn.transaction():
                await conn.execute(
                    "UPDATE handoffs SET lang='en' WHERE id=$1", handoff_id)
                await self.store.add_handoff_event(
                    handoff_id, "小美", "bogus-kind", conn=conn)  # 違反 CHECK
            lang = await conn.fetchval(
                "SELECT lang FROM handoffs WHERE id=$1", handoff_id)
        self.assertEqual(lang, "en", "事件炸掉不准拖垮主交易")

    async def test_notes_for_missing_tickets_are_refused_in_source(self):
        # note 端點的租戶牆是 admin 層的事；這裡釘住原始碼裡的兩道檢查。
        admin_src = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
        self.assertIn("_handoff_tenant(request, handoff_id)", admin_src)
        self.assertIn('raise HTTPException(status_code=404, detail="handoff not found")',
                      admin_src)
        self.assertIn("RESOLUTION_STATUS_INVALID", admin_src)

    async def test_reassign_hands_the_ticket_to_an_online_colleague(self):
        # 刀 C：轉派＝換人＋事件，一氣呵成。
        conv = await self._conversation("U-pass")
        await self.store.create_handoff(conv, "user_request", "zh-TW")
        async with self.pool.acquire() as conn:
            handoff_id = await conn.fetchval("SELECT id FROM handoffs")
        mei = await self._agent_session("小美")
        chiang = await self._agent_session("阿強")
        self.assertEqual(await self.store.claim_handoff(handoff_id, mei), "CLAIMED")
        self.assertEqual(
            await self.store.reassign_handoff(handoff_id, mei, chiang), "REASSIGNED")
        async with self.pool.acquire() as conn:
            name = await conn.fetchval(
                "SELECT assigned_agent_name FROM handoffs WHERE id=$1", handoff_id)
        self.assertEqual(name, "阿強")
        events = (await self.store.handoff_events([handoff_id]))[handoff_id]
        reassigns = [e for e in events if e["kind"] == "reassign"]
        self.assertEqual(len(reassigns), 1)
        self.assertEqual(reassigns[0]["actor"], "小美")
        self.assertIn("阿強", reassigns[0]["detail"])

    async def test_only_the_owner_can_reassign(self):
        conv = await self._conversation("U-notyours")
        await self.store.create_handoff(conv, "user_request", "zh-TW")
        async with self.pool.acquire() as conn:
            handoff_id = await conn.fetchval("SELECT id FROM handoffs")
        mei = await self._agent_session("小美")
        outsider = await self._agent_session("路人")
        chiang = await self._agent_session("阿強")
        await self.store.claim_handoff(handoff_id, mei)
        self.assertEqual(
            await self.store.reassign_handoff(handoff_id, outsider, chiang),
            "HANDOFF_NOT_OWNED")

    async def test_you_cannot_reassign_to_someone_offline(self):
        # 把單轉給下班的人＝把顧客丟進黑洞；deny 面必驗。
        conv = await self._conversation("U-blackhole")
        await self.store.create_handoff(conv, "user_request", "zh-TW")
        async with self.pool.acquire() as conn:
            handoff_id = await conn.fetchval("SELECT id FROM handoffs")
        mei = await self._agent_session("小美")
        ghost = await self._agent_session("下班的人")
        await self.store.mark_agent_offline(ghost)
        await self.store.claim_handoff(handoff_id, mei)
        self.assertEqual(
            await self.store.reassign_handoff(handoff_id, mei, ghost),
            "TARGET_NOT_ACTIVE")

    async def test_the_alert_endpoint_tells_me_about_my_new_assignment(self):
        # Codex 刀 C（Major）：轉派不進 max_id 也不動總數——被轉者的鈴永遠不響。
        # open-count 因此要多回 my_assigned_at；這裡釘住 SQL 與 JS 兩端的接線。
        admin_src = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
        self.assertIn("h.assigned_session_id = $1 AND h.resolved_at IS NULL", admin_src)
        self.assertIn("FROM handoffs h JOIN conversations c ON c.id=h.conversation_id", admin_src)
        self.assertIn("c.tenant_id=ANY($2::int[])", admin_src)
        self.assertIn('"my_assigned_at": my_assigned_at', admin_src)
        self.assertIn("newlyMine", admin_src)
        self.assertIn("有一張工單剛轉派給你", admin_src)

    async def test_events_die_with_their_ticket(self):
        # ON DELETE CASCADE：工單被清（例如 團隊 手動刪測試單）事件不留孤兒。
        conv = await self._conversation("U-cascade")
        await self.store.create_handoff(conv, "user_request", "zh-TW")
        async with self.pool.acquire() as conn:
            handoff_id = await conn.fetchval("SELECT id FROM handoffs")
            await conn.execute("DELETE FROM handoffs WHERE id=$1", handoff_id)
            left = await conn.fetchval(
                "SELECT count(*) FROM handoff_events WHERE handoff_id=$1", handoff_id)
        self.assertEqual(left, 0)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
