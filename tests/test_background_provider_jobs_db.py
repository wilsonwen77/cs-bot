"""背景匯入工作：同一批知識只能被處理一次，而且中途斷掉要接得回去。

這在驗什麼、為什麼重要：

`app/background_jobs.py` 與 `app/background_import.py` 管的是知識庫的批次匯入。
這種工作會跑很久、會被重試、會有多個 worker 同時搶，所以它的每一個保護都是
「併發下才會現形」的那種——用假資料或字串比對驗不出來，一定要真的資料庫加真的併發：

  * **去重**：同一份來源送 50 次只能產生一個工作，否則同一批知識會被匯入很多遍。
  * **租約與 fencing token**：20 個 worker 搶同一個工作只能有一個拿到；
    租約過期後原本那個 worker 就算回來了也不能再寫（拿的是舊 token）。
    這一條錯了，兩個 worker 會同時寫同一批資料。
  * **清單封存（manifest sealing）**：分段清單一旦封存就不可改。
    封存後還能塞東西進來，等於發布出去的內容跟當初驗過的內容不是同一份。
  * **跨租戶隔離**：工作、暫存段落、用量事件三者的租戶必須一致。
  * **繞過 API 直接下 SQL 也要被擋**：這些保護寫成資料庫的觸發器與約束，
    所以測試會刻意用原生 SQL 去改狀態、偽造封存、刪掉已封存的資料，確認全部被拒絕。
  * **舊版 schema 升級路徑**：先建一份舊結構再套遷移檔，確認升得上去且約束齊全。

整份情境是一條有先後順序的長劇本（後面的步驟要用到前面產生的工作與租約），
所以這裡維持單一情境不拆散——拆開會讓每一步都得重造前置狀態，
反而容易在重造的過程中把驗的東西弄鬆。

這個檔案原本只有 `async def main()`，pytest 收集到 0 個測試，
所以上面整套保護從來沒有在任何一次 `verify.sh` 裡跑過（雖然直接執行是會過的）。
底下的 `BackgroundProviderJobsDatabaseTests` 就是把它接到 pytest 上，內容一字未改。

所有讀寫都在隨機命名的隔離 schema 裡進行，跑完 `DROP SCHEMA CASCADE`，
不會把遷移檔裝到正式 schema 上；沒有資料庫時的處置走共用閘門 tests/db_guard.py。
"""
from __future__ import annotations
import asyncio
from pathlib import Path
import re
import sys
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 直接執行本檔時也找得到 db_guard

import db_guard
import db_isolated_schema
from app.background_jobs import (
    advance, attach_event, begin_embedding_stage, chunk_manifest_hash, claim,
    complete_artifact_for_job, expected_staged_total, fail_safe, fingerprint, list_staged_embedding_items,
    mark_dispatched_for_job, plan_staging_total, recover_expired, seal_staging_manifest,
    stage_item, submit,
)
from app.background_import import (
    _best_effort_requeue,
    prepared_import_fingerprint,
    submit_prepared_import_job,
)
from app.usage_ledger import UsageContext, mark_dispatched


def database_url():
    # 交給共用閘門解析，讓「DATABASE_URL 從哪來」在所有資料庫測試裡只有一種答案。
    url = db_guard.database_url()
    if not url:
        raise RuntimeError("DATABASE_URL_REQUIRED")
    return url


WHAT = "背景匯入工作的去重、租約 fencing、清單封存與跨租戶隔離，"


