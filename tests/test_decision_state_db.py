# -*- coding: utf-8 -*-
"""關卡 3 決策狀態（app/decision_state.py）：七欄位的存、讀、推進。真 PostgreSQL。

守的是：
    存在 system message 裡、最新一則勝出、壞 JSON／壞型別退回初始狀態
    永遠不漏進模型上下文（Store.get_history 只取 user/assistant）
    推進規則：目標認不出來就沿用、成熟度只進不退、服務路線深度累加／離開歸零／不認得的路不累加、真人服務時 wait_human
    同一條對話並發兩輪不會互相蓋掉（單交易＋advisory lock）
    存 assistant 回覆與推進狀態在同一把鎖、同一交易裡：狀態永遠指向最新那則回覆；狀態失敗不丟回覆（savepoint）
    offered_not_created 算轉真人路線，但 service_mode 仍是 bot
    工單欄位不在（005/041 沒套）→ 降級為 bot 並記 log，不炸
    唯一入口是 Store.record_decision_turn
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest
import uuid
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import decision_state as ds  # noqa: E402
from app.store import Store  # noqa: E402


class AdvanceRules(unittest.TestCase):
    """純函式，不碰資料庫。"""

    def test_goal_is_kept_when_the_new_message_says_nothing(self):
        s1 = ds.advance(None, message="我們是日照中心，想知道外出安全", history=[], route="local-menu")
        self.assertEqual("outdoor_safety", s1.current_goal)
        # 歷史刻意給空：讓推估對這一句認不出任何目標（有歷史的話它會從歷史認出來，測不到「沿用」這條線）
        s2 = ds.advance(s1, message="都有", history=[], route="local-menu")
        self.assertEqual("outdoor_safety", s2.current_goal, "一句「都有」不該把目標洗掉")

    def test_maturity_never_goes_backwards(self):
        s1 = ds.advance(None, message="我們日照中心想導入，想報價", history=[], route="local-menu")
        self.assertEqual("handoff_ready", s1.lead_maturity)
        s2 = ds.advance(s1, message="你好", history=[], route="smalltalk")
        self.assertEqual("handoff_ready", s2.lead_maturity, "成熟度倒退了")

    def test_route_depth_grows_on_service_routes_and_resets_off_route(self):
        s = None
        for route in ("local-menu", "qwen-grounded", "pro"):
            s = ds.advance(s, message="產品", history=[], route=route)
        self.assertEqual(3, s.route_depth)
        for off in ("smalltalk", "chitchat", "playful-local", "handoff-chitchat", "service-redirect", "safety-rule"):
            self.assertEqual(0, ds.advance(s, message="哈哈", history=[], route=off).route_depth, f"{off} 應歸零")
        self.assertEqual(0, ds.advance(s, message="x", history=[], route="some-new-model").route_depth,
                         "不認得的路不累加（Codex：閒聊變體被當服務路線）")
        self.assertEqual("smalltalk", ds.advance(s, message="哈哈", history=[], route="smalltalk").last_route)

    def test_every_known_model_used_is_classified(self):
        known = ds.SERVICE_ROUTES | ds.OFF_ROUTES
        # 清單來源：app 裡每一個寫進 messages.model_used 的值，含 `"pro" if use_pro else "flash"` 這種非字面形式
        for value in ("local-menu", "safety-rule", "pro", "flash", "service-redirect", "chitchat", "service-recovery", "smalltalk",
                      "qwen-grounded", "playful-local", "line-support-waiting-timeout", "line-support-waiting-progress",
                      "line-support-waiting", "line-support-offline-form", "legacy_qa", "human-agent", "handoff-status",
                      "handoff-resume-bot", "handoff-chitchat", "cache", "agent-takeover-notice"):
            self.assertIn(value, known, f"chat_core／通道會寫的 model_used {value!r} 沒有被歸類")
        self.assertEqual("handoff", ds.route_label("local-menu", handoff=True))
        self.assertEqual("local-menu", ds.route_label("local-menu"))
        self.assertEqual("", ds.route_label(None))

    def test_human_service_overrides_every_other_suggestion(self):
        s = ds.advance(None, message="想報價", history=[], route="local-menu", service_mode="human")
        self.assertEqual(("wait_human", "human"), (s.next_best_action, s.service_mode))
        s = ds.advance(s, message="請專人聯絡", history=[], route="handoff", service_mode="waiting")
        self.assertEqual("wait_human", s.next_best_action)

    def test_next_best_action_ladder(self):
        s = ds.advance(None, message="請專人聯絡我", history=[], route="handoff")
        self.assertEqual("handoff", s.next_best_action)
        s = ds.advance(None, message="我們機構想報價", history=[], route="local-menu")
        self.assertEqual("collect_contact", s.next_best_action)
        s = ds.advance(None, message="鞋墊多少錢", history=[], route="qwen-grounded")
        self.assertEqual("quote", s.next_best_action)
        s = None
        for _ in range(2):
            s = ds.advance(s, message="還有嗎", history=[], route="qwen-grounded")
        self.assertEqual("ask_role", s.next_best_action, "深度 2 還不知道對方是誰，該問身分")
        s = ds.advance(None, message="產品介紹", history=[], route="local-menu")
        self.assertEqual("answer", s.next_best_action)

    def test_bad_json_or_bad_values_fall_back_to_the_initial_state(self):
        init = ds.DecisionState()
        for raw in ("not json", "[1,2]", '{"lead_maturity": "vip"}', '{"service_mode": "alien"}',
                    '{"next_best_action": "dance"}', '{"route_depth": "x"}', '{"route_depth": -1}', '{"route_depth": true}',
                    '{"turns": 3, "handoff_readiness": 9}', '{"current_goal": []}', '{"last_route": 5}'):
            self.assertEqual(init, ds.DecisionState.from_json(raw), raw)
        good = ds.DecisionState.from_json('{"route_depth": 3, "unknown_field": 1, "lead_maturity": "qualified"}')
        self.assertEqual((3, "qualified"), (good.route_depth, good.lead_maturity))
        self.assertEqual(good, ds.DecisionState.from_json(good.to_json()), "來回要一致")
        self.assertEqual(7, len(ds.DecisionState.__dataclass_fields__), "規格是七欄位")


class DecisionStateOnRealPostgres(IsolatedSchemaTestCase):
    WHAT = "決策狀態的存讀、並發與上下文隔離"
    PREFIX = "decision_state"
    # service_mode 讀 handoffs.assigned_session_id：CORE_MIGRATIONS 沒有 005，工單測試都要自己補
    EXTRA_MIGRATIONS = ("005-agent-presence.sql", "041-handoff-actor-ids.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval("INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id", f"ds-{stamp}", "s")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id", f"ds{stamp}", "品牌", sid)
        self.store = Store(self.pool)
        conv = await self.store.get_or_create_conversation(self.tenant_id, "web", f"web-{stamp}")
        self.cid = conv["id"]

    async def _mode(self):
        async with self.pool.acquire() as conn:
            return await ds._service_mode(conn, self.cid)

    async def _rows(self):
        async with self.pool.acquire() as conn:
            return await conn.fetchval("SELECT count(*) FROM messages WHERE conversation_id=$1 AND model_used=$2",
                                       self.cid, ds.MODEL_TAG)

    async def test_round_trip_and_latest_wins_through_the_store_entry_point(self):
        self.assertEqual(ds.DecisionState(), await ds.load(self.pool, self.cid), "沒存過要是初始狀態")
        s1 = await self.store.record_decision_turn(self.cid, model_used="local-menu", message="我們是日照中心想報價", history=[])
        s2 = await self.store.record_decision_turn(self.cid, model_used="local-menu", message="都有", history=[])
        self.assertEqual(2, s2.route_depth)
        self.assertEqual(s2, await ds.load(self.pool, self.cid), "讀回的不是最新一則")
        self.assertNotEqual(s1, s2)
        self.assertEqual(2, await self._rows(), "每輪要新增一則、留歷史")
        s3 = await self.store.record_decision_turn(self.cid, message="請專人聯絡", history=[], model_used="local-menu", handoff=True)
        self.assertEqual(("handoff", "handoff"), (s3.last_route, s3.next_best_action))

    async def test_every_persisted_assistant_reply_is_a_turn(self):
        """步驟 2a：接縫在 Store.save_message——30 個出口全部經過它，一則已落地回覆＝一輪；顧客訊息不算輪。"""
        await self.store.save_message(self.cid, "user", "你好")
        self.assertEqual(0, await self._rows(), "顧客訊息不該產生決策狀態")
        await self.store.save_message(self.cid, "assistant", "您好，有什麼可以幫您？", model_used="smalltalk")
        s = await ds.load(self.pool, self.cid)
        self.assertEqual((0, "", "smalltalk"), (s.route_depth, s.current_goal, s.last_route))
        await self.store.save_message(self.cid, "user", "請專人聯絡我")
        await self.store.save_message(self.cid, "assistant", "好的，請留下電話", handoff_reason="user_request")
        s = await ds.load(self.pool, self.cid)
        self.assertEqual(("handoff", "handoff"), (s.last_route, s.next_best_action), "有 handoff_reason 的回覆算轉真人路線")
        # 「轉真人」這個目標只從**當句**判定（歷史裡沒有報價／導入／外出等字，輪不到它們搶）：
        # 接縫若撈成最後一則 assistant 文字（「好的，請留下電話」）而不是顧客那句，目標就推不出來。
        self.assertEqual("handoff", s.current_goal, "接縫撈的不是顧客最後那一句")
        await self.store.save_human_reply(self.cid, "您好，我是小美")
        self.assertEqual("human-agent", (await ds.load(self.pool, self.cid)).last_route)
        self.assertEqual(3, await self._rows())

    async def test_offered_handoff_is_the_handoff_route_but_the_bot_is_still_serving(self):
        """Codex 2a：`offered_not_created` 只是「邀請留資」——算轉真人路線，但尚未建單，service_mode 必須還是 bot，
        2b 不能把它當 wait_human。"""
        await self.store.save_message(self.cid, "user", "我想找人談")
        await self.store.save_message(self.cid, "assistant", "需要的話可以留下聯絡方式", handoff_reason="offered_not_created")
        s = await ds.load(self.pool, self.cid)
        self.assertEqual(("handoff", "bot", "handoff"), (s.last_route, s.service_mode, s.next_best_action))

    async def _hold_lock(self, namespace=None, cid=None):
        holder = await self.pool.acquire()
        tr = holder.transaction()
        await tr.start()
        await holder.execute("SELECT pg_advisory_xact_lock($1, $2)",
                             ds.LOCK_NAMESPACE if namespace is None else namespace, self.cid if cid is None else cid)
        return holder, tr

    async def test_lock_key_is_exact_per_conversation_and_separate_from_the_handoff_lock(self):
        """Codex 2a r2 Minor：鍵是（命名空間, 對話 id）雙 int4、不經雜湊——別的對話、建單鎖（4207）都不該擋住存回覆；
        只有同命名空間＋同對話才擋。"""
        self.assertNotEqual(ds.LOCK_NAMESPACE, ds.HANDOFF_LOCK_NAMESPACE)
        for namespace, cid, why in ((ds.LOCK_NAMESPACE, self.cid + 1, "別的對話的鎖"),
                                    (ds.HANDOFF_LOCK_NAMESPACE, self.cid, "同一條對話的建單鎖")):
            holder, tr = await self._hold_lock(namespace, cid)
            try:
                await asyncio.wait_for(self.store.save_message(self.cid, "assistant", "您好", model_used="smalltalk"), timeout=5)
            except asyncio.TimeoutError:
                self.fail(f"{why}擋住了這條對話存回覆——鎖鍵不是（命名空間, 對話 id）")
            finally:
                await tr.rollback()
                await self.pool.release(holder)
        holder, tr = await self._hold_lock()
        try:
            task = asyncio.create_task(self.store.save_message(self.cid, "assistant", "您好", model_used="smalltalk"))
            done, _ = await asyncio.wait({task}, timeout=1.0)
            self.assertFalse(done, "同命名空間＋同對話的鎖沒擋住")
        finally:
            await tr.rollback()
            await self.pool.release(holder)
        await asyncio.wait_for(task, timeout=10)

    async def _assistant_rows(self):
        async with self.pool.acquire() as conn:
            return await conn.fetch("SELECT id, model_used FROM messages WHERE conversation_id=$1 AND role='assistant' ORDER BY id",
                                    self.cid)

    async def test_saving_a_reply_waits_for_the_same_conversation_lock_as_the_state(self):
        """Codex 2a Major：回覆落庫與狀態推進若是兩個交易，鎖只保護後者，回覆順序沒人管。
        這條鎖定「存回覆本身就在鎖裡」：別人持鎖時，回覆一列都不能先出現。"""
        holder, tr = await self._hold_lock()
        try:
            task = asyncio.create_task(self.store.save_message(self.cid, "assistant", "您好", model_used="smalltalk"))
            done, _ = await asyncio.wait({task}, timeout=1.0)
            self.assertFalse(done, "持鎖期間 save_message 竟然完成了")
            self.assertEqual([], await self._assistant_rows(), "回覆先於鎖落庫——回覆與狀態不在同一個交易")
            # 等鎖期間別人先落地了一則：等鎖的那則回覆的 id 必須比它大。
            # 「同一交易、但先 INSERT 再取鎖」看起來也在鎖裡，可是 id 在等鎖前就配好了——
            # 誰先取到鎖誰先寫狀態，id 順序卻不跟著鎖走，「最新回覆」和「最新狀態」就對不上。
            async with self.pool.acquire() as other:
                probe = await other.fetchval(
                    "INSERT INTO messages (conversation_id, role, content, model_used) VALUES ($1,'assistant','插隊','probe') RETURNING id",
                    self.cid)
        finally:
            await tr.rollback()
            await self.pool.release(holder)
        await asyncio.wait_for(task, timeout=10)
        rows = await self._assistant_rows()
        self.assertEqual(2, len(rows))
        self.assertGreater(rows[-1]["id"], probe, "回覆的 id 在取到鎖之前就配好了——INSERT 必須在鎖之後")
        self.assertEqual("smalltalk", rows[-1]["model_used"])
        self.assertEqual("smalltalk", (await ds.load(self.pool, self.cid)).last_route)

    async def test_final_state_points_at_the_newest_reply_under_contention(self):
        """Codex 2a Minor：兩則回覆搶同一條對話，放鎖後不管誰先，最後的狀態都要對應 id 最大的那則回覆。"""
        holder, tr = await self._hold_lock()
        try:
            tasks = [asyncio.create_task(self.store.save_message(self.cid, "assistant", "產品介紹", model_used="qwen-grounded")),
                     asyncio.create_task(self.store.save_message(self.cid, "assistant", "哈哈", model_used="smalltalk"))]
            await asyncio.sleep(0.3)
        finally:
            await tr.rollback()
            await self.pool.release(holder)
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)
        rows = await self._assistant_rows()
        self.assertEqual(2, len(rows))
        self.assertEqual(rows[-1]["model_used"], (await ds.load(self.pool, self.cid)).last_route,
                         "最新決策狀態指向較舊的那則回覆")
        self.assertEqual(2, await self._rows())

    async def test_a_state_failure_never_loses_the_reply(self):
        """同一交易裡狀態那段炸了：savepoint 回滾狀態、回覆照樣落地、不丟例外、記一行 log。"""
        with mock.patch.object(ds, "advance", side_effect=RuntimeError("規則炸了")):
            with self.assertLogs("app.decision_state", level="ERROR"):
                await self.store.save_message(self.cid, "assistant", "您好", model_used="smalltalk")
        self.assertEqual(1, len(await self._assistant_rows()), "狀態失敗把顧客的回覆一起回滾掉了")
        self.assertEqual(0, await self._rows())
        self.assertEqual(ds.DecisionState(), await ds.load(self.pool, self.cid))
        # 交易沒被標成 aborted：下一則正常
        await self.store.save_message(self.cid, "assistant", "還在", model_used="smalltalk")
        self.assertEqual(1, await self._rows())

    async def test_state_never_leaks_into_the_model_context(self):
        await self.store.save_message(self.cid, "user", "你好")
        await self.store.save_message(self.cid, "assistant", "您好")
        await self.store.record_decision_turn(self.cid, message="你好", history=[], model_used="smalltalk")
        history = await self.store.get_history(self.cid, limit=12)
        self.assertEqual(["user", "assistant"], [m["role"] for m in history])
        self.assertFalse(any(ds.PREFIX in (m.get("content") or "") for m in history), "決策狀態漏進模型上下文")
        context = await self.store.get_context_history(self.cid, limit=12)
        self.assertFalse(any(ds.PREFIX in (m.get("content") or "") for m in context))

    async def test_service_mode_follows_the_open_ticket(self):
        self.assertEqual("bot", await self._mode(), "沒有工單＝機器人在服務")
        async with self.pool.acquire() as conn:
            hid = await conn.fetchval(
                "INSERT INTO handoffs (conversation_id, reason, transcript, lang) VALUES ($1, 'user_request', '', 'zh-TW') RETURNING id", self.cid)
        self.assertEqual("waiting", await self._mode(), "有工單沒人接＝排隊中")
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE handoffs SET assigned_session_id=$2, assigned_agent_name='小美' WHERE id=$1", hid, uuid.uuid4())
        self.assertEqual("human", await self._mode(), "有人接了＝真人在服務")
        s = await self.store.record_decision_turn(self.cid, message="再問一個", history=[], model_used="qwen-grounded")
        self.assertEqual(("human", "wait_human"), (s.service_mode, s.next_best_action))
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE handoffs SET resolved_at=NOW() WHERE id=$1", hid)
        self.assertEqual("bot", await self._mode(), "結案後回到機器人")

    async def test_concurrent_turns_do_not_overwrite_each_other(self):
        """Codex：讀、推進、寫分三次連線沒鎖，兩則訊息並發會用同一個前態算。要的是深度 2，不是 1。"""
        await asyncio.gather(
            self.store.record_decision_turn(self.cid, message="產品", history=[], model_used="local-menu"),
            self.store.record_decision_turn(self.cid, message="規格", history=[], model_used="local-menu"))
        self.assertEqual(2, (await ds.load(self.pool, self.cid)).route_depth, "並發兩輪互相蓋掉了")
        self.assertEqual(2, await self._rows())

    async def test_a_turn_waits_for_the_conversation_lock(self):
        """確定性版：別人先持有這條對話的 advisory lock，record_turn 必須被擋住；放鎖後才完成。
        （上面的 gather 版靠連線池的自然排序，拿掉鎖也常常剛好綠——這一條拿掉鎖一定紅。）"""
        holder = await self.pool.acquire()
        tr = holder.transaction()
        await tr.start()
        try:
            await holder.execute("SELECT pg_advisory_xact_lock($1, $2)", ds.LOCK_NAMESPACE, self.cid)
            task = asyncio.create_task(
                self.store.record_decision_turn(self.cid, message="產品", history=[], model_used="local-menu"))
            done, _ = await asyncio.wait({task}, timeout=1.0)
            self.assertFalse(done, "鎖被別人持有時 record_turn 竟然沒等——它沒有取這條對話的 advisory lock")
        finally:
            await tr.rollback()
            await self.pool.release(holder)
        s = await asyncio.wait_for(task, timeout=10)
        self.assertEqual(1, s.route_depth, "放鎖之後要正常完成")

    async def test_a_broken_stored_row_does_not_break_the_customer_path(self):
        async with self.pool.acquire() as conn:
            await conn.execute("INSERT INTO messages (conversation_id, role, content, model_used) VALUES ($1,'system',$2,$3)",
                               self.cid, ds.PREFIX + '{"route_depth": "x"}', ds.MODEL_TAG)
        self.assertEqual(ds.DecisionState(), await ds.load(self.pool, self.cid))
        s = await self.store.record_decision_turn(self.cid, message="產品介紹", history=[], model_used="local-menu")
        self.assertEqual(1, s.route_depth, "壞列之後要能從初始狀態繼續、而且寫得進新的有效狀態")
        self.assertEqual(s, await ds.load(self.pool, self.cid))

    async def test_missing_ticket_columns_degrade_to_bot_with_a_log_line(self):
        """005／041 沒套的資料庫：不炸、當 bot、記一行 error（部署前置條件缺了要看得見）。"""
        async with self.pool.acquire() as conn:
            await conn.execute("ALTER TABLE handoffs DROP COLUMN assigned_session_id")
        with self.assertLogs("app.decision_state", level="ERROR") as logs:
            self.assertEqual("bot", await self._mode())
        self.assertTrue(any("005" in line for line in logs.output))
        s = await self.store.record_decision_turn(self.cid, message="產品介紹", history=[], model_used="local-menu")
        self.assertEqual(("bot", 1), (s.service_mode, s.route_depth), "缺欄位時其餘欄位照常運作")

    async def test_record_turn_swallows_database_failure(self):
        class DeadPool:
            def acquire(self):
                raise RuntimeError("資料庫掛了")
        s = await ds.record_turn(DeadPool(), self.cid, message="x", history=[], route="local-menu")
        self.assertEqual(ds.DecisionState(), s, "旁路失敗要回初始狀態、不丟例外")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
