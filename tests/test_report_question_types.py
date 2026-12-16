# -*- coding: utf-8 -*-
"""日週月報表：依品牌、依問題類型（團隊 2026-09-11「日周月報表 應該是針對品牌與問題性排列」）。

守的是：
    每一種選單答案都歸得進一個大類（新答案沒歸類會掉進「其他選單」，這條會紅）
    分類：同品牌占比加起來 100%、品牌 A→Z、同品牌次數多的在前
    真 PostgreSQL：品牌牆——只管一個品牌的人看不到別家的類型與次數；手改網址選別家品牌也一樣
    選品牌是走 SQL 條件（tenant_ids），不是撈完再挑
    類型報表與 CSV 只有類型與次數，沒有任何一句顧客原文
    主表依品牌排：同品牌的日子排在一起
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import db_isolated_schema  # noqa: E402
from app import admin, line_menu  # noqa: E402
from app.admin_auth import Actor  # noqa: E402

SECRET = "我的電話是0912345678請回電"


class CategoryMapTests(unittest.TestCase):
    def test_every_menu_answer_has_a_category(self):
        self.assertGreater(len(line_menu.REPLIES), 40, "選單答案表讀錯了——量錯對象")
        missing = sorted(set(line_menu.REPLIES) - set(admin._KIND_CATEGORY))
        self.assertEqual(missing, [], f"這些選單答案沒有歸到任何問題類型：{missing}")

    def test_a_kind_is_in_exactly_one_category(self):
        seen: dict[str, str] = {}
        for label, kinds in admin._QUESTION_CATEGORIES:
            for kind in kinds:
                self.assertNotIn(kind, seen, f"{kind} 同時在「{seen.get(kind)}」與「{label}」")
                seen[kind] = label

    def test_classify_groups_and_orders(self):
        rows = [
            {"slug": "b", "name": "B 品牌", "content": "發票", "times": 2},
            {"slug": "a", "name": "A 品牌", "content": "產品", "times": 3},
            {"slug": "a", "name": "A 品牌", "content": "sml尺寸", "times": 1},
            {"slug": "a", "name": "A 品牌", "content": "付款方式", "times": 5},
            {"slug": "a", "name": "A 品牌", "content": "今天天氣真好想出去走走但我不知道要去哪裡", "times": 2},
        ]
        out = admin._classify_questions(rows)
        self.assertEqual([(r["name"], r["category"], r["times"]) for r in out], [
            ("A 品牌", "付款、發票、配送、退換", 5),
            ("A 品牌", "產品與規格", 4),           # 產品 3 ＋ 尺寸 1 合在同一類
            ("A 品牌", admin._FREE_QUESTION, 2),
            ("B 品牌", "付款、發票、配送、退換", 2),
        ])
        self.assertEqual(["45%", "36%", "18%"], [r["share"] for r in out if r["slug"] == "a"])


class KpiOrderTests(unittest.TestCase):
    def test_rows_of_one_brand_stay_together(self):
        base = {"conversations": 1, "customer_messages": 1, "handoffs": 0, "resolved": 0, "backlog": 0,
                "first_response_median_sec": None, "handle_avg_sec": None}
        rows = [dict(base, period=date(2026, 9, d), slug=s, name=n)
                for d, s, n in ((3, "b", "B 品牌"), (3, "a", "A 品牌"), (2, "b", "B 品牌"), (2, "a", "A 品牌"))]

        class Conn:
            async def fetch(self, sql, *args):
                return rows if sql is admin.REPORTS_SQL else []

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            pool=SimpleNamespace(acquire=lambda: Conn()))))
        with patch.object(admin, "_authed", return_value=True), \
             patch.object(admin, "actor_from_token", return_value=SimpleNamespace(role="admin", tenant_ids=set())):
            body = asyncio.run(admin.reports_page(request, period="day", csbot_admin="x")).body.decode("utf-8")
        table = body.split("指標（近 180 天", 1)[1]
        order = [(table.index(f"2026-09-0{d}</td><td><b>{n}"), n, d)
                 for d, n in ((3, "A 品牌"), (2, "A 品牌"), (3, "B 品牌"), (2, "B 品牌"))]
        self.assertEqual(sorted(order), order, "同一個品牌的日子要排在一起、新的在前")


class FakeTenant:
    def __init__(self, id_, name, slug):
        self.id, self.name, self.slug = id_, name, slug


class QuestionTypesOnRealPostgres(db_isolated_schema.IsolatedSchemaTestCase):
    WHAT = "報表的問題類型分頁（品牌牆、品牌切換、不外洩原文）"
    PREFIX = "qf_qtypes"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval("INSERT INTO services (slug, name) VALUES ('s', 's') RETURNING id")
            self.a = await conn.fetchval("INSERT INTO tenants (service_id, slug, name) VALUES ($1, 'alpha', 'A 品牌') RETURNING id", sid)
            self.b = await conn.fetchval("INSERT INTO tenants (service_id, slug, name) VALUES ($1, 'bravo', 'B 品牌') RETURNING id", sid)
            for tenant, texts in ((self.a, ["產品", "產品", "付款方式", SECRET]), (self.b, ["發票", "退貨"])):
                conv = await conn.fetchval(
                    "INSERT INTO conversations (tenant_id, channel, external_user_id) VALUES ($1, 'web', $2) RETURNING id",
                    tenant, f"u{tenant}")
                for text in texts:
                    await conn.execute("INSERT INTO messages (conversation_id, role, content) VALUES ($1, 'user', $2)",
                                       conv, text)
        self.tenants = [FakeTenant(self.a, "A 品牌", "alpha"), FakeTenant(self.b, "B 品牌", "bravo")]

    def _request(self):
        return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            pool=self.pool, tenants=SimpleNamespace(all=lambda: list(self.tenants)))), cookies={})

    async def _page(self, actor, **query):
        with patch.object(admin, "_authed", return_value=True), \
             patch.object(admin, "actor_from_token", return_value=actor):
            response = await admin.reports_page(self._request(), csbot_admin="x", **query)
        return response.body.decode("utf-8")

    async def test_admin_sees_both_brands_and_no_customer_text(self):
        body = await self._page(Actor(1, "boss", "總管", "admin", frozenset()), view="types")
        self.assertIn("A 品牌", body)
        self.assertIn("B 品牌", body)
        self.assertIn("產品與規格", body)
        self.assertIn("付款、發票、配送、退換", body)
        self.assertNotIn(SECRET, body, "類型報表不能印出顧客原文")
        self.assertNotIn("0912345678", body)

    async def test_brand_wall_for_a_single_brand_supervisor(self):
        sup = Actor(2, "sup", "主管", "supervisor", frozenset({self.a}))
        body = await self._page(sup, view="types")
        self.assertIn("A 品牌", body)
        self.assertNotIn("B 品牌", body, "只管 A 品牌的人看到 B 品牌的類型統計")
        forged = await self._page(sup, view="types", brand=str(self.b))
        self.assertNotIn("B 品牌", forged, "手改網址選別家品牌，牆不能破")

    async def test_brand_filter_narrows_in_sql(self):
        boss = Actor(1, "boss", "總管", "admin", frozenset())
        body = await self._page(boss, view="types", brand=str(self.b))
        section = body.split("顧客問題類型", 1)[1]
        self.assertIn("B 品牌", section)
        self.assertNotIn("A 品牌", section)
        self.assertIn("aria-current=\"true\">B 品牌", body, "選中的品牌要標出來")

    async def test_types_csv_has_categories_not_text(self):
        with patch.object(admin, "_authed", return_value=True), \
             patch.object(admin, "actor_from_token", return_value=Actor(1, "boss", "總管", "admin", frozenset())):
            response = await admin.reports_csv(self._request(), dataset="types", period="day", csbot_admin="x")
        text = response.body.decode("utf-8").lstrip("﻿")
        self.assertTrue(text.startswith("品牌代碼,品牌,問題類型,次數,占該品牌"), text[:80])
        self.assertIn("產品與規格", text)
        self.assertNotIn(SECRET, text)

    async def test_a_big_brand_cannot_crowd_out_a_small_one(self):
        """Codex r5 Minor：全站一起取前 N 種講法時，大品牌會把小品牌整個擠出去。"""
        n = admin._QUESTION_TYPE_PER_BRAND + 100
        async with self.pool.acquire() as conn:
            conv = await conn.fetchval("SELECT id FROM conversations WHERE tenant_id=$1", self.a)
            await conn.execute(
                "INSERT INTO messages (conversation_id, role, content)"
                " SELECT $1, 'user', '長句' || g || '號' FROM generate_series(1, $2) g", conv, n)
            for _ in range(3):  # 讓大品牌每一種講法的次數都 ≥ 小品牌那一句，全站排名時小品牌必定墊底
                await conn.execute(
                    "INSERT INTO messages (conversation_id, role, content)"
                    " SELECT $1, 'user', '長句' || g || '號' FROM generate_series(1, $2) g", conv, n)
        body = await self._page(Actor(1, "boss", "總管", "admin", frozenset()), view="types")
        section = body.split("顧客問題類型", 1)[1]
        self.assertIn("B 品牌", section, "小品牌被大品牌的講法擠出去了")
        self.assertIn(admin._LONG_TAIL, section, "沒進前 N 種的講法要誠實列出來")
        tail = admin._classify_questions([
            {"slug": "a", "name": "A 品牌", "content": "產品", "times": 3, "brand_total": 10}])
        self.assertEqual([("產品與規格", 3, "30%"), (admin._LONG_TAIL, 7, "70%")],
                         [(r["category"], r["times"], r["share"]) for r in tail])

    def test_the_sql_carries_the_brand_wall(self):
        self.assertIn("tenant_id = ANY($1::int[])", admin._QUESTION_TYPE_SQL)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