async def main(intentional: bool = False):
    import asyncpg
    conn = await asyncpg.connect(database_url())
    schema = "qf_bg_" + uuid.uuid4().hex[:12]
    old_schema = "qf_bg_old_" + uuid.uuid4().hex[:12]
    pool = None
    try:
        sql = (ROOT / "sql" / "013-background-provider-jobs.sql").read_text(encoding="utf-8")
        sql = re.sub(r"^\s*(BEGIN|COMMIT);\s*$", "", sql, flags=re.MULTILINE)
        # 遷移檔用 `SELECT 1 FROM pg_constraint WHERE conname='xxx'` 判斷約束加過了沒，
        # 但約束名稱在整個資料庫裡是全域的、不分 schema。只要**任何**一個 schema 裡
        # 有同名約束（例如另一個測試的隔離 schema，或上一次被中斷的執行留下的殘骸），
        # 這些 ALTER TABLE 就會被靜靜跳過，於是這裡少了 background_provider_jobs_id_tenant_unique，
        # 後面的複合外鍵建不起來，測試紅在一個跟程式完全無關的地方。
        # 實測會這樣：先在別的 schema 建一個同名約束，這個檔案立刻就掛。
        # 這裡把判斷限定在當前 schema，讓行為等同於在一個全新的資料庫上跑。
        sql = db_isolated_schema.scope_constraint_checks(sql)
        await conn.execute(f'CREATE SCHEMA "{old_schema}"')
        await conn.execute(f'SET search_path TO "{old_schema}"')
        await conn.execute("CREATE TABLE tenants(id INT PRIMARY KEY)")
        await conn.execute("CREATE TABLE admin_users(id INT PRIMARY KEY)")
        await conn.execute("""CREATE TABLE provider_usage_events(
          id UUID, tenant_id INT, status TEXT, dispatch_status TEXT,
          subject_kind TEXT, subject_id TEXT, operation TEXT,
          cache_hit BOOLEAN NOT NULL DEFAULT FALSE,
          usage_state TEXT NOT NULL DEFAULT 'unknown',
          latency_ms INT,
          finished_at TIMESTAMPTZ,
          UNIQUE(id,tenant_id))""")
        await conn.execute("""CREATE TABLE background_provider_jobs(
          id UUID PRIMARY KEY,
          tenant_id INT NOT NULL REFERENCES tenants(id),
          kind TEXT NOT NULL,
          idempotency_key CHAR(64) NOT NULL,
          status TEXT NOT NULL DEFAULT 'queued',
          stage TEXT NOT NULL DEFAULT 'queued',
          request_id UUID NOT NULL,
          created_by_admin_id INT REFERENCES admin_users(id),
          lease_owner UUID,
          lease_expires_at TIMESTAMPTZ,
          attempt_count INT NOT NULL DEFAULT 0,
          completed_units INT NOT NULL DEFAULT 0,
          total_units INT,
          error_code TEXT,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          started_at TIMESTAMPTZ,
          updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          finished_at TIMESTAMPTZ
        )""")
        await conn.execute(sql)
        await conn.execute(sql)
        old_constraints = {row["conname"] for row in await conn.fetch(
            """SELECT conname FROM pg_constraint
               WHERE conrelid='background_provider_jobs'::regclass""")}
        assert {
            "background_jobs_lease_check",
            "background_jobs_retry_check",
            "background_jobs_candidate_receipt_hash_check",
            "background_provider_jobs_id_tenant_unique",
        }.issubset(old_constraints)
        await conn.execute(f'DROP SCHEMA "{old_schema}" CASCADE')
        old_schema = ""
        await conn.execute(f'CREATE SCHEMA "{schema}"')
        await conn.execute(f'SET search_path TO "{schema}"')
        await conn.execute("CREATE TABLE tenants(id INT PRIMARY KEY)")
        await conn.execute("CREATE TABLE admin_users(id INT PRIMARY KEY)")
        await conn.execute("""CREATE TABLE provider_usage_events(
          id UUID, tenant_id INT, status TEXT, dispatch_status TEXT,
          subject_kind TEXT, subject_id TEXT, operation TEXT,
          cache_hit BOOLEAN NOT NULL DEFAULT FALSE,
          usage_state TEXT NOT NULL DEFAULT 'unknown',
          latency_ms INT,
          finished_at TIMESTAMPTZ,
          UNIQUE(id,tenant_id))""")
        await conn.execute(sql)
        await conn.execute(sql)
        columns = {row["column_name"] for row in await conn.fetch(
            """SELECT column_name FROM information_schema.columns
               WHERE table_schema=$1 AND table_name='background_provider_jobs'""",
            schema)}
        assert {"lease_token", "retry_reason_code", "candidate_receipt_hash"}.issubset(columns)
        await conn.execute("INSERT INTO tenants VALUES(1),(2)")
        await conn.close()
        conn = None
        pool = await asyncpg.create_pool(database_url(), min_size=1, max_size=12,
                                         server_settings={"search_path": schema})
        prepared_worker = uuid.uuid4()
        prepared = await submit_prepared_import_job(
            pool,
            tenant_id=1,
            kind="markdown_import",
            source_identity="manual://prepared-c2f-revision-1",
            chunks=["第一段內容", "第二段內容"],
            request_id=uuid.uuid4(),
            worker_id=prepared_worker,
        )
        assert prepared.claimed
        assert prepared.worker_id == prepared_worker
        assert prepared.lease_token
        assert prepared.total_chunks == 2
        async with pool.acquire() as db:
            prepared_row = await db.fetchrow("""SELECT j.stage,j.status,i.expected_total,
              i.chunk_manifest_hash,i.manifest_sealed_at IS NOT NULL AS sealed,
              i.source_payload
              FROM background_provider_jobs j
              JOIN background_provider_job_inputs i
                ON i.job_id=j.id AND i.tenant_id=j.tenant_id
              WHERE j.id=$1 AND j.tenant_id=1""", prepared.job_id)
            staged_rows = await db.fetch("""SELECT item_no,content_text
              FROM background_provider_job_staging
              WHERE job_id=$1 AND tenant_id=1 ORDER BY item_no""",
              prepared.job_id)
        assert dict(prepared_row)["stage"] == "preparing"
        assert dict(prepared_row)["status"] == "running"
        assert dict(prepared_row)["expected_total"] == 2
        assert dict(prepared_row)["chunk_manifest_hash"] == prepared.manifest_hash
        assert dict(prepared_row)["sealed"] is True
        assert "manual://prepared-c2f-revision-1" not in str(dict(prepared_row)["source_payload"])
        assert [(row["item_no"], row["content_text"]) for row in staged_rows] == [
            (0, "第一段內容"), (1, "第二段內容")
        ]
        prepared_items = await begin_embedding_stage(
            pool,
            job_id=prepared.job_id,
            tenant_id=1,
            worker_id=prepared.worker_id,
            lease_token=prepared.lease_token,
        )
        assert [item.content for item in prepared_items] == ["第一段內容", "第二段內容"]
        prepared_duplicate = await submit_prepared_import_job(
            pool,
            tenant_id=1,
            kind="markdown_import",
            source_identity="manual://prepared-c2f-revision-1",
            chunks=["第一段內容", "第二段內容"],
            request_id=uuid.uuid4(),
        )
        assert prepared_duplicate.job_id == prepared.job_id
        assert not prepared_duplicate.claimed
        partial_source = "manual://prepared-c2f-partial-resume"
        partial_chunks = ["殘留第一段", "補上的第二段"]
        partial_job = await submit(
            pool,
            tenant_id=1,
            kind="markdown_import",
            idempotency_key=prepared_import_fingerprint(
                "markdown_import", partial_source, partial_chunks),
            request_id=uuid.uuid4(),
            source_payload={"source_identity_hash": "legacy-partial"},
        )
        partial_worker = uuid.uuid4()
        partial_claim = await claim(pool, job_id=partial_job, tenant_id=1,
                                    worker_id=partial_worker)
        assert partial_claim
        assert await plan_staging_total(pool, job_id=partial_job, tenant_id=1,
                                        worker_id=partial_worker,
                                        lease_token=partial_claim.lease_token,
                                        expected_total=2)
        assert await stage_item(pool, job_id=partial_job, tenant_id=1,
                                worker_id=partial_worker,
                                lease_token=partial_claim.lease_token,
                                item_no=0, content=partial_chunks[0])
        async with pool.acquire() as db:
            await db.execute("""UPDATE background_provider_jobs SET
              lease_expires_at=NOW()-INTERVAL '1 second'
              WHERE id=$1 AND tenant_id=1""", partial_job)
        assert await recover_expired(pool) == (1, 0)
        resumed = await submit_prepared_import_job(
            pool,
            tenant_id=1,
            kind="markdown_import",
            source_identity=partial_source,
            chunks=partial_chunks,
            request_id=uuid.uuid4(),
        )
        assert resumed.job_id == partial_job
        assert resumed.claimed
        async with pool.acquire() as db:
            resumed_rows = await db.fetch("""SELECT item_no,content_text
              FROM background_provider_job_staging
              WHERE job_id=$1 AND tenant_id=1 ORDER BY item_no""",
              partial_job)
            resumed_input = await db.fetchrow("""SELECT expected_total,
              chunk_manifest_hash,manifest_sealed_at IS NOT NULL AS sealed
              FROM background_provider_job_inputs
              WHERE job_id=$1 AND tenant_id=1""", partial_job)
        assert [(row["item_no"], row["content_text"]) for row in resumed_rows] == [
            (0, partial_chunks[0]), (1, partial_chunks[1])
        ]
        assert dict(resumed_input) == {
            "expected_total": 2,
            "chunk_manifest_hash": resumed.manifest_hash,
            "sealed": True,
        }
        transient_source = "manual://prepared-c2f-transient-requeue"
        transient_chunks = ["暫時性錯誤後重跑第一段", "暫時性錯誤後重跑第二段"]
        transient_job = await submit(
            pool,
            tenant_id=1,
            kind="markdown_import",
            idempotency_key=prepared_import_fingerprint(
                "markdown_import", transient_source, transient_chunks),
            request_id=uuid.uuid4(),
            source_payload={"source_identity_hash": "transient"},
        )
        transient_worker = uuid.uuid4()
        transient_claim = await claim(pool, job_id=transient_job, tenant_id=1,
                                      worker_id=transient_worker)
        assert transient_claim
        assert await _best_effort_requeue(
            pool,
            job_id=transient_job,
            tenant_id=1,
            worker_id=transient_worker,
            lease_token=transient_claim.lease_token,
        )
        transient_resumed = await submit_prepared_import_job(
            pool,
            tenant_id=1,
            kind="markdown_import",
            source_identity=transient_source,
            chunks=transient_chunks,
            request_id=uuid.uuid4(),
        )
        assert transient_resumed.job_id == transient_job
        assert transient_resumed.claimed
        async with pool.acquire() as db:
            transient_state = await db.fetchrow("""SELECT j.status,j.stage,
              i.chunk_manifest_hash,i.manifest_sealed_at IS NOT NULL AS sealed
              FROM background_provider_jobs j
              JOIN background_provider_job_inputs i
                ON i.job_id=j.id AND i.tenant_id=j.tenant_id
              WHERE j.id=$1 AND j.tenant_id=1""", transient_job)
        assert dict(transient_state) == {
            "status": "running",
            "stage": "preparing",
            "chunk_manifest_hash": transient_resumed.manifest_hash,
            "sealed": True,
        }
        key = fingerprint("qa_import", "revision-1")
        ids = await asyncio.gather(*[
            submit(pool, tenant_id=1, kind="qa_import", idempotency_key=key,
                   request_id=uuid.uuid4()) for _ in range(50)
        ])
        assert len(set(ids)) == 1
        workers = [uuid.uuid4() for _ in range(20)]
        claims = await asyncio.gather(*[
            claim(pool, job_id=ids[0], tenant_id=1, worker_id=w) for w in workers
        ])
        assert sum(c is not None for c in claims) == 1
        assert await claim(pool, job_id=ids[0], tenant_id=2, worker_id=uuid.uuid4()) is None
        winner = next(c for c in claims if c is not None)
        assert await plan_staging_total(pool, job_id=ids[0], tenant_id=1,
                                        worker_id=winner.lease_owner,
                                        lease_token=winner.lease_token,
                                        expected_total=1)
        async with pool.acquire() as db:
            event = uuid.uuid4()
            await db.execute("""INSERT INTO provider_usage_events
              (id,tenant_id,status,dispatch_status,subject_kind,subject_id,operation) VALUES(
              $1,1,'pending','dispatched','import',$2,'embedding_import')""", event, str(ids[0]))
            await db.execute("""INSERT INTO background_provider_job_staging
              (job_id,tenant_id,item_no,content_text,content_hash,embedding_state,embedding_event_id)
              VALUES($1,1,0,'candidate',$2,'event_reserved',$3)""",
              ids[0], "a" * 64, event)
            mismatch = False
            try:
                foreign_event = uuid.uuid4()
                await db.execute("""INSERT INTO provider_usage_events
                  (id,tenant_id,status,dispatch_status,subject_kind,subject_id,operation) VALUES(
                  $1,2,'pending','dispatched','import',$2,'embedding_import')""",
                  foreign_event, str(ids[0]))
                await db.execute("""INSERT INTO background_provider_job_staging
                  (job_id,tenant_id,item_no,content_text,content_hash,embedding_state,embedding_event_id)
                  VALUES($1,2,1,'candidate',$2,'event_reserved',$3)""",
                  ids[0], "a" * 64, foreign_event)
            except asyncpg.PostgresError:
                mismatch = True
            assert mismatch
            await db.execute("""UPDATE background_provider_jobs SET
              lease_expires_at=NOW()-INTERVAL '1 second'
              WHERE id=$1 AND tenant_id=1 AND lease_owner=$2""", ids[0], winner.lease_owner)
        queued, blocked = await recover_expired(pool)
        assert queued == 0 and blocked == 1
        async with pool.acquire() as db:
            state = await db.fetchval("SELECT status FROM background_provider_jobs WHERE id=$1", ids[0])
            assert state == "blocked_manual"
        # Same worker reclaim receives a new fencing token; the old coroutine stays denied.
        fence_job = await submit(pool, tenant_id=1, kind="markdown_import",
                                 idempotency_key=fingerprint("markdown_import", "fence"),
                                 request_id=uuid.uuid4(), source_payload={"text": "safe", "expected_total": 1})
        same_worker = uuid.uuid4()
        old = await claim(pool, job_id=fence_job, tenant_id=1, worker_id=same_worker)
        async with pool.acquire() as db:
            await db.execute("UPDATE background_provider_jobs SET lease_expires_at=NOW()-INTERVAL '1 second' WHERE id=$1", fence_job)
        assert await recover_expired(pool) == (1, 0)
        fresh = await claim(pool, job_id=fence_job, tenant_id=1, worker_id=same_worker)
        assert old and fresh and old.lease_token != fresh.lease_token
        assert not await advance(pool, job_id=fence_job, tenant_id=1, worker_id=same_worker,
                                 lease_token=old.lease_token, stage="embedding", completed_units=0)
        assert await plan_staging_total(pool, job_id=fence_job, tenant_id=1,
                                        worker_id=same_worker,
                                        lease_token=fresh.lease_token,
                                        expected_total=1)
        assert await stage_item(pool, job_id=fence_job, tenant_id=1, worker_id=same_worker,
                                lease_token=fresh.lease_token, item_no=0, content="safe")
        assert await seal_staging_manifest(pool, job_id=fence_job, tenant_id=1,
                                           worker_id=same_worker,
                                           lease_token=fresh.lease_token) == chunk_manifest_hash([
                                               (0, __import__('hashlib').sha256(b'safe').hexdigest())
                                           ])
        wrong_event = uuid.uuid4()
        async with pool.acquire() as db:
            await db.execute("""INSERT INTO provider_usage_events
              (id,tenant_id,status,dispatch_status,subject_kind,subject_id,operation) VALUES(
              $1,1,'pending','not_dispatched','knowledge_publish',$2,'embedding_publish')""",
              wrong_event, str(fence_job))
        assert not await attach_event(pool, job_id=fence_job, tenant_id=1,
                                      worker_id=same_worker, lease_token=fresh.lease_token,
                                      item_no=0, event_id=wrong_event,
                                      content_hash=__import__('hashlib').sha256(b'safe').hexdigest())
        listed = await list_staged_embedding_items(pool, job_id=fence_job, tenant_id=1,
                                                   worker_id=same_worker,
                                                   lease_token=fresh.lease_token)
        assert [(item.item_no, item.content, item.embedding_state) for item in listed] == [
            (0, "safe", "pending")
        ]
        assert await list_staged_embedding_items(pool, job_id=fence_job, tenant_id=2,
                                                 worker_id=same_worker,
                                                 lease_token=fresh.lease_token) == []
        assert await expected_staged_total(pool, job_id=fence_job, tenant_id=1,
                                           worker_id=same_worker,
                                           lease_token=fresh.lease_token) == 1
        assert await expected_staged_total(pool, job_id=fence_job, tenant_id=2,
                                           worker_id=same_worker,
                                           lease_token=fresh.lease_token) is None
        freeze_hash = __import__('hashlib').sha256(b'freeze').hexdigest()
        freeze_job = await submit(pool, tenant_id=1, kind="qa_import",
                                  idempotency_key=fingerprint("qa_import", "freeze-stage"),
                                  request_id=uuid.uuid4(),
                                  source_payload={"text": "freeze"})
        freeze_worker = uuid.uuid4()
        freeze_claim = await claim(pool, job_id=freeze_job, tenant_id=1,
                                   worker_id=freeze_worker)
        assert freeze_claim
        assert await plan_staging_total(pool, job_id=freeze_job,
                                        tenant_id=1,
                                        worker_id=freeze_worker,
                                        lease_token=freeze_claim.lease_token,
                                        expected_total=1)
        assert await stage_item(pool, job_id=freeze_job, tenant_id=1,
                                worker_id=freeze_worker,
                                lease_token=freeze_claim.lease_token,
                                item_no=0, content="freeze")
        assert await seal_staging_manifest(pool, job_id=freeze_job,
                                           tenant_id=1,
                                           worker_id=freeze_worker,
                                           lease_token=freeze_claim.lease_token) == chunk_manifest_hash([(0, freeze_hash)])
        assert not await stage_item(pool, job_id=freeze_job, tenant_id=1,
                                    worker_id=freeze_worker,
                                    lease_token=freeze_claim.lease_token,
                                    item_no=1, content="late-while-preparing")
        frozen_items = await begin_embedding_stage(pool, job_id=freeze_job,
                                                   tenant_id=1,
                                                   worker_id=freeze_worker,
                                                   lease_token=freeze_claim.lease_token)
        assert [(item.item_no, item.content, item.embedding_state) for item in frozen_items] == [
            (0, "freeze", "pending")
        ]
        assert not await stage_item(pool, job_id=freeze_job, tenant_id=1,
                                    worker_id=freeze_worker,
                                    lease_token=freeze_claim.lease_token,
                                    item_no=1, content="late")
        stage_before_plan_job = await submit(pool, tenant_id=1, kind="qa_import",
                                             idempotency_key=fingerprint("qa_import", "stage-before-plan"),
                                             request_id=uuid.uuid4(),
                                             source_payload={"text": "stage-before-plan"})
        stage_before_plan_worker = uuid.uuid4()
        stage_before_plan_claim = await claim(pool, job_id=stage_before_plan_job,
                                              tenant_id=1,
                                              worker_id=stage_before_plan_worker)
        assert stage_before_plan_claim
        assert not await stage_item(pool, job_id=stage_before_plan_job,
                                    tenant_id=1,
                                    worker_id=stage_before_plan_worker,
                                    lease_token=stage_before_plan_claim.lease_token,
                                    item_no=0, content="stage-before-plan")
        assert await plan_staging_total(pool, job_id=stage_before_plan_job,
                                        tenant_id=1,
                                        worker_id=stage_before_plan_worker,
                                        lease_token=stage_before_plan_claim.lease_token,
                                        expected_total=1)
        assert not await stage_item(pool, job_id=stage_before_plan_job,
                                    tenant_id=1,
                                    worker_id=stage_before_plan_worker,
                                    lease_token=stage_before_plan_claim.lease_token,
                                    item_no=1, content="out-of-range")
        async with pool.acquire() as db:
            raw_out_of_range_blocked = False
            try:
                await db.execute("""INSERT INTO background_provider_job_staging
                  (job_id,tenant_id,item_no,content_text,content_hash)
                  VALUES($1,1,1,'raw-out-of-range',$2)""",
                  stage_before_plan_job,
                  __import__('hashlib').sha256(b'raw-out-of-range').hexdigest())
            except asyncpg.PostgresError:
                raw_out_of_range_blocked = True
        assert raw_out_of_range_blocked
        direct_preplan_job = await submit(pool, tenant_id=1, kind="qa_import",
                                          idempotency_key=fingerprint("qa_import", "direct-preplan-stage"),
                                          request_id=uuid.uuid4(),
                                          source_payload={"text": "direct-preplan-stage"})
        direct_preplan_worker = uuid.uuid4()
        direct_preplan_claim = await claim(pool, job_id=direct_preplan_job,
                                           tenant_id=1,
                                           worker_id=direct_preplan_worker)
        assert direct_preplan_claim
        async with pool.acquire() as db:
            direct_preplan_hash = __import__('hashlib').sha256(b'direct-preplan-stage').hexdigest()
            direct_preplan_blocked = False
            try:
                await db.execute("""INSERT INTO background_provider_job_staging
                  (job_id,tenant_id,item_no,content_text,content_hash)
                  VALUES($1,1,0,'direct-preplan-stage',$2)""",
                  direct_preplan_job, direct_preplan_hash)
            except asyncpg.PostgresError:
                direct_preplan_blocked = True
        assert direct_preplan_blocked
        mismatch_job = await submit(pool, tenant_id=1, kind="qa_import",
                                    idempotency_key=fingerprint("qa_import", "freeze-mismatch"),
                                    request_id=uuid.uuid4(),
                                    source_payload={"text": "mismatch"})
        mismatch_worker = uuid.uuid4()
        mismatch_claim = await claim(pool, job_id=mismatch_job, tenant_id=1,
                                     worker_id=mismatch_worker)
        assert mismatch_claim
        assert await plan_staging_total(pool, job_id=mismatch_job, tenant_id=1,
                                        worker_id=mismatch_worker,
                                        lease_token=mismatch_claim.lease_token,
                                        expected_total=2)
        assert await stage_item(pool, job_id=mismatch_job, tenant_id=1,
                                worker_id=mismatch_worker,
                                lease_token=mismatch_claim.lease_token,
                                item_no=0, content="mismatch")
        assert await begin_embedding_stage(pool, job_id=mismatch_job,
                                           tenant_id=1,
                                           worker_id=mismatch_worker,
                                           lease_token=mismatch_claim.lease_token) == []
        assert await seal_staging_manifest(pool, job_id=mismatch_job,
                                           tenant_id=1,
                                           worker_id=mismatch_worker,
                                           lease_token=mismatch_claim.lease_token) is None
        async with pool.acquire() as db:
            mismatch_stage = await db.fetchval(
                "SELECT stage FROM background_provider_jobs WHERE id=$1",
                mismatch_job)
            assert await db.fetchval(
                "SELECT manifest_sealed_at FROM background_provider_job_inputs WHERE job_id=$1",
                mismatch_job) is None
        assert mismatch_stage == "preparing"
        move_target_job = await submit(pool, tenant_id=1, kind="qa_import",
                                       idempotency_key=fingerprint("qa_import", "move-target"),
                                       request_id=uuid.uuid4(),
                                       source_payload={"text": "move-target"})
        move_worker = uuid.uuid4()
        move_claim = await claim(pool, job_id=move_target_job, tenant_id=1,
                                 worker_id=move_worker)
        assert move_claim
        assert await plan_staging_total(pool, job_id=move_target_job, tenant_id=1,
                                        worker_id=move_worker,
                                        lease_token=move_claim.lease_token,
                                        expected_total=1)
        assert await stage_item(pool, job_id=move_target_job, tenant_id=1,
                                worker_id=move_worker,
                                lease_token=move_claim.lease_token,
                                item_no=0, content="move-target")
        move_source_job = await submit(pool, tenant_id=1, kind="qa_import",
                                       idempotency_key=fingerprint("qa_import", "move-source"),
                                       request_id=uuid.uuid4(),
                                       source_payload={"text": "move-source"})
        move_source_worker = uuid.uuid4()
        move_source_claim = await claim(pool, job_id=move_source_job, tenant_id=1,
                                        worker_id=move_source_worker)
        assert move_source_claim
        assert await plan_staging_total(pool, job_id=move_source_job, tenant_id=1,
                                        worker_id=move_source_worker,
                                        lease_token=move_source_claim.lease_token,
                                        expected_total=1)
        assert await stage_item(pool, job_id=move_source_job, tenant_id=1,
                                worker_id=move_source_worker,
                                lease_token=move_source_claim.lease_token,
                                item_no=0, content="move-source")
        move_unsealed_target = await submit(pool, tenant_id=2, kind="qa_import",
                                            idempotency_key=fingerprint("qa_import", "move-unsealed-target"),
                                            request_id=uuid.uuid4(),
                                            source_payload={"text": "move-unsealed-target"})
        move_unsealed_worker = uuid.uuid4()
        move_unsealed_claim = await claim(pool, job_id=move_unsealed_target,
                                          tenant_id=2,
                                          worker_id=move_unsealed_worker)
        assert move_unsealed_claim
        assert await plan_staging_total(pool, job_id=move_unsealed_target,
                                        tenant_id=2,
                                        worker_id=move_unsealed_worker,
                                        lease_token=move_unsealed_claim.lease_token,
                                        expected_total=1)
        input_move_job = await submit(pool, tenant_id=1, kind="qa_import",
                                      idempotency_key=fingerprint("qa_import", "input-move-source"),
                                      request_id=uuid.uuid4(),
                                      source_payload={"text": "input-move-source"})
        input_move_worker = uuid.uuid4()
        input_move_claim = await claim(pool, job_id=input_move_job, tenant_id=1,
                                       worker_id=input_move_worker)
        assert input_move_claim
        assert await plan_staging_total(pool, job_id=input_move_job, tenant_id=1,
                                        worker_id=input_move_worker,
                                        lease_token=input_move_claim.lease_token,
                                        expected_total=1)
        input_move_target = await submit(pool, tenant_id=2, kind="qa_import",
                                         idempotency_key=fingerprint("qa_import", "input-move-target"),
                                         request_id=uuid.uuid4(),
                                         source_payload={"text": "input-move-target"})
        sealed_mutation_job = await submit(pool, tenant_id=1, kind="qa_import",
                                           idempotency_key=fingerprint("qa_import", "sealed-mutation"),
                                           request_id=uuid.uuid4(),
                                           source_payload={"text": "sealed-mutation"})
        sealed_worker = uuid.uuid4()
        sealed_claim = await claim(pool, job_id=sealed_mutation_job, tenant_id=1,
                                   worker_id=sealed_worker)
        assert sealed_claim
        assert await plan_staging_total(pool, job_id=sealed_mutation_job,
                                        tenant_id=1,
                                        worker_id=sealed_worker,
                                        lease_token=sealed_claim.lease_token,
                                        expected_total=1)
        assert await stage_item(pool, job_id=sealed_mutation_job, tenant_id=1,
                                worker_id=sealed_worker,
                                lease_token=sealed_claim.lease_token,
                                item_no=0, content="sealed-mutation")
        assert await seal_staging_manifest(pool, job_id=sealed_mutation_job,
                                           tenant_id=1,
                                           worker_id=sealed_worker,
                                           lease_token=sealed_claim.lease_token)
        purge_job = await submit(pool, tenant_id=1, kind="qa_import",
                                 idempotency_key=fingerprint("qa_import", "safe-retention-purge"),
                                 request_id=uuid.uuid4(),
                                 source_payload={"text": "safe-retention-purge"})
        purge_worker = uuid.uuid4()
        purge_claim = await claim(pool, job_id=purge_job, tenant_id=1,
                                  worker_id=purge_worker)
        assert purge_claim
        assert await plan_staging_total(pool, job_id=purge_job, tenant_id=1,
                                        worker_id=purge_worker,
                                        lease_token=purge_claim.lease_token,
                                        expected_total=1)
        assert await stage_item(pool, job_id=purge_job, tenant_id=1,
                                worker_id=purge_worker,
                                lease_token=purge_claim.lease_token,
                                item_no=0, content="safe-retention-purge")
        assert await seal_staging_manifest(pool, job_id=purge_job,
                                           tenant_id=1,
                                           worker_id=purge_worker,
                                           lease_token=purge_claim.lease_token)
        assert await fail_safe(pool, job_id=purge_job, tenant_id=1,
                               worker_id=purge_worker,
                               lease_token=purge_claim.lease_token,
                               error_code="invalid_source")
        event_purge_job = await submit(pool, tenant_id=1, kind="qa_import",
                                       idempotency_key=fingerprint("qa_import", "unsafe-event-purge"),
                                       request_id=uuid.uuid4(),
                                       source_payload={"text": "unsafe-event-purge"})
        event_purge_worker = uuid.uuid4()
        event_purge_claim = await claim(pool, job_id=event_purge_job,
                                        tenant_id=1,
                                        worker_id=event_purge_worker)
        assert event_purge_claim
        assert await fail_safe(pool, job_id=event_purge_job, tenant_id=1,
                               worker_id=event_purge_worker,
                               lease_token=event_purge_claim.lease_token,
                               error_code="invalid_source")
        async with pool.acquire() as db:
            public_can_authorize_purge = await db.fetchval("""
              SELECT CASE
                WHEN p.proacl IS NULL THEN TRUE
                ELSE EXISTS (
                  SELECT 1 FROM aclexplode(p.proacl) a
                   WHERE a.grantee=0 AND a.privilege_type='EXECUTE'
                )
              END
              FROM pg_proc p
              WHERE p.oid='background_provider_authorize_retention_purge(uuid,integer,text)'::regprocedure""")
            assert public_can_authorize_purge is False
            public_can_authorize_manifest_seal = await db.fetchval("""
              SELECT CASE
                WHEN p.proacl IS NULL THEN TRUE
                ELSE EXISTS (
                  SELECT 1 FROM aclexplode(p.proacl) a
                   WHERE a.grantee=0 AND a.privilege_type='EXECUTE'
                )
              END
              FROM pg_proc p
              WHERE p.oid='background_provider_authorize_manifest_seal(uuid,integer)'::regprocedure""")
            assert public_can_authorize_manifest_seal is False
            denied = 0
            forged_manifest_tx = db.transaction()
            await forged_manifest_tx.start()
            try:
                await db.execute("SELECT background_provider_authorize_manifest_seal($1,1)",
                                 input_move_job)
                try:
                    await db.execute("""UPDATE background_provider_job_inputs
                      SET chunk_manifest_hash=$2,manifest_sealed_at=NOW()
                      WHERE job_id=$1 AND tenant_id=1""", input_move_job, "a" * 64)
                except asyncpg.PostgresError:
                    denied += 1
            finally:
                await forged_manifest_tx.rollback()
            for sql_text in [
                "UPDATE background_provider_job_inputs SET expected_total=2 WHERE job_id=$1 AND tenant_id=1",
                "UPDATE background_provider_job_inputs SET chunk_manifest_hash=$2 WHERE job_id=$1 AND tenant_id=1",
                "UPDATE background_provider_job_inputs SET source_payload='{}'::jsonb WHERE job_id=$1 AND tenant_id=1",
                "DELETE FROM background_provider_job_inputs WHERE job_id=$1 AND tenant_id=1",
                "UPDATE background_provider_job_staging SET content_text='changed' WHERE job_id=$1 AND tenant_id=1",
                "UPDATE background_provider_job_staging SET content_hash=$2 WHERE job_id=$1 AND tenant_id=1",
                "UPDATE background_provider_job_staging SET item_no=1 WHERE job_id=$1 AND tenant_id=1",
                "DELETE FROM background_provider_job_staging WHERE job_id=$1 AND tenant_id=1",
                "INSERT INTO background_provider_job_staging(job_id,tenant_id,item_no,content_text,content_hash) VALUES($1,1,1,'late',$2)",
                "DELETE FROM background_provider_jobs WHERE id=$1 AND tenant_id=1",
            ]:
                try:
                    if "$2" in sql_text:
                        await db.execute(sql_text, sealed_mutation_job, "f" * 64)
                    else:
                        await db.execute(sql_text, sealed_mutation_job)
                except asyncpg.PostgresError:
                    denied += 1
            try:
                await db.execute("""UPDATE background_provider_job_staging
                  SET job_id=$2
                  WHERE job_id=$1 AND tenant_id=1 AND item_no=0""",
                  sealed_mutation_job, move_target_job)
            except asyncpg.PostgresError:
                denied += 1
            try:
                await db.execute("""UPDATE background_provider_job_staging
                  SET job_id=$2
                  WHERE job_id=$1 AND tenant_id=1 AND item_no=0""",
                  move_source_job, sealed_mutation_job)
            except asyncpg.PostgresError:
                denied += 1
            try:
                await db.execute("""UPDATE background_provider_job_staging
                  SET job_id=$2,tenant_id=2
                  WHERE job_id=$1 AND tenant_id=1 AND item_no=0""",
                  move_source_job, move_unsealed_target)
            except asyncpg.PostgresError:
                denied += 1
            try:
                await db.execute("""DELETE FROM background_provider_job_inputs
                  WHERE job_id=$1 AND tenant_id=1""", input_move_job)
            except asyncpg.PostgresError:
                denied += 1
            try:
                await db.execute("""UPDATE background_provider_job_inputs
                  SET chunk_manifest_hash=$2,manifest_sealed_at=NOW()
                  WHERE job_id=$1 AND tenant_id=1""", input_move_job, "a" * 64)
            except asyncpg.PostgresError:
                denied += 1
            try:
                await db.execute("""UPDATE background_provider_job_inputs
                  SET job_id=$2,tenant_id=2
                  WHERE job_id=$1 AND tenant_id=1""",
                  sealed_mutation_job, input_move_target)
            except asyncpg.PostgresError:
                denied += 1
            sealed_event = uuid.uuid4()
            await db.execute("""INSERT INTO provider_usage_events
              (id,tenant_id,status,dispatch_status,subject_kind,subject_id,operation) VALUES(
              $1,1,'pending','not_dispatched','import',$2,'embedding_import')""",
              sealed_event, str(sealed_mutation_job))
            await db.execute("""UPDATE background_provider_job_staging SET
              embedding_state='event_reserved',embedding_event_id=$2
              WHERE job_id=$1 AND tenant_id=1 AND item_no=0""", sealed_mutation_job, sealed_event)
            unattached_event = uuid.uuid4()
            await db.execute("""INSERT INTO provider_usage_events
              (id,tenant_id,status,dispatch_status,subject_kind,subject_id,operation) VALUES(
              $1,1,'pending','not_dispatched','import',$2,'embedding_import')""",
              unattached_event, str(event_purge_job))
            try:
                await db.execute("SELECT background_provider_authorize_retention_purge($1,1,'retention_ttl')",
                                 sealed_mutation_job)
            except asyncpg.PostgresError:
                denied += 1
            try:
                await db.execute("SELECT background_provider_authorize_retention_purge($1,1,'retention_ttl')",
                                 event_purge_job)
            except asyncpg.PostgresError:
                denied += 1
            forged_purge_tx = db.transaction()
            await forged_purge_tx.start()
            try:
                await db.execute("SELECT background_provider_authorize_retention_purge($1,1,'retention_ttl')",
                                 purge_job)
                await db.execute("SELECT set_config('app.background_provider_retention_purge_cascade','true',true)")
                try:
                    await db.execute("""DELETE FROM background_provider_job_inputs
                      WHERE job_id=$1 AND tenant_id=1""", purge_job)
                except asyncpg.PostgresError:
                    denied += 1
            finally:
                await forged_purge_tx.rollback()
            async with db.transaction():
                await db.execute("SELECT background_provider_authorize_retention_purge($1,1,'retention_ttl')",
                                 purge_job)
                await db.execute("DELETE FROM background_provider_jobs WHERE id=$1 AND tenant_id=1",
                                 purge_job)
            assert await db.fetchval(
                "SELECT COUNT(*) FROM background_provider_jobs WHERE id=$1 AND tenant_id=1",
                purge_job) == 0
        assert denied == 20
        assert await advance(pool, job_id=fence_job, tenant_id=1, worker_id=same_worker,
                             lease_token=fresh.lease_token, stage="embedding",
                             completed_units=1, total_units=2)
        assert not await advance(pool, job_id=fence_job, tenant_id=1, worker_id=same_worker,
                                 lease_token=fresh.lease_token, stage="validating",
                                 completed_units=0, total_units=2)
        assert not await advance(pool, job_id=fence_job, tenant_id=1, worker_id=same_worker,
                                 lease_token=fresh.lease_token, stage="validating",
                                 completed_units=1, total_units=1)
        dispatch_job = await submit(pool, tenant_id=1, kind="qa_import",
                                    idempotency_key=fingerprint("qa_import", "dispatch-fence"),
                                    request_id=uuid.uuid4(), source_payload={"text": "dispatch"})
        dispatch_worker = uuid.uuid4()
        dispatch_claim = await claim(pool, job_id=dispatch_job, tenant_id=1,
                                     worker_id=dispatch_worker)
        assert dispatch_claim
        assert await plan_staging_total(pool, job_id=dispatch_job, tenant_id=1,
                                        worker_id=dispatch_worker,
                                        lease_token=dispatch_claim.lease_token,
                                        expected_total=1)
        assert await stage_item(pool, job_id=dispatch_job, tenant_id=1,
                                worker_id=dispatch_worker,
                                lease_token=dispatch_claim.lease_token, item_no=0,
                                content="dispatch")
        dispatch_event = uuid.uuid4()
        async with pool.acquire() as db:
            await db.execute("""INSERT INTO provider_usage_events
              (id,tenant_id,status,dispatch_status,subject_kind,subject_id,operation,cache_hit) VALUES(
              $1,1,'pending','not_dispatched','import',$2,'embedding_import',FALSE)""",
              dispatch_event, str(dispatch_job))
        dispatch_hash = __import__('hashlib').sha256(b'dispatch').hexdigest()
        assert await attach_event(pool, job_id=dispatch_job, tenant_id=1,
                                  worker_id=dispatch_worker,
                                  lease_token=dispatch_claim.lease_token, item_no=0,
                                  event_id=dispatch_event, content_hash=dispatch_hash)
        async with pool.acquire() as db:
            await db.execute("UPDATE background_provider_jobs SET lease_expires_at=NOW()-INTERVAL '1 second' WHERE id=$1", dispatch_job)
        assert not await mark_dispatched_for_job(pool, job_id=dispatch_job, tenant_id=1,
                                                 worker_id=dispatch_worker,
                                                 lease_token=dispatch_claim.lease_token,
                                                 item_no=0, event_id=dispatch_event)
        generic_result = await mark_dispatched(UsageContext(pool, 1, uuid.uuid4(),
                                                            subject_kind="import",
                                                            subject_id=str(dispatch_job)),
                                               dispatch_event)
        assert not generic_result
        complete_job = await submit(pool, tenant_id=1, kind="qa_import",
                                    idempotency_key=fingerprint("qa_import", "complete-artifact"),
                                    request_id=uuid.uuid4(), source_payload={"text": "complete"})
        complete_worker = uuid.uuid4()
        complete_claim = await claim(pool, job_id=complete_job, tenant_id=1,
                                     worker_id=complete_worker)
        assert complete_claim
        assert await plan_staging_total(pool, job_id=complete_job, tenant_id=1,
                                        worker_id=complete_worker,
                                        lease_token=complete_claim.lease_token,
                                        expected_total=1)
        assert await stage_item(pool, job_id=complete_job, tenant_id=1,
                                worker_id=complete_worker,
                                lease_token=complete_claim.lease_token,
                                item_no=0, content="complete")
        assert await seal_staging_manifest(pool, job_id=complete_job, tenant_id=1,
                                           worker_id=complete_worker,
                                           lease_token=complete_claim.lease_token)
        complete_event = uuid.uuid4()
        async with pool.acquire() as db:
            await db.execute("""INSERT INTO provider_usage_events
              (id,tenant_id,status,dispatch_status,subject_kind,subject_id,operation,cache_hit) VALUES(
              $1,1,'pending','not_dispatched','import',$2,'embedding_import',FALSE)""",
              complete_event, str(complete_job))
        complete_hash = __import__('hashlib').sha256(b'complete').hexdigest()
        assert await attach_event(pool, job_id=complete_job, tenant_id=1,
                                  worker_id=complete_worker,
                                  lease_token=complete_claim.lease_token,
                                  item_no=0, event_id=complete_event,
                                  content_hash=complete_hash)
        assert await mark_dispatched_for_job(pool, job_id=complete_job, tenant_id=1,
                                             worker_id=complete_worker,
                                             lease_token=complete_claim.lease_token,
                                             item_no=0, event_id=complete_event)
        assert await complete_artifact_for_job(pool, job_id=complete_job, tenant_id=1,
                                               worker_id=complete_worker,
                                               lease_token=complete_claim.lease_token,
                                               item_no=0, event_id=complete_event,
                                               content_hash=complete_hash,
                                               embedding=[0.0] * 1024,
                                               latency_ms=7)
        async with pool.acquire() as db:
            completed = await db.fetchrow("""SELECT e.status, e.usage_state, e.latency_ms,
              s.embedding_state, s.embedding IS NOT NULL AS has_embedding
              FROM provider_usage_events e
              JOIN background_provider_job_staging s
                ON s.embedding_event_id=e.id AND s.tenant_id=e.tenant_id
              WHERE e.id=$1 AND e.tenant_id=1""", complete_event)
        assert dict(completed) == {
            "status": "succeeded", "usage_state": "not_reported", "latency_ms": 7,
            "embedding_state": "artifact_ready", "has_embedding": True,
        }
        rollback_job = await submit(pool, tenant_id=1, kind="qa_import",
                                    idempotency_key=fingerprint("qa_import", "complete-rollback"),
                                    request_id=uuid.uuid4(), source_payload={"text": "rollback"})
        rollback_worker = uuid.uuid4()
        rollback_claim = await claim(pool, job_id=rollback_job, tenant_id=1,
                                     worker_id=rollback_worker)
        assert rollback_claim
        assert await plan_staging_total(pool, job_id=rollback_job, tenant_id=1,
                                        worker_id=rollback_worker,
                                        lease_token=rollback_claim.lease_token,
                                        expected_total=1)
        assert await stage_item(pool, job_id=rollback_job, tenant_id=1,
                                worker_id=rollback_worker,
                                lease_token=rollback_claim.lease_token,
                                item_no=0, content="rollback")
        rollback_event = uuid.uuid4()
        rollback_hash = __import__('hashlib').sha256(b'rollback').hexdigest()
        async with pool.acquire() as db:
            await db.execute("""INSERT INTO provider_usage_events
              (id,tenant_id,status,dispatch_status,subject_kind,subject_id,operation,cache_hit) VALUES(
              $1,1,'pending','not_dispatched','import',$2,'embedding_import',FALSE)""",
              rollback_event, str(rollback_job))
            await db.execute("""CREATE OR REPLACE FUNCTION block_artifact_ready_for_rollback()
              RETURNS trigger LANGUAGE plpgsql AS $$
              BEGIN
                IF NEW.content_hash=$q$""" + rollback_hash + """$q$
                   AND NEW.embedding_state='artifact_ready' THEN
                  RETURN NULL;
                END IF;
                RETURN NEW;
              END $$""")
            await db.execute("""CREATE TRIGGER trg_block_artifact_ready_for_rollback
              BEFORE UPDATE ON background_provider_job_staging
              FOR EACH ROW EXECUTE FUNCTION block_artifact_ready_for_rollback()""")
        assert await attach_event(pool, job_id=rollback_job, tenant_id=1,
                                  worker_id=rollback_worker,
                                  lease_token=rollback_claim.lease_token,
                                  item_no=0, event_id=rollback_event,
                                  content_hash=rollback_hash)
        assert await mark_dispatched_for_job(pool, job_id=rollback_job, tenant_id=1,
                                             worker_id=rollback_worker,
                                             lease_token=rollback_claim.lease_token,
                                             item_no=0, event_id=rollback_event)
        assert not await complete_artifact_for_job(pool, job_id=rollback_job, tenant_id=1,
                                                   worker_id=rollback_worker,
                                                   lease_token=rollback_claim.lease_token,
                                                   item_no=0, event_id=rollback_event,
                                                   content_hash=rollback_hash,
                                                   embedding=[0.0] * 1024,
                                                   latency_ms=9)
        async with pool.acquire() as db:
            rolled_back = await db.fetchrow("""SELECT e.status, e.usage_state, e.latency_ms,
              s.embedding_state, s.embedding IS NULL AS embedding_null
              FROM provider_usage_events e
              JOIN background_provider_job_staging s
                ON s.embedding_event_id=e.id AND s.tenant_id=e.tenant_id
              WHERE e.id=$1 AND e.tenant_id=1""", rollback_event)
        assert dict(rolled_back) == {
            "status": "pending", "usage_state": "unknown", "latency_ms": None,
            "embedding_state": "event_reserved", "embedding_null": True,
        }
        failed_recovery_job = await submit(pool, tenant_id=1, kind="qa_import",
                                           idempotency_key=fingerprint("qa_import", "failed-recover"),
                                           request_id=uuid.uuid4(),
                                           source_payload={"text": "failed"})
        failed_worker = uuid.uuid4()
        failed_claim = await claim(pool, job_id=failed_recovery_job, tenant_id=1,
                                   worker_id=failed_worker)
        assert failed_claim
        assert await plan_staging_total(pool, job_id=failed_recovery_job, tenant_id=1,
                                        worker_id=failed_worker,
                                        lease_token=failed_claim.lease_token,
                                        expected_total=1)
        assert await stage_item(pool, job_id=failed_recovery_job, tenant_id=1,
                                worker_id=failed_worker,
                                lease_token=failed_claim.lease_token, item_no=0,
                                content="failed")
        failed_event = uuid.uuid4()
        async with pool.acquire() as db:
            await db.execute("""INSERT INTO provider_usage_events
              (id,tenant_id,status,dispatch_status,subject_kind,subject_id,operation)
              VALUES($1,1,'pending','not_dispatched','import',$2,'embedding_import')""",
              failed_event, str(failed_recovery_job))
        failed_hash = __import__('hashlib').sha256(b'failed').hexdigest()
        assert await attach_event(pool, job_id=failed_recovery_job, tenant_id=1,
                                  worker_id=failed_worker,
                                  lease_token=failed_claim.lease_token, item_no=0,
                                  event_id=failed_event, content_hash=failed_hash)
        async with pool.acquire() as db:
            await db.execute("""UPDATE provider_usage_events SET status='failed'
              WHERE id=$1 AND tenant_id=1""", failed_event)
            await db.execute("""UPDATE background_provider_jobs
              SET lease_expires_at=NOW()-INTERVAL '1 second'
              WHERE id=$1""", failed_recovery_job)
        recover_counts = await recover_expired(pool)
        assert recover_counts == (1, 1)
        async with pool.acquire() as db:
            failed_state = await db.fetchval(
                "SELECT status FROM background_provider_jobs WHERE id=$1",
                failed_recovery_job)
            safe_state = await db.fetchval(
                "SELECT status FROM background_provider_jobs WHERE id=$1",
                dispatch_job)
        assert failed_state == "blocked_manual"
        assert safe_state == "queued"
        direct_job = await submit(pool, tenant_id=1, kind="qa_import",
                                  idempotency_key=fingerprint("qa_import", "direct-sql"),
                                  request_id=uuid.uuid4(), source_payload={"text": "direct"})
        direct_blocked = False
        async with pool.acquire() as db:
            try:
                await db.execute("""UPDATE background_provider_jobs SET
                  status='succeeded',stage='finished',finished_at=NOW()
                  WHERE id=$1""", direct_job)
            except Exception:
                direct_blocked = True
        assert direct_blocked
        running_success_blocked = False
        running_direct = await submit(pool, tenant_id=1, kind="qa_import",
                                      idempotency_key=fingerprint("qa_import", "running-direct"),
                                      request_id=uuid.uuid4(), source_payload={"text": "running"})
        running_worker = uuid.uuid4()
        assert await claim(pool, job_id=running_direct, tenant_id=1, worker_id=running_worker)
        async with pool.acquire() as db:
            try:
                await db.execute("""UPDATE background_provider_jobs SET
                  status='succeeded',stage='preparing',finished_at=NOW(),
                  lease_owner=NULL,lease_token=NULL,lease_expires_at=NULL
                  WHERE id=$1""", running_direct)
            except Exception:
                running_success_blocked = True
        assert running_success_blocked
        candidate_mutation_blocked = False
        candidate_job = await submit(pool, tenant_id=1, kind="qa_import",
                                     idempotency_key=fingerprint("qa_import", "candidate-mutation"),
                                     request_id=uuid.uuid4(), source_payload={"text": "candidate"})
        candidate_worker = uuid.uuid4()
        assert await claim(pool, job_id=candidate_job, tenant_id=1,
                           worker_id=candidate_worker)
        async with pool.acquire() as db:
            try:
                await db.execute("""UPDATE background_provider_jobs SET
                  stage='embedding',candidate_verified=TRUE,
                  candidate_receipt_hash=$2,base_version=1,candidate_version=2
                  WHERE id=$1""", candidate_job, "c" * 64)
            except Exception:
                candidate_mutation_blocked = True
        assert candidate_mutation_blocked
        bad_embedding_blocked = False
        async with pool.acquire() as db:
            try:
                await db.execute("""INSERT INTO background_provider_job_staging
                  (job_id,tenant_id,item_no,content_text,content_hash,embedding_state,embedding)
                  VALUES($1,1,0,'bad',$2,'artifact_ready',$3::jsonb)""",
                  direct_job, "b" * 64, '["Bearer secret"]')
            except Exception:
                bad_embedding_blocked = True
        assert bad_embedding_blocked
        if intentional:
            raise RuntimeError("BACKGROUND_JOB_TENANT_MISMATCH_BLOCKED")
        print("BACKGROUND_JOBS_DB_PASS prepared_import=sealed_begin_ready prepared_duplicate=deduped prepared_payload=redacted prepared_partial_resume=sealed prepared_transient_requeue=sealed dedupe=50 claim=20 tenant_mismatch=blocked ambiguous=blocked_manual old_fence=denied list_staged=tenant_bound expected_total=tenant_bound begin_embedding=atomic chunk_manifest=sealed_immutable planned_total=presealed stage_before_plan=blocked item_out_of_range=blocked raw_out_of_range=blocked direct_preplan_stage=blocked planned_total_mismatch=blocked planned_delete=blocked direct_fake_seal=blocked forged_manifest_seal=blocked identity_move=blocked planned_unsealed_move=blocked purge_public_execute=revoked retention_purge=safe_terminal_authorized running_purge=blocked ledger_event_purge=blocked forged_child_purge=blocked freeze_late_stage=denied event_kind_mismatch=denied progress_regression=denied stale_dispatch=denied generic_dispatch=denied complete_artifact=atomic complete_rollback=verified failed_recover=blocked safe_recover=queued direct_sql=blocked running_success=blocked candidate_mutation=blocked old_schema_upgrade=pass bad_embedding=blocked")
    finally:
        if pool is not None:
            await pool.close()
        if conn is None:
            conn = await asyncpg.connect(database_url())
        if old_schema:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{old_schema}" CASCADE')
        await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await conn.close()


class BackgroundProviderJobsDatabaseTests(unittest.IsolatedAsyncioTestCase):
    """把上面那條長劇本接到 pytest 上。斷言內容一字未改，只是加上資料庫閘門。"""

    async def test_background_import_survives_concurrency_and_tampering(self):
        url = db_guard.require_database(self, WHAT)
        try:
            import asyncpg
        except ImportError as exc:
            db_guard.database_unavailable(
                self, f"裝不到 asyncpg：{exc}（pip install -r requirements.txt）", WHAT)
        # 先探一次連線。少了這一步，連不上時會丟出一個原始的連線例外，
        # 那既不是有紀錄的 skip 也不是看得懂的失敗訊息。
        try:
            probe = await asyncio.wait_for(asyncpg.connect(url), timeout=10)
        except Exception as exc:
            db_guard.database_unavailable(self, f"連不上資料庫：{exc}", WHAT)
        await probe.close()
        await main()


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    asyncio.run(main("--intentional-violation" in sys.argv))
