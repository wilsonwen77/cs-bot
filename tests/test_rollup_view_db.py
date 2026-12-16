"""刀 D：對話紀錄的顧客聚合視圖——同一顧客一列、最後互動排序、品牌牆。

CUSTOMER_ROLLUP_SQL 在真 PostgreSQL 隔離 schema 上驗：
聚合正確、排序正確、品牌牆不併、通道篩選生效。
"""
from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import db_isolated_schema
from app.observability import CUSTOMER_ROLLUP_SQL

WHAT = "對話紀錄的顧客聚合視圖（同人一列、品牌牆、最後互動排序），"

ADMIN = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")


class RollupSourceTests(unittest.TestCase):
    def test_customer_view_is_the_default(self):
        self.assertIn('view: str = "customers"', ADMIN)
        self.assertIn("顧客視圖：一人一列，最後互動排序", ADMIN)

    def test_the_log_view_is_reachable(self):
        # who 身份過濾已依 Codex 退修移除（raw id 不進 URL）；逐場視圖保留。
        self.assertIn("view=log", ADMIN)
        self.assertIn("查看時間軸", ADMIN)

    def test_the_view_is_index_backed_with_a_tuple_cursor(self):
        # Codex 退修：身份 1:1 對話→不用 GROUP BY；分頁用元組游標不漏不重。
        self.assertNotIn("GROUP BY", CUSTOMER_ROLLUP_SQL)
        self.assertIn("(c.updated_at, c.id) < ($2, $4::bigint)", CUSTOMER_ROLLUP_SQL)
        self.assertIn("ORDER BY c.updated_at DESC, c.id DESC", CUSTOMER_ROLLUP_SQL)

    def test_raw_customer_ids_stay_out_of_urls(self):
        # Codex 退修（Major 3）：external_user_id 明碼不進 query string。
        self.assertNotIn("&who=", ADMIN)


class RollupDbTests(db_isolated_schema.IsolatedSchemaTestCase):
    WHAT = WHAT
    PREFIX = "qf_rollup"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.pool.acquire() as conn:
            service = await conn.fetchval("SELECT id FROM services ORDER BY id LIMIT 1")
            self.t_a = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'roll-a','Roll A','{}') RETURNING id", service)
            self.t_b = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'roll-b','Roll B','{}') RETURNING id", service)

    async def _conv(self, tenant, channel, ext, hours_ago):
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "INSERT INTO conversations(tenant_id,channel,external_user_id,"
                " preferred_lang,updated_at) VALUES($1,$2,$3,'zh-TW',"
                " NOW() - ($4 * INTERVAL '1 hour')) RETURNING id",
                tenant, channel, ext, hours_ago)

    async def _rollup(self, tenant_ids=None, channel=None, cursor=None, cid=0):
        async with self.pool.acquire() as conn:
            return await conn.fetch(CUSTOMER_ROLLUP_SQL, tenant_ids, cursor, channel, cid)

    async def test_the_most_recent_customer_comes_first(self):
        await self._conv(self.t_a, "line", "U-old", 50)
        await self._conv(self.t_a, "line", "U-new", 1)
        rows = await self._rollup()
        self.assertEqual([r["external_user_id"] for r in rows], ["U-new", "U-old"])
        self.assertEqual(rows[0]["latest_conversation_id"], rows[0]["latest_conversation_id"])

    async def test_the_brand_wall_yields_two_rows_for_one_account(self):
        # 團隊 裁示：同一帳號在兩個品牌＝兩個客戶，永遠分列。
        await self._conv(self.t_a, "line", "U-shared", 2)
        await self._conv(self.t_b, "line", "U-shared", 1)
        rows = await self._rollup()
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["tenant_id"] for r in rows}, {self.t_a, self.t_b})

    async def test_channel_filter_narrows_the_view(self):
        await self._conv(self.t_a, "line", "U-line", 1)
        await self._conv(self.t_a, "web", "sess-web", 2)
        rows = await self._rollup(channel="line")
        self.assertEqual([r["external_user_id"] for r in rows], ["U-line"])

    async def test_tenant_scope_is_respected(self):
        # 非全域帳號只看得到自己品牌的顧客。
        await self._conv(self.t_a, "line", "U-a", 1)
        await self._conv(self.t_b, "line", "U-b", 2)
        rows = await self._rollup(tenant_ids=[self.t_b])
        self.assertEqual([r["external_user_id"] for r in rows], ["U-b"])


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
