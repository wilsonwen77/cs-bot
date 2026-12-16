"""隔離 schema 不見時，遷移檔必須立刻停，不可以安靜地寫進正式資料表。

這條護欄的由來是一次真實事故（2026-09-02）：full suite 跑到一半，
`tests/db_isolated_schema.py` 的 `create()` 把 `sql/002` 套到了 `public.tenants`。
它沒有噴任何錯，因為 002 的種子資料寫的是 `ON CONFLICT (slug) DO NOTHING`——
`nextval` 先算、衝突後才放棄，所以序列一直往前走而資料筆數不變。
查到的時候 `public.tenants` 只有 4 筆，序列已經走到 197：176 次無聲的洩漏。

會這樣是因為 Postgres 挑「沒寫 schema 前綴的物件建在哪」時，用的是 search_path
裡**第一個存在的** schema。建表期間 search_path 是 `"隔離schema", public`
（public 少不得，`vector` 型別在那裡），所以隔離 schema 一旦消失，
下一站就正好是正式資料表。

下面三條分別驗 allow / deny / 反向證明，全部在用完就丟的 schema 裡做，
一次都不碰真正的 public。
"""
import asyncio
import sys
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import db_guard
import db_isolated_schema

WHAT = "隔離 schema 消失時，遷移檔不會落到正式資料表"

# 事故的最小重現：一個 `CREATE TABLE IF NOT EXISTS` 加一筆種子資料。
# 形狀跟 sql/002 開頭那兩句一樣，但不必把 002 依賴的其他表都搬過來。
SEED = """CREATE TABLE IF NOT EXISTS tenants (
    id   SERIAL PRIMARY KEY,
    slug TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL
);
INSERT INTO tenants (slug, name) VALUES ('default', '預設品牌')
ON CONFLICT (slug) DO NOTHING;
"""

# 冒充 public 的靶：多一個 003 才加上去的 service_id，而且 NOT NULL。
# 正式的 public.tenants 就長這樣，事故當下噴的也正是這一條約束。
STANDIN = """CREATE TABLE tenants (
    id         SERIAL PRIMARY KEY,
    slug       TEXT UNIQUE NOT NULL,
    name       TEXT NOT NULL,
    service_id INT NOT NULL
);
"""


class IsolatedSchemaGuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dsn = db_guard.require_database(self, WHAT)
        try:
            import asyncpg
        except ImportError as exc:
            db_guard.database_unavailable(
                self, f"裝不到 asyncpg：{exc}（pip install -r requirements.txt）", WHAT)
        self.asyncpg = asyncpg
        try:
            self.conn = await asyncio.wait_for(asyncpg.connect(self.dsn), timeout=10)
        except Exception as exc:
            db_guard.database_unavailable(self, f"連不上資料庫：{exc}", WHAT)
        # 這個 schema 站在 public 的位置當靶，真正的 public 全程不會被碰到。
        self.standin = "qf_standin_" + uuid.uuid4().hex[:12]
        await self.conn.execute(f'CREATE SCHEMA "{self.standin}"')
        await self.conn.execute(f'SET search_path TO "{self.standin}"')
        await self.conn.execute(STANDIN)

    async def asyncTearDown(self):
        if getattr(self, "conn", None) is not None:
            await self.conn.execute(f'DROP SCHEMA IF EXISTS "{self.standin}" CASCADE')
            await self.conn.close()

    async def _standin_rows(self):
        return await self.conn.fetchval(f'SELECT count(*) FROM "{self.standin}".tenants')

    async def test_migrations_land_in_the_isolated_schema(self):
        """allow：schema 還在的時候，遷移檔照樣跑完，而且東西都建在隔離 schema 裡。"""
        conn = await self.asyncpg.connect(self.dsn)
        schema = None
        try:
            schema = await db_isolated_schema.create(conn, "qf_guard")
            self.assertEqual(await conn.fetchval("SELECT current_schema()"), schema)
            # 種子租戶要在隔離 schema 裡，而且只有一筆。
            self.assertEqual(await conn.fetchval(f'SELECT count(*) FROM "{schema}".tenants'), 1)
        finally:
            if schema:
                await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await conn.close()

    async def test_without_the_guard_a_lost_schema_writes_to_the_fallback(self):
        """反向證明：拿掉護欄，同一段 SQL 真的會打到「public 位置」的那張表。

        沒有這一條，上面那條 deny 測試就可能只是在驗一個根本不存在的風險。
        """
        missing = "qf_gone_" + uuid.uuid4().hex[:12]
        await self.conn.execute(f'SET search_path TO "{missing}", "{self.standin}"')
        # 第一站不存在，所以 CREATE TABLE IF NOT EXISTS 認得的是 standin 已有的 tenants，
        # 直接跳過；INSERT 於是落在 standin 上，撞到 service_id 的 NOT NULL。
        with self.assertRaises(self.asyncpg.exceptions.NotNullViolationError) as caught:
            await self.conn.execute(SEED)
        self.assertIn("service_id", str(caught.exception))

    async def test_guard_stops_the_migration_before_it_reaches_the_fallback(self):
        """deny：同樣的處境，加上護欄就會在動到任何東西之前停下來。"""
        missing = "qf_gone_" + uuid.uuid4().hex[:12]
        await self.conn.execute(f'SET search_path TO "{missing}", "{self.standin}"')
        before = await self._standin_rows()
        with self.assertRaises(self.asyncpg.exceptions.RaiseError) as caught:
            await self.conn.execute(
                db_isolated_schema._guard_sql(missing, "002-multi-tenant.sql") + SEED)
        message = str(caught.exception)
        self.assertIn("ISOLATED_SCHEMA_LOST", message)
        self.assertIn("002-multi-tenant.sql", message)
        # 停在 service_id 之前，不是停在 service_id 上——證明它擋得更早。
        self.assertNotIn("service_id", message)
        self.assertEqual(await self._standin_rows(), before)


class _SchemaVanishesMidRun:
    """把 `create()` 的連線包起來，在第一個遷移檔開跑前偷偷刪掉隔離 schema。

    重現事故的處境，但不必等它真的再發生一次。兩處代打：
      * `SET search_path` 的第二站從 public 換成沙盒——這樣萬一護欄失效，
        遷移檔會落在用完就丟的 schema 上，不會真的碰到正式資料表；
      * 第三次 execute（也就是第一個遷移檔）之前，用另一條連線把 schema 刪掉。
    """

    def __init__(self, conn, standin, dsn, asyncpg):
        self.conn = conn
        self.standin = standin
        self.dsn = dsn
        self.asyncpg = asyncpg
        self.calls = 0
        self.dropped = None

    async def execute(self, sql, *args):
        self.calls += 1
        if sql.startswith("SET search_path"):
            sql = sql.rsplit(",", 1)[0] + f', "{self.standin}"'
            self.dropped = sql.split('"')[1]
        elif self.calls == 3 and self.dropped:
            killer = await self.asyncpg.connect(self.dsn)
            try:
                await killer.execute(f'DROP SCHEMA IF EXISTS "{self.dropped}" CASCADE')
            finally:
                await killer.close()
        return await self.conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self.conn, name)


class CreateUsesTheGuardTests(IsolatedSchemaGuardTests):
    """上面那條 deny 是直接呼叫 `_guard_sql`，證明不了 `create()` 有把它接上去。

    實測過：把 `create()` 裡的 prepend 拿掉，那三條依然全綠——假綠燈。
    這一條走的是真正的 `create()`。
    """

    async def test_create_stops_when_the_schema_vanishes_mid_run(self):
        conn = await self.asyncpg.connect(self.dsn)
        proxy = _SchemaVanishesMidRun(conn, self.standin, self.dsn, self.asyncpg)
        try:
            with self.assertRaises(self.asyncpg.exceptions.RaiseError) as caught:
                await db_isolated_schema.create(proxy, "qf_vanish")
            self.assertIn("ISOLATED_SCHEMA_LOST", str(caught.exception))
        finally:
            await conn.close()


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
