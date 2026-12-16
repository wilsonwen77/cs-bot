# -*- coding: utf-8 -*-
"""接上引擎之後，一筆排隊中的工作真的會被推進；卡住的用量真的會被清掉。

## 為什麼要真的資料庫

`app/background_jobs.py` 的每一步保護都寫在 SQL 裡：租約 fencing、清單封存、
狀態轉移觸發器、embedding 維度檢查。假的連線池對這些一句話都不會說——
它只會把每個 `execute` 都當成成功，於是「worker 有沒有真的推進那筆工作」
在假物件上永遠是綠的。

所以這一檔在隔離 schema 裡套用真的 `sql/013`，用真的資料造一筆排隊中的工作，
再讓 `run_worker_once` 跑一輪，問的是**資料庫裡的那一列變成什麼樣子**。

## 這裡不驗什麼

不驗發布。接上的範圍只到 embedding：工作被推進到 `validating` 就停手，
後面的 indexing / publishing / finish 還沒有人接。所以下面的斷言是
「停在 validating」，不是「已完成」——把還沒做的事寫成通過，比不做更糟。

## 突變怎麼驗

把 `app/background_worker.py` 的 `run_worker_once` 裡那一段
`await process_embedding_stage(...)` 換成一個**假裝成功的回傳值**
（`EmbeddingStageResult(total=2, processed=2, provider_events=2, ...)`），
紅的必須是 `test_one_tick_moves_a_queued_job_through_embedding` 的
「工作沒有被推進到下一個階段（實際 stage=preparing）」。

這個突變是刻意挑的：它讓每一個「看回傳值」的斷言都照樣綠，只有真的去查
資料庫那一列的斷言會紅。2026-09-07 實測結果就是這樣，紅的只有那一條。
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import time
import unittest
import uuid
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # 直接執行本檔時也找得到共用模組

import db_isolated_schema  # noqa: E402

from app.background_import import submit_prepared_import_job  # noqa: E402
from app.background_jobs import (  # noqa: E402
    claim, fingerprint, next_embedding_job, plan_staging_total, stage_item, submit,
)
from app.background_worker import run_worker_once  # noqa: E402
from app.usage_ledger import UsageContext, begin, reclaim_stale_loop  # noqa: E402

WHAT = "背景工作 worker 會不會把排隊中的工作推進、以及卡住的用量事件會不會被回收，"

# 真的維度。`sql/013` 的 background_provider_embedding_valid() 硬性要求 1024 個元素，
# 用短向量會紅在約束上，而不是紅在被驗的行為上。
DIMENSION = 1024


class BackgroundWorkerLoopDatabaseTests(db_isolated_schema.IsolatedSchemaTestCase):
    WHAT = WHAT
    PREFIX = "qf_bgloop"
    POOL_MAX_SIZE = 6
    EXTRA_MIGRATIONS = ("013-background-provider-jobs.sql",)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.pool.acquire() as conn:
            service = await conn.fetchval("SELECT id FROM services ORDER BY id LIMIT 1")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'bgloop','背景工作測試品牌','{}') RETURNING id", service)
        self.embed_calls: list[str] = []

    async def embed_provider(self, text: str) -> list[float]:
        """替身供應商。只記下被要到哪一段文字，回一個合法維度的向量。

        替身在這裡是對的：要驗的是「工作有沒有被推進」，不是 BGE 算得準不準，
        而且真的打 embedding 服務會讓這條測試依賴一台外部主機。
        """
        self.embed_calls.append(text)
        return [0.001 * (len(text) % 7)] * DIMENSION

    async def _queued_job_with_sealed_chunks(self, chunks: list[str]) -> uuid.UUID:
        """造一筆「排隊中、已封存分段」的工作——worker 唯一該撿的形狀。

        走的是正式送件路徑（`submit_prepared_import_job`），送完之後它會持有租約。
        接著把租約時間改成過去，模擬「上一個行程送到一半就死了」——這正是
        `recover_expired` 存在的理由，也讓這一輪連回收帶處理一起驗到。
        """
        prepared = await submit_prepared_import_job(
            self.pool, tenant_id=self.tenant_id, kind="qa_import",
            source_identity=f"manual://bgloop-{uuid.uuid4().hex[:8]}",
            chunks=chunks, request_id=uuid.uuid4())
        self.assertTrue(prepared.claimed, "前置條件沒成立：送件時沒有拿到租約")
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE background_provider_jobs SET lease_expires_at=NOW()-INTERVAL '1 minute'"
                " WHERE id=$1 AND tenant_id=$2", prepared.job_id, self.tenant_id)
        return prepared.job_id

    async def _job_row(self, job_id):
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                "SELECT status,stage,completed_units,total_units FROM background_provider_jobs"
                " WHERE id=$1 AND tenant_id=$2", job_id, self.tenant_id)

    async def test_one_tick_moves_a_queued_job_through_embedding(self):
        """一輪 worker：回收過期租約 → 撿起工作 → 算完每一段 → 推進到 validating。"""
        chunks = ["第一段：退貨要幾天", "第二段：門市可以自取嗎"]
        job_id = await self._queued_job_with_sealed_chunks(chunks)

        before = await self._job_row(job_id)
        self.assertEqual("preparing", before["stage"],
                         "前置條件沒成立：這筆工作應該還停在 preparing")

        tick = await run_worker_once(
            self.pool, embed_provider=self.embed_provider,
            worker_id=uuid.uuid4(), lease_seconds=60)

        self.assertEqual("processed", tick.outcome,
                         f"worker 這一輪沒有處理任何工作：{tick}")
        self.assertEqual(job_id, tick.job_id)
        self.assertEqual(1, tick.requeued_leases,
                         "過期的租約沒有被回收，那筆工作根本進不了佇列")
        self.assertEqual(2, tick.stage_result.total)
        self.assertEqual(2, tick.stage_result.provider_events,
                         f"沒有為每一段開用量事件：{tick.stage_result}")

        after = await self._job_row(job_id)
        self.assertEqual("running", after["status"])
        self.assertEqual("validating", after["stage"],
                         f"工作沒有被推進到下一個階段（實際 stage={after['stage']}）")
        self.assertEqual(2, after["completed_units"])
        self.assertEqual(2, after["total_units"])

        async with self.pool.acquire() as conn:
            staged = await conn.fetch(
                "SELECT item_no,embedding_state,embedding IS NOT NULL AS has_vector"
                " FROM background_provider_job_staging WHERE job_id=$1 AND tenant_id=$2"
                " ORDER BY item_no", job_id, self.tenant_id)
            events = await conn.fetch(
                "SELECT status,operation,subject_kind,dispatch_status FROM provider_usage_events"
                " WHERE tenant_id=$1 AND subject_id=$2::text", self.tenant_id, str(job_id))

        self.assertEqual(["artifact_ready", "artifact_ready"],
                         [row["embedding_state"] for row in staged],
                         "有段落沒有拿到向量，工作卻被當成做完了")
        self.assertTrue(all(row["has_vector"] for row in staged),
                        "段落標成 artifact_ready 但向量欄是空的")
        self.assertEqual(chunks, self.embed_calls,
                         "送去算向量的內容跟暫存的段落對不起來")
        self.assertEqual(2, len(events), f"用量事件數量不對：{[dict(r) for r in events]}")
        for row in events:
            self.assertEqual("succeeded", row["status"])
            self.assertEqual("dispatched", row["dispatch_status"])
            self.assertEqual("embedding_import", row["operation"])
            self.assertEqual("import", row["subject_kind"])

    async def test_worker_leaves_unsealed_jobs_to_whoever_is_still_staging_them(self):
        """拒絕面：段落已經進來、但清單還沒封存的工作不准撿。

        這個形狀在真實世界是這樣來的：送件端分段分到一半（staging 有東西了、
        還沒封存）行程就掛了，`recover_expired` 把它放回排隊中。它跟
        「可以做的工作」外觀幾乎一樣——一樣是 queued、一樣有段落待處理。

        差別在於**清單還沒定案**。worker 這時候撿走它會做兩件壞事：
        搶掉送件端稍後的 claim，以及對一份還可能再長大的內容開始花錢算向量。

        （刻意造出「有段落」的狀態：完全沒有段落的工作本來就會被另一個條件擋掉，
        用那種資料驗這一條，等於把封存守則拿掉也照樣綠。實測過，會綠。）
        """
        job_id = await submit(
            self.pool, tenant_id=self.tenant_id, kind="qa_import",
            idempotency_key=fingerprint("qa_import", "manual://still-staging"),
            request_id=uuid.uuid4(), source_payload={"chunk_count": 2})
        stager = uuid.uuid4()
        lease = await claim(self.pool, job_id=job_id, tenant_id=self.tenant_id,
                            worker_id=stager, lease_seconds=900)
        self.assertIsNotNone(lease, "前置條件沒成立：造資料時拿不到租約")
        self.assertTrue(await plan_staging_total(
            self.pool, job_id=job_id, tenant_id=self.tenant_id, worker_id=stager,
            lease_token=lease.lease_token, expected_total=2))
        self.assertTrue(await stage_item(
            self.pool, job_id=job_id, tenant_id=self.tenant_id, worker_id=stager,
            lease_token=lease.lease_token, item_no=0, content="分了一半的第一段"))
        # 分段做到一半就斷線：租約過期，工作被回收成排隊中，清單仍未封存。
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE background_provider_jobs SET lease_expires_at=NOW()-INTERVAL '1 minute'"
                " WHERE id=$1 AND tenant_id=$2", job_id, self.tenant_id)
            await conn.execute(
                "UPDATE background_provider_jobs SET status='queued',stage='queued',"
                "lease_owner=NULL,lease_token=NULL,lease_expires_at=NULL"
                " WHERE id=$1 AND tenant_id=$2", job_id, self.tenant_id)
            row = await conn.fetchrow(
                "SELECT j.status,i.manifest_sealed_at,"
                " (SELECT count(*) FROM background_provider_job_staging s"
                "   WHERE s.job_id=j.id AND s.tenant_id=j.tenant_id) AS staged"
                " FROM background_provider_jobs j"
                " JOIN background_provider_job_inputs i"
                "   ON i.job_id=j.id AND i.tenant_id=j.tenant_id"
                " WHERE j.id=$1", job_id)
        self.assertEqual("queued", row["status"], "前置條件沒成立：這筆工作應該在排隊中")
        self.assertIsNone(row["manifest_sealed_at"], "前置條件沒成立：清單不該已經封存")
        self.assertEqual(1, row["staged"], "前置條件沒成立：應該已經有段落進來了")

        self.assertIsNone(await next_embedding_job(self.pool),
                          "worker 撿走了還在分段中的工作，送件端的 claim 會落空")

        tick = await run_worker_once(
            self.pool, embed_provider=self.embed_provider,
            worker_id=uuid.uuid4(), lease_seconds=60)
        self.assertEqual("idle", tick.outcome, f"worker 不該有事做，卻做了：{tick}")
        self.assertEqual([], self.embed_calls, "沒有工作可做，卻呼叫了供應商")

    async def test_finished_embedding_work_is_not_picked_up_again(self):
        """做完 embedding 的工作不會被重撿。

        沒有這一條的話，停在 validating 的工作會在租約過期後被回收成排隊中、
        再被撿起來重跑一次，attempt_count 一路灌大，log 每 30 秒吵一次，
        而實際上什麼都沒有前進。
        """
        job_id = await self._queued_job_with_sealed_chunks(["只有一段"])
        first = await run_worker_once(
            self.pool, embed_provider=self.embed_provider,
            worker_id=uuid.uuid4(), lease_seconds=60)
        self.assertEqual("processed", first.outcome)

        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE background_provider_jobs SET lease_expires_at=NOW()-INTERVAL '1 minute'"
                " WHERE id=$1 AND tenant_id=$2", job_id, self.tenant_id)

        second = await run_worker_once(
            self.pool, embed_provider=self.embed_provider,
            worker_id=uuid.uuid4(), lease_seconds=60)
        self.assertEqual("idle", second.outcome,
                         f"已經算完向量的工作又被撿了一次：{second}")
        self.assertEqual(1, len(self.embed_calls),
                         f"同一段內容被送去算了不只一次：{self.embed_calls}")


class UsageReclaimLoopDatabaseTests(db_isolated_schema.IsolatedSchemaTestCase):
    """卡住的 pending 用量事件會被迴圈標成 abandoned；還在飛的不准動。"""

    WHAT = "用量台帳回收迴圈會不會清掉卡住的 pending 事件，"
    PREFIX = "qf_reclaim"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.pool.acquire() as conn:
            service = await conn.fetchval("SELECT id FROM services ORDER BY id LIMIT 1")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'reclaim','回收測試品牌','{}') RETURNING id", service)
            self.conversation_id = await conn.fetchval(
                "INSERT INTO conversations(tenant_id,channel,external_user_id)"
                " VALUES($1,'web','reclaim-user') RETURNING id", self.tenant_id)

    def context(self):
        return UsageContext(self.pool, self.tenant_id, uuid.uuid4(), self.conversation_id,
                            subject_kind="customer_chat")

    async def _status(self, event_id):
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT status FROM provider_usage_events WHERE id=$1", event_id)

    async def test_the_loop_abandons_stuck_events_and_spares_the_ones_still_in_flight(self):
        stuck = await begin(self.context(), "llm_main", "deepseek")
        fresh = await begin(self.context(), "llm_main", "deepseek")
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE provider_usage_events SET started_at=NOW()-INTERVAL '40 minutes'"
                " WHERE id=$1", stuck)

        app = SimpleNamespace(state=SimpleNamespace(pool=self.pool))
        # 間隔給一小時：這條測的是「第一輪有沒有真的做事」，不是排程準不準。
        task = asyncio.create_task(
            reclaim_stale_loop(app, interval_seconds=3600, older_than_minutes=15))
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if await self._status(stuck) == "abandoned":
                    break
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.assertEqual("abandoned", await self._status(stuck),
                         "卡了 40 分鐘的 pending 事件沒有被回收——"
                         "它會一直留在報表裡，看起來就像那次呼叫從來沒發生過")
        self.assertEqual("pending", await self._status(fresh),
                         "剛開始、還在飛的事件被誤殺了：那等於把成功的呼叫記成不明")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
