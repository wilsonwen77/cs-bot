"""知識庫發布：換上去的內容，必須跟當初驗過的那一份逐字相同。

這在驗什麼、為什麼重要：

`app/kb_publish.py` 負責把背景匯入產生的「候選內容」正式換進知識庫。
這是整條路徑上唯一一個會改到顧客真正讀到的內容的動作，所以它的每一步都要能擋住
「驗過的是 A、發布的是 B」這件事。具體驗四類：

  1. **原子替換**：發布時只換掉這一批的範圍（category = source_scope），
     同一個租戶其他來源的文件必須原封不動。換錯範圍就是把別的知識刪掉。
  2. **可重放且只算一次**：同一個發布重跑不會再加一版；20 個併發只會產生一個新版本。
     版本號錯亂會讓「現在線上是哪一份」變成沒人說得準。
  3. **收據（receipt）比對**：發布前重算一次內容指紋，跟當初核准的收據不符就中止。
     這是防止「核准之後、發布之前」被掉包的最後一道。
  4. **基準版本漂移**：核准時看到的是第 N 版，真的要發布時已經變成 N+1，
     就必須中止——否則會把別人剛發布的內容默默蓋掉。

這些全部要在真的 PostgreSQL 上跑：版本遞增、`FOR UPDATE` 的鎖、併發只成一次，
都是資料庫行為，不是 Python 行為。

這個檔案原本只有 `async def main()`，pytest 收集到 0 個測試，
所以上面整組保護從來沒有在任何一次 `verify.sh` 裡跑過。實際接上去之後才發現，
它連直接執行都已經跑不起來了——原因與處置寫在下面 `make_ready_candidate`
與兩個「竄改」測試的註解裡。

所有讀寫都在隨機命名的隔離 schema 裡進行，跑完 `DROP SCHEMA CASCADE`；
沒有資料庫時的處置走共用閘門 tests/db_guard.py。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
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
from app.kb_publish import (
    KnowledgePublishError, compute_candidate_receipt, publish_verified_candidate,
)
from app.background_jobs import finish

WHAT = "知識庫發布的原子替換、收據比對與版本漂移防護，"

CANDIDATE_CONTENT = "第一段候選"
CANDIDATE_SCOPE = "background-import"


def database_url():
    # 交給共用閘門解析，讓「DATABASE_URL 從哪來」在所有資料庫測試裡只有一種答案。
    url = db_guard.database_url()
    if not url:
        raise RuntimeError("DATABASE_URL_REQUIRED")
    return url


async def install_schema(conn, schema: str):
    """在隔離 schema 裡裝好這條路徑需要的最小結構。

    只建被測程式真的會碰到的表，其餘用最精簡的替身，
    避免把整個正式 schema 搬過來、讓測試跟著無關的欄位一起漂移。
    """
    await conn.execute(f'CREATE SCHEMA "{schema}"')
    await conn.execute(f'SET search_path TO "{schema}"')
    await conn.execute("CREATE TABLE tenants(id INT PRIMARY KEY)")
    await conn.execute("CREATE TABLE admin_users(id INT PRIMARY KEY)")
    await conn.execute("""CREATE TABLE provider_usage_events(
      id UUID, tenant_id INT, status TEXT, dispatch_status TEXT,
      subject_kind TEXT, subject_id TEXT, operation TEXT,
      cache_hit BOOLEAN NOT NULL DEFAULT FALSE, UNIQUE(id,tenant_id))""")
    sql = (ROOT / "sql" / "013-background-provider-jobs.sql").read_text(encoding="utf-8")
    sql = re.sub(r"^\s*(BEGIN|COMMIT);\s*$", "", sql, flags=re.MULTILINE)
    # 遷移檔判斷約束加過了沒是查全域的 pg_constraint（約束名稱不分 schema）。
    # 只要別的 schema 有同名約束，這裡就會少掉幾條約束而且不會有任何警告。
    # 限定在當前 schema，行為才等同於在一個全新的資料庫上跑。細節見 tests/db_isolated_schema.py。
    sql = db_isolated_schema.scope_constraint_checks(sql)
    await conn.execute(sql)
    await conn.execute("""CREATE TABLE kb_versions(
      tenant_id INT PRIMARY KEY REFERENCES tenants(id), version INT NOT NULL DEFAULT 0,
      updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
    await conn.execute("""CREATE TABLE kb_documents(
      id BIGSERIAL PRIMARY KEY, tenant_id INT NOT NULL REFERENCES tenants(id),
      title TEXT NOT NULL, source_url TEXT, category TEXT, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
    await conn.execute("""CREATE TABLE kb_chunks(
      id BIGSERIAL PRIMARY KEY, tenant_id INT NOT NULL REFERENCES tenants(id),
      document_id BIGINT NOT NULL REFERENCES kb_documents(id) ON DELETE CASCADE,
      chunk_index INT NOT NULL, content TEXT NOT NULL, embedding TEXT,
      token_count INT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
    await conn.execute("INSERT INTO tenants VALUES(1),(2)")
    await conn.execute("INSERT INTO kb_versions(tenant_id,version) VALUES(1,3),(2,9)")


def source_payload_json(title="新候選", source_url=None) -> str:
    return json.dumps({
        "title": title,
        "category": CANDIDATE_SCOPE,
        "source_scope": CANDIDATE_SCOPE,
        "source_url": source_url,
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


async def make_ready_candidate(pool, *, tenant_id: int = 1, base_version: int = 3,
                               event_subject_id: str | None = None,
                               content_hash: str | None = None):
    """造出一個「已核准、等待發布」的候選，回傳 (job_id, receipt)。

    `content_hash` 預設是內容的真實 sha256。傳入別的值就是刻意製造內容與指紋不符，
    用來驗發布前的重算比對——注意這個歪掉的指紋只能在 INSERT 時就寫進去，
    事後 UPDATE 會被資料庫的不可變觸發器擋掉（見 test_content_hash_tamper_is_rejected_by_the_database）。
    """
    job_id = uuid.uuid4()
    worker_id = uuid.uuid4()
    lease_token = uuid.uuid4()
    event_id = uuid.uuid4()
    embedding = [0.01] * 1024
    real_hash = hashlib.sha256(CANDIDATE_CONTENT.encode("utf-8")).hexdigest()
    async with pool.acquire() as conn:
        await conn.execute("""INSERT INTO background_provider_jobs(
          id,tenant_id,kind,idempotency_key,request_id,status,stage,
          lease_owner,lease_token,lease_expires_at,completed_units,total_units)
          VALUES($1,$2,'qa_import',$3,$4,'running','publishing',
          $5,$6,NOW()+INTERVAL '1 minute',1,1)""",
          job_id, tenant_id, uuid.uuid4().hex + uuid.uuid4().hex,
          uuid.uuid4(), worker_id, lease_token)
        source_payload = source_payload_json()
        source_revision = hashlib.sha256(source_payload.encode("utf-8")).hexdigest()
        # expected_total 必須在寫暫存段落之前就設好。sql/013 的
        # background_provider_staging_seal_guard 會擋掉「還沒規劃數量就開始塞段落」
        # （BACKGROUND_STAGING_UNPLANNED）。這是後來才加的保護，而原本的測試前置
        # 沒有設這個欄位——也就是說這個檔案在真資料庫上其實早就跑不起來了，
        # 只是因為 pytest 收不到它，所以從來沒有人看見。
        await conn.execute("""INSERT INTO background_provider_job_inputs
          (job_id,tenant_id,source_revision,chunker_version,source_payload,expected_total)
          VALUES($1,$2,$3,'v1',$4::jsonb,1)""",
          job_id, tenant_id, source_revision, source_payload)
        await conn.execute("""INSERT INTO provider_usage_events
          (id,tenant_id,status,dispatch_status,subject_kind,subject_id,operation)
          VALUES($1,$2,'succeeded','dispatched','import',$3,'embedding_import')""",
          event_id, tenant_id, event_subject_id or str(job_id))
        await conn.execute("""INSERT INTO background_provider_job_staging(
          job_id,tenant_id,item_no,content_text,content_hash,
          embedding_state,embedding_event_id,embedding)
          VALUES($1,$2,0,$3,$4,'artifact_ready',$5,$6::jsonb)""",
          job_id, tenant_id, CANDIDATE_CONTENT, content_hash or real_hash,
          event_id, json.dumps(embedding))
        receipt = await compute_candidate_receipt(conn, tenant_id=tenant_id,
                                                  job_id=job_id,
                                                  base_version=base_version)
    ok = await finish(pool, job_id=job_id, tenant_id=tenant_id,
                      worker_id=worker_id, lease_token=lease_token,
                      candidate_receipt_hash=receipt,
                      base_version=base_version)
    if not ok:
        raise AssertionError("候選無法定案，測試前置就壞了")
    return job_id, receipt


async def active_hash(conn, tenant_id: int = 1) -> tuple:
    """線上知識庫目前的樣子。用來確認被擋下的發布真的什麼都沒改到。"""
    rows = await conn.fetch("""SELECT d.category,d.title,c.chunk_index,c.content,v.version
      FROM kb_documents d
      LEFT JOIN kb_chunks c ON c.document_id=d.id AND c.tenant_id=d.tenant_id
      JOIN kb_versions v ON v.tenant_id=d.tenant_id
      WHERE d.tenant_id=$1 ORDER BY d.id,c.chunk_index""", tenant_id)
    return tuple(tuple(row) for row in rows)


class KnowledgePublishDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        dsn = db_guard.require_database(self, WHAT)
        try:
            import asyncpg
        except ImportError as exc:
            db_guard.database_unavailable(
                self, f"裝不到 asyncpg：{exc}（pip install -r requirements.txt）", WHAT)
        self.dsn = dsn
        self.schema = "qf_kbpub_" + uuid.uuid4().hex[:12]
        self.pool = None
        try:
            conn = await asyncio.wait_for(asyncpg.connect(dsn), timeout=10)
        except Exception as exc:
            db_guard.database_unavailable(self, f"連不上資料庫：{exc}", WHAT)
        try:
            await install_schema(conn, self.schema)
        finally:
            await conn.close()
        self.pool = await asyncpg.create_pool(
            dsn, min_size=1, max_size=8,
            server_settings={"search_path": self.schema})

    async def asyncTearDown(self):
        import asyncpg

        if self.pool is not None:
            await self.pool.close()
        conn = await asyncpg.connect(self.dsn)
        try:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        finally:
            await conn.close()

    async def seed_existing_documents(self):
        """線上已經有兩份文件：一份是別的來源，一份是同來源的舊版本。"""
        async with self.pool.acquire() as db:
            other = await db.fetchval("""INSERT INTO kb_documents
              (tenant_id,title,category) VALUES(1,'保留文件','other') RETURNING id""")
            await db.execute("""INSERT INTO kb_chunks
              (tenant_id,document_id,chunk_index,content,embedding,token_count)
              VALUES(1,$1,0,'保留內容','[]',4)""", other)
            old = await db.fetchval("""INSERT INTO kb_documents
              (tenant_id,title,category) VALUES(1,'舊候選',$1) RETURNING id""",
              CANDIDATE_SCOPE)
            await db.execute("""INSERT INTO kb_chunks
              (tenant_id,document_id,chunk_index,content,embedding,token_count)
              VALUES(1,$1,0,'舊內容','[]',3)""", old)

    async def test_publish_replaces_only_its_own_scope(self):
        await self.seed_existing_documents()
        job_id, receipt = await make_ready_candidate(self.pool)
        result = await publish_verified_candidate(self.pool, tenant_id=1, job_id=job_id,
                                                  expected_receipt=receipt)
        self.assertEqual(result.published_version, 4, "發布後版本要從 3 進到 4")
        self.assertEqual(result.chunks, 1)
        async with self.pool.acquire() as db:
            active = await active_hash(db)
            publication = await db.fetchval(
                """SELECT published_version FROM background_provider_job_publications
                   WHERE job_id=$1""", job_id)
        self.assertTrue(any(row[0] == "other" and row[3] == "保留內容" for row in active),
                        "別的來源的文件被這次發布刪掉了")
        self.assertTrue(
            any(row[0] == CANDIDATE_SCOPE and row[3] == CANDIDATE_CONTENT for row in active),
            "新候選沒有上線")
        self.assertFalse(any(row[3] == "舊內容" for row in active),
                         "同來源的舊內容應該被換掉，不是兩份並存")
        self.assertEqual(publication, 4)

    async def test_replaying_the_same_publish_does_not_add_a_version(self):
        job_id, receipt = await make_ready_candidate(self.pool)
        first = await publish_verified_candidate(self.pool, tenant_id=1, job_id=job_id,
                                                 expected_receipt=receipt)
        replay = await publish_verified_candidate(self.pool, tenant_id=1, job_id=job_id,
                                                  expected_receipt=receipt)
        self.assertEqual(replay.published_version, first.published_version,
                         "重放同一次發布卻多長了一版")
        async with self.pool.acquire() as db:
            self.assertEqual(await db.fetchval(
                "SELECT version FROM kb_versions WHERE tenant_id=1"), 4)

    async def test_twenty_concurrent_publishes_produce_exactly_one_version(self):
        job_id, receipt = await make_ready_candidate(self.pool)
        results = await asyncio.gather(*[
            publish_verified_candidate(self.pool, tenant_id=1, job_id=job_id,
                                       expected_receipt=receipt)
            for _ in range(20)
        ])
        self.assertEqual({r.published_version for r in results}, {4},
                         "併發發布產生了多個版本號，表示版本遞增沒有被鎖保護")
        async with self.pool.acquire() as db:
            self.assertEqual(await db.fetchval(
                """SELECT count(*) FROM background_provider_job_publications
                   WHERE job_id=$1""", job_id), 1)
            self.assertEqual(await db.fetchval(
                "SELECT version FROM kb_versions WHERE tenant_id=1"), 4)

    async def test_publish_is_refused_when_the_base_version_moved(self):
        # 核准時看到第 3 版，送出前別人已經發布過了。這時候不能硬蓋上去。
        job_id, receipt = await make_ready_candidate(self.pool)
        async with self.pool.acquire() as db:
            before = await active_hash(db)
            await db.execute("UPDATE kb_versions SET version=version+1 WHERE tenant_id=1")
        with self.assertRaises(KnowledgePublishError) as caught:
            await publish_verified_candidate(self.pool, tenant_id=1, job_id=job_id,
                                             expected_receipt=receipt)
        self.assertIn("PUBLISH_BASE_VERSION_DRIFT", str(caught.exception))
        async with self.pool.acquire() as db:
            await db.execute("UPDATE kb_versions SET version=3 WHERE tenant_id=1")
            self.assertEqual(await active_hash(db), before,
                             "被擋下的發布不該留下任何痕跡")

    async def test_content_hash_tamper_is_rejected_by_the_database(self):
        # 原本這一項是「把 content_hash 改掉，看發布前的重算會不會抓到」。
        # 現在 sql/013 的 background_provider_staging_seal_guard 更早一步：
        # 暫存段落一旦寫入就不可改，UPDATE 直接被擋成 BACKGROUND_STAGING_IMMUTABLE。
        # 所以這裡改成驗那道更強的保護——竄改根本做不到。
        # 應用層的重算比對沒有因此失去覆蓋，由下一個測試獨立驗。
        import asyncpg

        job_id, _ = await make_ready_candidate(self.pool)
        async with self.pool.acquire() as db:
            before = await active_hash(db)
            with self.assertRaises(asyncpg.PostgresError) as caught:
                await db.execute("""UPDATE background_provider_job_staging
                  SET content_hash=$3 WHERE job_id=$1 AND tenant_id=$2""",
                  job_id, 1, "c" * 64)
        self.assertIn("BACKGROUND_STAGING_IMMUTABLE", str(caught.exception))
        async with self.pool.acquire() as db:
            self.assertEqual(await active_hash(db), before)

    async def test_publish_is_refused_when_content_does_not_match_its_hash(self):
        # 應用層的最後一道：發布前重算內容 sha256，跟存的指紋不合就中止。
        # 這裡用「寫入當下指紋就是歪的」來製造，因為事後 UPDATE 已被上一個測試證明擋掉了。
        with self.assertRaises(KnowledgePublishError) as caught:
            await make_ready_candidate(self.pool, content_hash="c" * 64)
        self.assertIn("PUBLISH_CONTENT_HASH_DRIFT", str(caught.exception))

    async def test_candidate_backed_by_another_jobs_event_is_refused(self):
        # 用量事件的 subject_id 必須指回這個工作。指到別的工作，
        # 等於這批內容的嵌入是別人付的錢、別人算的，來源對不起來。
        with self.assertRaises(KnowledgePublishError) as caught:
            await make_ready_candidate(self.pool, event_subject_id=str(uuid.uuid4()))
        self.assertIn("PUBLISH_EVENT_INVALID", str(caught.exception))

    async def test_source_payload_tamper_is_rejected_by_the_database(self):
        # 原本這一項是「核准後偷改標題與來源網址，看發布時的收據比對會不會抓到」。
        # 現在 sql/013 的 background_provider_input_seal_guard 更早一步：
        # expected_total 一旦設好，來源設定就不准再動（BACKGROUND_INPUT_PLANNED）。
        # 要驗的性質沒變——「核准之後不能再改內容」——只是現在由更強的那一層擋下。
        import asyncpg

        job_id, _ = await make_ready_candidate(self.pool)
        async with self.pool.acquire() as db:
            before = await active_hash(db)
            with self.assertRaises(asyncpg.PostgresError) as caught:
                await db.execute("""UPDATE background_provider_job_inputs
                  SET source_payload=$3::jsonb WHERE job_id=$1 AND tenant_id=$2""",
                  job_id, 1,
                  source_payload_json(title="被竄改標題",
                                      source_url="https://example.test/?token=secret"))
        self.assertIn("BACKGROUND_INPUT_PLANNED", str(caught.exception))
        async with self.pool.acquire() as db:
            self.assertEqual(await active_hash(db), before)

    async def test_a_publish_never_touches_another_tenant(self):
        # 租戶 2 的版本號是 9，租戶 1 發布再多次都不該動到它。
        job_id, receipt = await make_ready_candidate(self.pool)
        await publish_verified_candidate(self.pool, tenant_id=1, job_id=job_id,
                                         expected_receipt=receipt)
        async with self.pool.acquire() as db:
            self.assertEqual(await db.fetchval(
                "SELECT version FROM kb_versions WHERE tenant_id=2"), 9)
            self.assertEqual(await db.fetchval(
                "SELECT count(*) FROM kb_documents WHERE tenant_id=2"), 0)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
