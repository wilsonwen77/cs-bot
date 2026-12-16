# -*- coding: utf-8 -*-
"""D3 步驟 2b：決策狀態終於有人讀了（app/decision_policy.py）。真 PostgreSQL。

守的是：
    真的用累積下來的狀態決定這一輪（不是拿假物件擺個樣子）
    真人接手時整個讓路——而且是**當場查工單**，不信上一輪寫進狀態的 service_mode
      （Codex 2b 設計審 #4：真人可能在兩句話之間接手）
    沒有 pool／沒有對話 id／讀取失敗 → 回 None ＝「這一輪照舊」，不是崩潰
    只有目標認得出來又停在服務路線上才算在服務路線中
"""
from __future__ import annotations

import pathlib
import sys
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import decision_policy as dp  # noqa: E402
from app import decision_state as ds  # noqa: E402
from app.store import Store  # noqa: E402


class DecideRules(unittest.TestCase):
    """純函式：狀態＋誰在服務 → 調整。"""

    def test_a_goal_plus_depth_is_what_counts_as_on_a_service_route(self):
        on_route = ds.DecisionState(current_goal="quote", route_depth=2, next_best_action="answer")
        self.assertTrue(dp.decide(on_route, "bot").skip_menu_fallback)

        no_goal = ds.DecisionState(current_goal="", route_depth=3, next_best_action="answer")
        self.assertFalse(dp.decide(no_goal, "bot").skip_menu_fallback,
                         "一直問不相干的東西（有深度沒目標）正是該回總選單的情況")
        no_depth = ds.DecisionState(current_goal="quote", route_depth=0, next_best_action="answer")
        self.assertFalse(dp.decide(no_depth, "bot").skip_menu_fallback)
        unknown_goal = ds.DecisionState(current_goal="unknown", route_depth=2)
        self.assertFalse(dp.decide(unknown_goal, "bot").skip_menu_fallback)

    def test_leaving_the_service_route_ends_the_adjustment_even_if_the_goal_survives(self):
        """目標與成熟度會跨越離題保留（2a 的規則），所以只看目標會誤判。

        Codex r1 Major 的同一族問題：顧客離題之後，深度歸零就是離開了。
        """
        left = ds.DecisionState(current_goal="quote", route_depth=0, next_best_action="collect_contact")
        self.assertFalse(dp.decide(left, "bot").skip_menu_fallback, dp.decide(left, "bot").reason)

    def test_the_policy_has_no_other_switches(self):
        """本刀只做一件事。設計草稿裡的「高意圖捷徑」沒做（核心那段文案不會原樣送到顧客，
        要先定契約），所以 Policy 上不該有一個沒人用的欄位在那裡看起來像做了。"""
        self.assertEqual({"skip_menu_fallback", "reason"}, set(dp.Policy.__dataclass_fields__))

    def test_a_human_on_the_case_turns_everything_off(self):
        state = ds.DecisionState(current_goal="quote", route_depth=4, next_best_action="quote")
        for mode in ("human", "waiting"):
            policy = dp.decide(state, mode)
            self.assertFalse(policy.skip_menu_fallback, mode)
            self.assertIn(mode, policy.reason)


