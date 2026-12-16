"""後台試問的三道配額閘門：真的擋得住，而且問句本文不會落地。

這在驗什麼、為什麼重要：

後台的「試問一句」按鈕每按一次就是一次真的模型呼叫，也就是一次真的花費。
`app/admin_preview.py` 用三道配額擋住它：

  * 每個管理員每小時 20 次（`actor_hour`）
  * 每個品牌每天 100 次（`tenant_day`）
  * 同一品牌同時進行中最多 3 次（`tenant_busy`）

這三道全部是資料庫層的計數加上 advisory lock，因為它們要擋的正是「同時按很多次」。
只用 Python 的計數器在多個 worker 之下完全無效，而失效的樣子是帳單，不是錯誤訊息。
所以這一組一定要在真的 PostgreSQL 上用真的併發跑一次：

  * 逐次呼叫驗邊界值（第 20 次要過、第 21 次要擋）；
  * 併發呼叫驗鎖（五條同時進來只能有三條拿到名額）。

另外驗兩件隱私與副作用的事：
  * 問句只能以 sha256 落地，資料表裡不能留下本文——後台試問打的是真實顧客場景，
    管理員很可能貼上真的客訴內容。
  * 試問不可以污染營運資料：不建對話、不寫訊息、不進答案快取。
    否則測試用的假問句會混進客服報表與快取命中率裡。

這個檔案原本只有 `async def main()`，pytest 收集到 0 個測試，
所以上面整組保護從來沒有在任何一次 `verify.sh` 裡跑過。

原本的寫法直接在正式資料表建租戶、灌 100 多筆試問紀錄，跑完再自己 DELETE；
中途失敗就會留下殘骸。現在改成在隨機命名的隔離 schema 裡跑
（見 tests/db_isolated_schema.py），schema 在 tearDown 一定會被丟掉。
沒有資料庫時的處置走共用閘門 tests/db_guard.py。
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # 直接執行本檔時也找得到共用模組

import db_isolated_schema
from app.admin_preview import (
    ACTOR_HOURLY_LIMIT, TENANT_DAILY_LIMIT, TENANT_IN_FLIGHT_LIMIT, finish, reserve,
)

WHAT = "後台試問的每小時／每日／同時進行中三道配額，"

QUESTION = "測試產品功能"  # 六個字，剛好用來驗 question_length 記的是長度不是內容


class AdminPreviewQuotaTests(db_isolated_schema.IsolatedSchemaTestCase):
    WHAT = WHAT
    PREFIX = "qf_preview"
    POOL_MAX_SIZE = 12

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.pool.acquire() as conn:
            service = await conn.fetchval("SELECT id FROM services ORDER BY id LIMIT 1")
            self.tenant = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'preview-a','Preview A','{}') RETURNING id", service)
            self.tenant_b = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'preview-b','Preview B','{}') RETURNING id", service)

    async def _spend(self, actor: str, tenant_id: int | None = None):
        """用掉一個名額並立刻結束，讓它不佔用「同時進行中」的位子。"""
        request_id = uuid.uuid4()
        item = await reserve(self.pool, request_id, actor, None,
                             tenant_id or self.tenant, QUESTION)
        if item.allowed:
            await finish(self.pool, request_id, status="succeeded",
                         model_used="local-menu", latency_ms=0)
        return item

    async def test_actor_is_stopped_exactly_at_the_hourly_limit(self):
        actor = "actor-" + uuid.uuid4().hex
        results = [await self._spend(actor) for _ in range(ACTOR_HOURLY_LIMIT + 1)]
        self.assertEqual(sum(item.allowed for item in results), ACTOR_HOURLY_LIMIT,
                         f"每小時上限應該剛好放行 {ACTOR_HOURLY_LIMIT} 次")
        self.assertTrue(results[ACTOR_HOURLY_LIMIT - 1].allowed, "第 20 次不該被擋")
        self.assertFalse(results[ACTOR_HOURLY_LIMIT].allowed, "第 21 次必須被擋")
        self.assertEqual(results[ACTOR_HOURLY_LIMIT].reason, "actor_hour")

    async def test_actor_limit_cannot_be_escaped_by_switching_tenant(self):
        # 配額是綁在人身上的。換一個品牌就能繼續打，等於上限形同虛設。
        actor = "actor-" + uuid.uuid4().hex
        for _ in range(ACTOR_HOURLY_LIMIT):
            self.assertTrue((await self._spend(actor)).allowed)
        cross = await self._spend(actor, self.tenant_b)
        self.assertFalse(cross.allowed, "同一個人換品牌就能繞過每小時上限")
        self.assertEqual(cross.reason, "actor_hour")

    async def test_tenant_is_stopped_exactly_at_the_daily_limit(self):
        # 每個 actor 各用一次，避免先撞到每小時上限，才驗得到每日上限本身。
        for number in range(TENANT_DAILY_LIMIT):
            self.assertTrue((await self._spend(f"daily-{number}")).allowed)
        blocked = await self._spend("daily-overflow")
        self.assertFalse(blocked.allowed, f"品牌每日第 {TENANT_DAILY_LIMIT + 1} 次必須被擋")
        self.assertEqual(blocked.reason, "tenant_day")

    async def test_concurrent_requests_respect_the_in_flight_limit(self):
        # 這一項是唯一測得到 advisory lock 的：五條同時進來，只能有三條拿到名額。
        # 不 finish，讓它們留在 reserved 佔住位子。
        request_ids = [uuid.uuid4() for _ in range(5)]
        inflight = await asyncio.gather(*[
            reserve(self.pool, rid, f"busy-{index}", None, self.tenant_b, QUESTION)
            for index, rid in enumerate(request_ids)
        ])
        self.assertEqual(sum(item.allowed for item in inflight), TENANT_IN_FLIGHT_LIMIT,
                         "同時進行中的名額被超發了，表示併發下的計數沒有被鎖保護")
        self.assertEqual(sum(item.reason == "tenant_busy" for item in inflight),
                         5 - TENANT_IN_FLIGHT_LIMIT)
        for rid, item in zip(request_ids, inflight):
            if item.allowed:
                await finish(self.pool, rid, status="failed", error_code="TEST_TIMEOUT")
        async with self.pool.acquire() as conn:
            failed = await conn.fetchval(
                "SELECT count(*) FROM admin_preview_requests"
                " WHERE tenant_id=$1 AND status='failed' AND error_code='TEST_TIMEOUT'",
                self.tenant_b)
        self.assertEqual(failed, TENANT_IN_FLIGHT_LIMIT,
                         "失敗的試問要如實記成 failed，否則配額會被永久佔住")

    async def test_question_text_never_reaches_the_table(self):
        actor = "hash-" + uuid.uuid4().hex
        for _ in range(3):
            self.assertTrue((await self._spend(actor)).allowed)
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT question_hash,question_length,status FROM admin_preview_requests"
                " WHERE actor_key=$1", actor)
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertEqual(len(row["question_hash"]), 64)
            self.assertEqual(row["question_length"], len(QUESTION))
            self.assertEqual(row["status"], "succeeded")
            self.assertNotIn(QUESTION, row["question_hash"], "問句本文不可以留在資料表裡")

    async def test_preview_does_not_touch_business_data(self):
        async def counts():
            async with self.pool.acquire() as conn:
                return tuple(await conn.fetchrow(
                    "SELECT (SELECT count(*) FROM conversations)c,"
                    "       (SELECT count(*) FROM messages)m,"
                    "       (SELECT count(*) FROM handoffs)h,"
                    "       (SELECT count(*) FROM answer_cache)a"))

        before = await counts()
        actor = "isolated-" + uuid.uuid4().hex
        for _ in range(3):
            self.assertTrue((await self._spend(actor)).allowed)
        self.assertEqual(
            before, await counts(),
            "試問不可以建立對話、寫入訊息或進答案快取——測試用的假問句會混進客服報表")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
