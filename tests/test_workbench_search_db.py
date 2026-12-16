# -*- coding: utf-8 -*-
"""工作台的搜尋條件，交給真正的 PostgreSQL 跑一次。

為什麼非要真資料庫不可：`tests/test_workbench_search.py` 用的是假連線，
而**假連線對 SQL 合不合法沒有任何意見**——把 `count(*) FILTER (WHERE TRUE AND …)`
寫成語法錯誤的東西，假連線照樣回傳漂亮的字典，15 條測試全綠。
2026-09-08 才剛因為同一種盲點吃過一次虧（刪掉唯一約束，1782 條全綠，
後台表單卻一次都存不進去）。

這一份不驗畫面、不驗篩選結果對不對，只驗一件事：
**這兩支查詢在真的資料庫上跑得起來，而且篩選真的作用在資料上。**
四種條件組合各跑一次（無條件／只有關鍵字／只有狀態／兩者都有），
因為佔位符的編號會隨條件浮動——編號錯了在假連線上看不出來。
"""
from __future__ import annotations

import pathlib
import sys
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import db_isolated_schema
from app import admin

NOW = datetime.now(timezone.utc)


class WorkbenchSearchOnRealPostgresTests(db_isolated_schema.IsolatedSchemaTestCase):
    WHAT = "工作台的搜尋與狀態快篩（SQL 跑不跑得起來），"
    PREFIX = "qf_wb_search"
    # 核心清單以外還需要的兩份：接手欄位（005）與顧客圖片（008）。
    # 工作台的查詢兩者都碰得到，少了任一份就不是「在跑真的查詢」。
    EXTRA_MIGRATIONS = ("005-agent-presence.sql", "041-handoff-actor-ids.sql", "008-media-management.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.pool.acquire() as conn:
            service_id = await conn.fetchval(
                "INSERT INTO services (slug, name) VALUES ('ut', '尋易') RETURNING id")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants (service_id, slug, name)"
                " VALUES ($1, 'uttec', '尋易') RETURNING id", service_id)
            for i, (external, text, resolved, claimed) in enumerate([
                ("u-1", "顧客：想問定位鞋墊怎麼買\n", False, False),
                ("u-2", "顧客：Ultra Tag App 連不上\n", False, True),
                ("u-3", "顧客：定位鞋墊的報價\n", True, True),
            ]):
                conv = await conn.fetchval(
                    "INSERT INTO conversations (tenant_id, channel, external_user_id)"
                    " VALUES ($1, 'line', $2) RETURNING id", self.tenant_id, external)
                await conn.execute(
                    "INSERT INTO handoffs (conversation_id, reason, transcript, lang,"
                    " created_at, resolved_at, assigned_session_id, assigned_agent_name)"
                    " VALUES ($1, 'user_request', $2, 'zh-TW', $3, $4, $5, $6)",
                    conv, text, NOW - timedelta(hours=10 - i),
                    NOW if resolved else None,
                    "11111111-1111-1111-1111-111111111111" if claimed else None,
                    "小美" if claimed else None)
            # 再塞滿一頁以上的填充單。少了這一批，總數只有 3 張＝永遠 1 頁，
            # 於是「分頁跟著篩選走」那條在**沒有實作的情況下也會過**——
            # 2026-09-09 的蓄意違規證實過：把 listed_total 改回 all_total，
            # 那條測試照樣綠。全部設成「處理中」，才不會動到另外兩條狀態測試的數字。
            for i in range(25):
                conv = await conn.fetchval(
                    "INSERT INTO conversations (tenant_id, channel, external_user_id)"
                    " VALUES ($1, 'line', $2) RETURNING id", self.tenant_id, f"filler-{i}")
                await conn.execute(
                    "INSERT INTO handoffs (conversation_id, reason, transcript, lang,"
                    " created_at, assigned_session_id, assigned_agent_name)"
                    " VALUES ($1, 'user_request', $2, 'zh-TW', $3, $4, '小美')",
                    conv, f"顧客：填充用的第 {i} 個問題\n", NOW - timedelta(hours=100 + i),
                    "11111111-1111-1111-1111-111111111111")
            self.total_tickets = 28

    async def _render(self, **kw):
        async def _no_events(ids):
            return {}

        async def _nobody_online(tenant_ids):
            return []

        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(
                pool=self.pool,
                store=SimpleNamespace(handoff_events=_no_events,
                                      online_agents=_nobody_online),
                tenants=SimpleNamespace(all=lambda: [SimpleNamespace(id=self.tenant_id)]))),
            cookies={})
        with patch.object(admin, "_authed", return_value=True), \
             patch.object(admin, "actor_from_token",
                          return_value=SimpleNamespace(role="admin",
                                                       tenant_ids={self.tenant_id})), \
             patch.object(admin, "_allowed", return_value=True):
            response = await admin.handoffs(request, csbot_admin="x", **kw)
        return response.body.decode("utf-8")

    async def test_every_filter_combination_is_valid_sql(self):
        """四種組合都要真的跑起來。語法錯的話這裡是 PostgresSyntaxError，不是斷言失敗。"""
        for kw in ({}, {"q": "鞋墊"}, {"status": "waiting"},
                   {"q": "鞋墊", "status": "done"}):
            with self.subTest(**kw):
                html = await self._render(**kw)
                self.assertIn("線上客服工作台", html)

    async def test_the_keyword_really_narrows_the_list(self):
        """母體先立起來，再證明它變小了——而且少掉的正是不含關鍵字的那一張。"""
        everything = await self._render()
        self.assertEqual(20, everything.count("<article class='ticket"),
                         "母體大於一頁，所以第一頁應該剛好滿 20 張")
        narrowed = await self._render(q="鞋墊")
        self.assertEqual(2, narrowed.count("<article class='ticket"))
        self.assertNotIn("Ultra Tag App 連不上", narrowed)

    async def test_the_status_filter_really_narrows_the_list(self):
        waiting = await self._render(status="waiting")
        self.assertEqual(1, waiting.count("<article class='ticket"))
        self.assertIn("定位鞋墊怎麼買", waiting)
        done = await self._render(status="done")
        self.assertEqual(1, done.count("<article class='ticket"))
        self.assertIn("定位鞋墊的報價", done)

    async def test_both_filters_intersect(self):
        both = await self._render(q="鞋墊", status="done")
        self.assertEqual(1, both.count("<article class='ticket"))
        self.assertIn("定位鞋墊的報價", both)

    async def test_a_keyword_that_matches_nothing_gives_the_filtered_empty_state(self):
        html = await self._render(q="這四個字不存在")
        self.assertEqual(0, html.count("<article class='ticket"))
        self.assertIn("這個條件下沒有工單", html)
        # 母體有 28 張，空狀態要說出來——否則看的人會以為整個庫是空的。
        self.assertIn(f"共有 {self.total_tickets} 張工單", html)

    async def test_the_page_count_follows_the_filter(self):
        """分頁看的是篩過之後的數量。若照舊用全部張數算，會多出走不到的空白頁。

        28 張全部＝2 頁；符合「鞋墊」的只有 2 張＝1 頁。
        用 all_total 算的話這裡會出現一個點進去空無一物的「下一頁」。
        """
        self.assertIn("page=2", await self._render(), "母體本來就該有第 2 頁")
        html = await self._render(q="鞋墊")
        self.assertNotIn("page=2", html)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
