"""用量帳本：每一次呼叫外部供應商，都要留下一筆改不壞、算得準的帳。

這在驗什麼、為什麼重要：

`app/usage_ledger.py` 是「花了多少錢」的唯一真相來源。它的每一筆事件都要走完
`begin → mark_dispatched → succeed/fail` 這條路，而且中間的每一步都必須是
**資料庫層面**擋住的，不能只靠 Python 那邊記得檢查。理由很直接：

  * 少記一筆 = 帳目短少；重複記一筆 = 對客戶多收。兩邊都是錢的問題。
  * 這些事件同時是跨租戶隔離的邊界。一筆事件掛到別的租戶身上，
    等於把 A 品牌的用量算到 B 品牌頭上。
  * 供應商回傳的 request id、客戶的信箱這類原始字串不能落地，
    所以有雜湊格式與 PII 形狀的約束在擋。

上面這些沒有一項能用「讀 SQL 檔案找字串」驗出來——CHECK 約束寫在那裡但沒生效、
或是寫了卻永遠不會被觸發，字串比對都看不出來。所以這一組一定要交給真的 PostgreSQL
去 INSERT 一次，看它到底擋不擋。

這個檔案原本只有 `async def main()`，pytest 收集到 0 個測試，
等於上面整套保護從來沒有在任何一次 `verify.sh` 裡跑過。

寫入一律在隨機命名的隔離 schema 裡進行（見 tests/db_isolated_schema.py），
不碰正式資料表；沒有資料庫時的處置走共用閘門 tests/db_guard.py。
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
from app.usage_ledger import (
    UsageContext, UsageTransitionInvalid, begin, fail, mark_dispatched, succeed,
)

WHAT = "用量帳本的狀態機與跨租戶隔離，"


class UsageLedgerDatabaseTests(db_isolated_schema.IsolatedSchemaTestCase):
    WHAT = WHAT
    PREFIX = "qf_usage"
    POOL_MAX_SIZE = 8

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.pool.acquire() as conn:
            service = await conn.fetchval("SELECT id FROM services ORDER BY id LIMIT 1")
            self.tenant_a = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'ledger-a','Ledger A','{}') RETURNING id", service)
            self.tenant_b = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'ledger-b','Ledger B','{}') RETURNING id", service)
            self.conversation = await conn.fetchval(
                "INSERT INTO conversations(tenant_id,channel,external_user_id)"
                " VALUES($1,'web','ledger-user') RETURNING id", self.tenant_a)

    def context(self, **kwargs):
        return UsageContext(self.pool, self.tenant_a, uuid.uuid4(), self.conversation,
                            subject_kind="customer_chat", **kwargs)

    async def test_successful_call_is_recorded_once_and_never_double_counted(self):
        ctx = self.context()
        event = await begin(ctx, "llm_main", "deepseek", "requested-model")
        self.assertTrue(await mark_dispatched(ctx, event))
        self.assertTrue(await succeed(
            ctx, event, actual_model="actual-model", usage_state="reported",
            input_tokens=11, output_tokens=7, latency_ms=25, finish_reason="stop",
            provider_request_id="sensitive-id"))
        # 第二次結算必須是 no-op。會回 True 就代表同一次呼叫可以被記兩次帳。
        self.assertFalse(await succeed(ctx, event, usage_state="reported", input_tokens=99))
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM provider_usage_events WHERE id=$1", event)
        self.assertEqual(row["status"], "succeeded")
        self.assertEqual((row["input_tokens"], row["output_tokens"]), (11, 7))
        self.assertEqual(row["dispatch_status"], "dispatched")
        self.assertEqual(row["usage_state"], "reported")
        # 供應商的原始 request id 只能以雜湊形式落地。
        self.assertTrue(row["provider_request_id_hash"])
        self.assertNotIn("sensitive-id", row["provider_request_id_hash"])

    async def test_failed_call_is_recorded_as_failed(self):
        ctx = self.context()
        event = await begin(ctx, "llm_rewrite", "deepseek")
        self.assertTrue(await mark_dispatched(ctx, event))
        self.assertTrue(await fail(ctx, event, "timeout", latency_ms=100))

    async def test_cache_hit_must_not_pretend_it_called_a_provider(self):
        # 快取命中沒有真的送出請求，所以既不能標記已送出，也不能回報用量。
        # 這兩件事若做得成，帳面上就會多出根本沒發生的呼叫。
        ctx = self.context()
        event = await begin(ctx, "embedding_cache_lookup", "internal-cache", cache_hit=True)
        with self.assertRaises(UsageTransitionInvalid):
            await mark_dispatched(ctx, event)
        with self.assertRaises(UsageTransitionInvalid):
            await succeed(ctx, event, usage_state="reported", input_tokens=1)
        self.assertTrue(await succeed(ctx, event, usage_state="not_applicable", latency_ms=1))
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM provider_usage_events WHERE id=$1", event)
        self.assertEqual(row["dispatch_status"], "not_dispatched")
        self.assertEqual(row["usage_state"], "not_applicable")
        self.assertIsNone(row["input_tokens"])

    async def test_provider_that_reports_no_usage_is_recorded_as_not_reported(self):
        # 有些供應商就是不回 token 數。這種情況要如實記成 not_reported，
        # 不能塞 0 冒充有回報——那會讓成本統計看起來比實際便宜。
        ctx = self.context()
        event = await begin(ctx, "rerank_search", "provider", "rerank-model")
        self.assertTrue(await mark_dispatched(ctx, event))
        self.assertTrue(await succeed(ctx, event, usage_state="not_reported", latency_ms=8))
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM provider_usage_events WHERE id=$1", event)
        self.assertEqual(row["dispatch_status"], "dispatched")
        self.assertEqual(row["usage_state"], "not_reported")
        self.assertIsNone(row["input_tokens"])

    async def test_concurrent_finalizers_settle_exactly_one(self):
        # 同一筆事件被八條協程同時結算時，只能有一條成功。
        # 這是真的會發生的競態（重試 + 回呼），而且結果直接是帳目。
        ctx = self.context()
        event = await begin(ctx, "llm_main", "provider")
        self.assertTrue(await mark_dispatched(ctx, event))
        results = await asyncio.gather(*[
            succeed(ctx, event, usage_state="reported", input_tokens=value)
            for value in range(1, 9)
        ])
        self.assertEqual(sum(results), 1)
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM provider_usage_events WHERE id=$1", event)
        self.assertEqual(row["status"], "succeeded")
        self.assertTrue(1 <= row["input_tokens"] <= 8)

    async def test_transitions_out_of_order_are_refused(self):
        ctx = self.context()
        event = await begin(ctx, "llm_main", "provider")
        # 還沒送出就宣告成功＝憑空生出一筆用量。
        with self.assertRaises(UsageTransitionInvalid):
            await succeed(ctx, event, usage_state="reported", input_tokens=1)
        self.assertTrue(await mark_dispatched(ctx, event))
        # 已經送出了卻說「用量不適用」＝把真的花掉的錢藏起來。
        with self.assertRaises(UsageTransitionInvalid):
            await succeed(ctx, event, usage_state="not_applicable")


class UsageLedgerConstraintTests(db_isolated_schema.IsolatedSchemaTestCase):
    """這些是資料庫自己要擋的。即使有人繞過 app/usage_ledger.py 直接下 SQL 也一樣。"""

    WHAT = WHAT
    PREFIX = "qf_usage_ck"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.pool.acquire() as conn:
            service = await conn.fetchval("SELECT id FROM services ORDER BY id LIMIT 1")
            self.tenant_a = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'ck-a','CK A','{}') RETURNING id", service)
            self.tenant_b = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'ck-b','CK B','{}') RETURNING id", service)
            self.conversation = await conn.fetchval(
                "INSERT INTO conversations(tenant_id,channel,external_user_id)"
                " VALUES($1,'web','ck-user') RETURNING id", self.tenant_a)
            self.event = uuid.uuid4()
            await conn.execute(
                """INSERT INTO provider_usage_events
                   (id,request_id,tenant_id,conversation_id,operation,provider)
                   VALUES($1,$2,$3,$4,'llm_main','test')""",
                self.event, uuid.uuid4(), self.tenant_a, self.conversation)

    async def assertRejected(self, expected, sql, *params, message):
        async with self.pool.acquire() as conn:
            with self.assertRaises(expected, msg=message):
                await conn.execute(sql, *params)

    async def test_event_cannot_point_at_another_tenants_conversation(self):
        import asyncpg

        await self.assertRejected(
            asyncpg.ForeignKeyViolationError,
            """INSERT INTO provider_usage_events
               (id,request_id,tenant_id,conversation_id,operation,provider)
               VALUES($1,$2,$3,$4,'llm_main','test')""",
            uuid.uuid4(), uuid.uuid4(), self.tenant_b, self.conversation,
            message="B 租戶的事件掛到 A 租戶的對話上，等於把 A 的用量算到 B 頭上")

    async def test_event_cannot_point_at_another_tenants_parent_event(self):
        import asyncpg

        await self.assertRejected(
            asyncpg.ForeignKeyViolationError,
            """INSERT INTO provider_usage_events
               (id,request_id,parent_event_id,tenant_id,operation,provider)
               VALUES($1,$2,$3,$4,'llm_main','test')""",
            uuid.uuid4(), uuid.uuid4(), self.event, self.tenant_b,
            message="父事件也必須同租戶，否則成本樹會跨品牌串起來")

    async def test_subject_id_cannot_hold_raw_personal_data(self):
        import asyncpg

        await self.assertRejected(
            asyncpg.CheckViolationError,
            """INSERT INTO provider_usage_events
               (id,request_id,tenant_id,subject_kind,subject_id,operation,provider)
               VALUES($1,$2,$3,'admin_preview','person@example.com','llm_main','test')""",
            uuid.uuid4(), uuid.uuid4(), self.tenant_a,
            message="subject_id 只能放雜湊或 UUID，信箱這種原始 PII 不能落地")

    async def test_metadata_columns_reject_free_text(self):
        import asyncpg

        await self.assertRejected(
            asyncpg.CheckViolationError,
            """INSERT INTO provider_usage_events
               (id,request_id,tenant_id,subject_kind,operation,provider,finish_reason)
               VALUES($1,$2,$3,'raw customer','llm_main','test','raw exception')""",
            uuid.uuid4(), uuid.uuid4(), self.tenant_a,
            message="subject_kind / finish_reason 是列舉，塞進原始例外訊息會夾帶客戶內容")

    async def test_request_id_hash_must_look_like_a_hash(self):
        import asyncpg

        await self.assertRejected(
            asyncpg.CheckViolationError,
            """INSERT INTO provider_usage_events
               (id,request_id,tenant_id,operation,provider,provider_request_id_hash)
               VALUES($1,$2,$3,'llm_main','test',$4)""",
            uuid.uuid4(), uuid.uuid4(), self.tenant_a, "X" * 64,
            message="欄位名稱叫 hash 就必須真的是 hash，否則原始 id 可以直接塞進來")

    async def test_pending_event_cannot_claim_reported_usage(self):
        import asyncpg

        await self.assertRejected(
            asyncpg.CheckViolationError,
            """INSERT INTO provider_usage_events
               (id,request_id,tenant_id,operation,provider,status,usage_state,input_tokens)
               VALUES($1,$2,$3,'llm_main','test','succeeded','reported',1)""",
            uuid.uuid4(), uuid.uuid4(), self.tenant_a,
            message="沒有 dispatched 的成功事件卻帶著 token 數，是憑空多出來的帳")

    async def test_failed_event_cannot_be_left_undispatched(self):
        import asyncpg

        denies = 0
        for cache_hit in (True, False):
            async with self.pool.acquire() as conn:
                try:
                    await conn.execute(
                        """INSERT INTO provider_usage_events
                           (id,request_id,tenant_id,operation,provider,status,usage_state,
                            cache_hit,dispatch_status)
                           VALUES($1,$2,$3,'llm_main','test','failed','unknown',$4,'not_dispatched')""",
                        uuid.uuid4(), uuid.uuid4(), self.tenant_a, cache_hit)
                except asyncpg.CheckViolationError:
                    denies += 1
        self.assertEqual(denies, 2, "沒送出去的請求不可能失敗；這兩種寫法都要被擋")

    async def test_cache_lookup_cannot_be_marked_dispatched(self):
        import asyncpg

        await self.assertRejected(
            asyncpg.CheckViolationError,
            """INSERT INTO provider_usage_events
               (id,request_id,tenant_id,operation,provider,cache_hit,dispatch_status)
               VALUES($1,$2,$3,'embedding_cache_lookup','internal-cache',TRUE,'dispatched')""",
            uuid.uuid4(), uuid.uuid4(), self.tenant_a,
            message="快取命中不會送出請求，標成 dispatched 就是虛報一次呼叫")

    async def test_impossible_lifecycle_combinations_are_all_refused(self):
        import asyncpg

        invalid = (
            # (status, dispatch_status, finished_at 運算式, error_code)
            ("pending", "not_dispatched", None, "timeout"),    # 還沒開始就有錯誤碼
            ("succeeded", "dispatched", None, None),           # 成功了卻沒有結束時間
            ("succeeded", "dispatched", "NOW()", "timeout"),   # 成功了卻帶著錯誤碼
            ("failed", "dispatched", "NOW()", None),           # 失敗了卻沒有錯誤碼
            ("abandoned", "not_dispatched", None, None),       # 放棄了卻沒有結束時間
        )
        denies = 0
        for status, dispatch, finished_expr, error_code in invalid:
            async with self.pool.acquire() as conn:
                try:
                    await conn.execute(
                        f"""INSERT INTO provider_usage_events
                            (id,request_id,tenant_id,operation,provider,status,dispatch_status,
                             usage_state,input_tokens,finished_at,error_code)
                            VALUES($1,$2,$3,'llm_main','test',$4,$5,$6,$7,
                                   {finished_expr or 'NULL'},$8)""",
                        uuid.uuid4(), uuid.uuid4(), self.tenant_a, status, dispatch,
                        "reported" if status == "succeeded" else "unknown",
                        1 if status == "succeeded" else None, error_code)
                except asyncpg.CheckViolationError:
                    denies += 1
        self.assertEqual(denies, len(invalid),
                         "每一種自相矛盾的生命週期組合都要被資料庫擋下來")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