class DecisionPolicyOnRealPostgres(IsolatedSchemaTestCase):
    WHAT = "決策政策讀真狀態、當場查工單"
    PREFIX = "decision_policy"
    # service_mode 讀 handoffs.assigned_session_id
    EXTRA_MIGRATIONS = ("005-agent-presence.sql", "041-handoff-actor-ids.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval("INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id", f"dp-{stamp}", "s")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id", f"dp{stamp}", "品牌", sid)
        self.store = Store(self.pool)
        conv = await self.store.get_or_create_conversation(self.tenant_id, "web", f"web-{stamp}")
        self.cid = conv["id"]

    async def _talk_into_a_service_route(self):
        """走真的存回覆路徑累積狀態：兩輪接地回答，目標＝報價。"""
        await self.store.save_message(self.cid, "user", "我們機構想知道鞋墊多少錢")
        await self.store.save_message(self.cid, "assistant", "這邊為您說明方案", model_used="pro")
        await self.store.save_message(self.cid, "user", "那有幾種")
        await self.store.save_message(self.cid, "assistant", "共有三種", model_used="pro")

    async def test_two_service_turns_make_the_bot_stop_bouncing_to_the_menu(self):
        blank = await dp.resolve(self.pool, self.cid)
        self.assertFalse(blank.skip_menu_fallback, "還沒講話就不該有任何調整")
        await self._talk_into_a_service_route()
        state = await ds.load(self.pool, self.cid)
        self.assertEqual(2, state.route_depth)

        policy = await dp.resolve(self.pool, self.cid)
        self.assertTrue(policy.skip_menu_fallback, policy.reason)
        self.assertIn("depth=2", policy.reason)

    async def test_a_ticket_created_after_the_last_turn_is_seen_immediately(self):
        """Codex 2b 設計審 #4：狀態裡的 service_mode 是上一輪寫的。
        真人在這兩句話之間接手，這一輪就要讓路——所以工單是當場查的。"""
        await self._talk_into_a_service_route()
        self.assertTrue((await dp.resolve(self.pool, self.cid)).skip_menu_fallback)
        self.assertEqual("bot", (await ds.load(self.pool, self.cid)).service_mode)

        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO handoffs(conversation_id, reason, transcript, lang, assigned_session_id)"
                " VALUES($1,$2,$3,$4,$5)",
                self.cid, "user_request", "顧客：想報價", "zh-TW", uuid.uuid4())

        policy = await dp.resolve(self.pool, self.cid)
        self.assertFalse(policy.skip_menu_fallback, "真人接手了，機器人這一輪不該有任何小聰明")
        self.assertIn("human", policy.reason)
        self.assertEqual("bot", (await ds.load(self.pool, self.cid)).service_mode,
                         "狀態本身沒被改寫——證明剛才那個判斷是當場查的，不是讀狀態")

    async def test_an_unassigned_ticket_is_waiting_and_also_stands_down(self):
        await self._talk_into_a_service_route()
        async with self.pool.acquire() as conn:
            await conn.execute("INSERT INTO handoffs(conversation_id, reason, transcript, lang) VALUES($1,$2,$3,$4)",
                               self.cid, "user_request", "顧客：想報價", "zh-TW")
        policy = await dp.resolve(self.pool, self.cid)
        self.assertFalse(policy.skip_menu_fallback)
        self.assertIn("waiting", policy.reason)

    async def test_a_ticket_table_we_cannot_read_means_no_adjustment_at_all(self):
        """Codex r1 Major：查不到工單不等於「沒有真人」。

        `_service_mode` 在記狀態時會把查詢失敗當成 bot（少記一輪無所謂），但這裡是要
        **改變這一輪的回答**——「不確定」必須等於「不調整」，不能讓舊狀態繼續生效。
        用真的資料庫把工單表換名字（等同 005／041 沒套）來證明。
        """
        await self._talk_into_a_service_route()
        self.assertTrue((await dp.resolve(self.pool, self.cid)).skip_menu_fallback, "前提：這時候本來會調整")
        async with self.pool.acquire() as conn:
            await conn.execute("ALTER TABLE handoffs RENAME TO handoffs_hidden")
        try:
            with self.assertLogs("app.decision_policy", level="ERROR"):
                self.assertIsNone(await dp.resolve(self.pool, self.cid), "讀不到工單就該回 None＝照舊")
        finally:
            async with self.pool.acquire() as conn:
                await conn.execute("ALTER TABLE handoffs_hidden RENAME TO handoffs")

    async def test_no_pool_no_conversation_and_a_broken_read_all_mean_business_as_usual(self):
        self.assertIsNone(await dp.resolve(None, self.cid), "沒有 pool（後台試問、暖機）→ 照舊")
        self.assertIsNone(await dp.resolve(self.pool, None), "沒有對話 id → 照舊")

        class ExplodingPool:
            def acquire(self):
                raise RuntimeError("pool 壞了")

        with self.assertLogs("app.decision_policy", level="ERROR"):
            self.assertIsNone(await dp.resolve(ExplodingPool(), self.cid),
                              "讀不到狀態要照舊回答，不能讓顧客收不到回覆")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
