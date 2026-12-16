# -*- coding: utf-8 -*-
"""知識熱點（/admin/gaps）：依欄位排序，交給真正的 PostgreSQL。

團隊 2026-09-11：「這一頁做好改成知識熱點，可以依照不同欄位去找排序。」

守的是：
    五個欄位都能排、兩個方向都對、點同一欄會反轉
    亂填的 sort／order 退回預設（次數多的在前），而且不會進到 SQL——ORDER BY 無法參數化，白名單是唯一防線
    排序連結保留目前的篩選（真缺口／全部、搜尋字）
"""
from __future__ import annotations

import pathlib
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import db_isolated_schema  # noqa: E402

from app import admin  # noqa: E402
from app.admin_auth import Actor  # noqa: E402

NOW = datetime.now(timezone.utc)
ADMIN = Actor(1, "boss", "總管", "admin", frozenset())


class KnowledgeHotspotsOnRealPostgres(db_isolated_schema.IsolatedSchemaTestCase):
    WHAT = "知識熱點的欄位排序（白名單、方向、保留篩選），"
    PREFIX = "qf_hotspots"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval("INSERT INTO services (slug, name) VALUES ('s', 's') RETURNING id")
            a = await conn.fetchval("INSERT INTO tenants (service_id, slug, name) VALUES ($1, 'alpha', 'A') RETURNING id", sid)
            b = await conn.fetchval("INSERT INTO tenants (service_id, slug, name) VALUES ($1, 'bravo', 'B') RETURNING id", sid)
            # 問句       品牌  次數  分數   最近幾小時前
            seed = [("運費怎麼算", a, 3, 0.10, 30),
                    ("保固多久", b, 1, 0.50, 1),
                    ("可以退貨嗎", a, 2, 0.30, 10)]
            for n, (question, tenant, times, score, hours_ago) in enumerate(seed):
                for i in range(times):
                    conv = await conn.fetchval(
                        "INSERT INTO conversations (tenant_id, channel, external_user_id) VALUES ($1, 'web', $2) RETURNING id",
                        tenant, f"u-{n}-{i}")
                    at = NOW - timedelta(hours=hours_ago, minutes=i)
                    await conn.execute(
                        "INSERT INTO messages (conversation_id, role, content, created_at) VALUES ($1, 'user', $2, $3)",
                        conv, question, at - timedelta(seconds=5))
                    await conn.execute(
                        "INSERT INTO messages (conversation_id, role, content, top_score, handoff_reason, created_at)"
                        " VALUES ($1, 'assistant', '轉真人', $2, 'low_score', $3)", conv, score, at)

    async def _render(self, **query):
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            pool=self.pool, tenants=SimpleNamespace(all=lambda: []))), cookies={})
        args = {"view": "focus", "q": "", "sort": "times", "order": "desc"}
        args.update(query)
        with patch.object(admin, "_authed", return_value=True), \
             patch.object(admin, "actor_from_token", return_value=ADMIN):
            response = await admin.gaps(request, csbot_admin="x", **args)
        return response.body.decode("utf-8")

    @staticmethod
    def _order(page):
        rows = re.findall(r"<tr><td>(alpha|bravo)</td><td>([^<]+)</td>", page)
        return [q for _t, q in rows]

    async def test_population(self):
        self.assertEqual(3, len(self._order(await self._render())), "種子資料沒進到畫面——量錯對象了")

    async def test_every_column_both_directions(self):
        want = {
            ("times", "desc"): ["運費怎麼算", "可以退貨嗎", "保固多久"],
            ("times", "asc"): ["保固多久", "可以退貨嗎", "運費怎麼算"],
            ("score", "desc"): ["保固多久", "可以退貨嗎", "運費怎麼算"],
            ("score", "asc"): ["運費怎麼算", "可以退貨嗎", "保固多久"],
            ("last", "desc"): ["保固多久", "可以退貨嗎", "運費怎麼算"],
            ("last", "asc"): ["運費怎麼算", "可以退貨嗎", "保固多久"],
        }
        for (key, direction), expected in want.items():
            with self.subTest(sort=key, order=direction):
                self.assertEqual(expected, self._order(await self._render(sort=key, order=direction)))
        brand_asc = self._order(await self._render(sort="tenant", order="asc"))
        self.assertEqual("保固多久", brand_asc[-1], "品牌 A→Z 時 bravo 應在最後")
        q_desc = self._order(await self._render(sort="question", order="desc"))
        self.assertEqual(sorted(q_desc, reverse=True), q_desc)

    async def test_garbage_sort_falls_back_and_never_reaches_sql(self):
        for bad in ("times; DROP TABLE messages", "1", "user_question", ""):
            with self.subTest(sort=bad):
                page = await self._render(sort=bad, order="sideways")
                self.assertEqual(["運費怎麼算", "可以退貨嗎", "保固多久"], self._order(page))
        async with self.pool.acquire() as conn:
            self.assertEqual(12, await conn.fetchval("SELECT count(*) FROM messages"), "資料表被動到了")

    async def test_header_links_toggle_and_keep_filters(self):
        page = await self._render(view="all", q="運", sort="times", order="desc")
        th = re.search(r"<th aria-sort='descending'><a href='([^']+)'", page)
        self.assertIsNotNone(th, "目前排序的欄位要標出來")
        link = th.group(1).replace("&amp;", "&")
        self.assertIn("sort=times", link)
        self.assertIn("order=asc", link, "點目前的欄位要反轉方向")
        self.assertIn("view=all", link, "排序時把「全部轉真人紀錄」的切換弄丟了")
        self.assertIn("q=", link, "排序時把搜尋字弄丟了")

    async def test_named_hotspots(self):
        page = await self._render()
        self.assertIn("<h2>知識熱點</h2>", page)
        self.assertIn("<title>知識熱點", page)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
