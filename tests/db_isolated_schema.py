"""在真資料庫裡開一個用完就丟的 schema，讓需要寫入的測試不必碰正式資料表。

為什麼需要這個檔案：

`tests/test_usage_ledger_db.py`、`tests/test_admin_preview_db.py`、
`tests/test_provider_online_usage_db.py` 這三個檔案原本是直接往正式的
`tenants` / `conversations` / `provider_usage_events` / `admin_preview_requests`
寫測試資料，跑完再自己 DELETE。這有兩個問題：

  1. 只要測試中途炸掉（斷言失敗、連線斷、Ctrl-C），cleanup 就不會跑完，
     測試租戶與對話就永久留在正式資料表裡。
  2. 它們還依賴正式資料的現況（「至少要有一個 service」、「至少要有兩個 tenant」），
     換一台乾淨的資料庫就跑不起來，而失敗原因看起來像程式壞了。

`tests/test_admin_invites_db.py` 已經示範過正確做法：開一個隨機命名的 schema，
在裡面建表、跑完、`DROP SCHEMA CASCADE`。這個檔案把那個做法抽出來共用，
差別是這裡直接套用 `sql/` 底下的正式遷移檔，而不是在測試裡手抄一份表定義——
手抄的表會跟真的 schema 漂移，於是測試驗的是一份不存在的資料庫。

兩個必要的特例，都寫在下面對應的地方：
  * 建表時 search_path 要帶上 public，因為 `vector` 型別由 public 的擴充提供；
  * 跑測試時 search_path **只給隔離 schema**，故意不帶 public。
    這樣萬一某張表沒建起來，查詢會直接報錯，而不是安靜地落到正式資料表上。
"""
from __future__ import annotations

import asyncio
import pathlib
import re
import sys
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # 直接執行測試檔時也找得到 db_guard

import db_guard

# 依相依順序套用的遷移檔。後面的檔案會引用前面建立的表，順序不能調。
CORE_MIGRATIONS = (
    "schema.sql",
    "002-multi-tenant.sql",
    "003-service-management.sql",
    "004-answer-cache.sql",
    "006-admin-rbac.sql",
    "011-admin-preview.sql",
    "012-provider-usage-events.sql",
    "018-handoff-escalations.sql",   # 刀 A：去重計數欄，create_handoff 會讀寫
    "019-handoff-events.sql",        # 刀 B：事件流表＋結案狀態欄
    "020-ticket-summaries.sql",      # 刀 E：千問摘要欄
    "016-customer-profiles.sql",     # members 的相容層讀寫它的欄位
    "017-customer-contact.sql",
    "021-household-hints.sql",
    "022-member-core.sql",           # 會員核心：store 的對話與訊息路徑會寫 members
    "023-members-canonical.sql",     # members 升為唯一個資主表
    "026-multi-oa.sql",              # 一個品牌可以有多個 LINE 官方帳號
)
# 016/017/021（customer_profiles 家族）自 023 起進核心清單：members 相容層要用它們的欄位。

# 建完之後必須存在的表。少了任何一張就代表遷移檔的假設變了，
# 這時要讓測試紅在「schema 沒建起來」，而不是紅在後面某個看不懂的地方。
REQUIRED_TABLES = (
    "services", "tenants", "conversations", "messages", "handoffs",
    "admin_users", "admin_preview_requests", "provider_usage_events",
    "answer_cache", "kb_documents", "kb_chunks",
    "members", "member_events",
)

# 這幾條約束是靠 DO 區塊補上的（不是寫在 CREATE TABLE 裡），最容易被同名約束跳過。
REQUIRED_CONSTRAINTS = (
    "conversations_id_tenant_unique",          # provider_usage_events 的複合外鍵靠它
    "provider_usage_events_id_tenant_unique",  # 父事件同租戶靠它
    "provider_usage_parent_tenant_fk",
    "provider_usage_request_hash_check",       # 供應商原始 request id 不得原文落地
)


def _strip_transaction(sql: str) -> str:
    """拿掉遷移檔自己的 BEGIN/COMMIT。

    asyncpg 的 execute 已經在隱式交易裡，檔案裡再寫一次 BEGIN 會出現
    「交易中又開交易」的警告，而 COMMIT 會提前結束我們的批次。
    """
    return re.sub(r"^\s*(BEGIN|COMMIT);\s*$", "", sql, flags=re.MULTILINE)


# 遷移檔判斷「這個約束加過了沒」的寫法是
#     IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='xxx')
# 但 pg_constraint 是整個資料庫共用的，約束名稱不含 schema。所以在隔離 schema 裡跑時，
# 它會看到 public 那份同名約束、以為已經加過，隔離 schema 就少了那條 CHECK。
#
# 實測後果：`provider_usage_request_hash_check` 沒被建立，於是
# 「provider_request_id_hash 必須長得像雜湊」這條保護在隔離 schema 裡驗不到，
# 測試會紅在一個跟程式無關的地方。
#
# 這裡把判斷限定在當前 schema，讓遷移檔在隔離 schema 裡的行為，
# 等同於它在一個全新的正式資料庫上跑的行為（那裡只有 public，同名約束確實不存在）。
# 這是還原、不是放寬：跑完之後隔離 schema 拿到的是完整的約束集合。
#
# 附帶一提，這個寫法在正式環境也是個潛在地雷：只要有人在同一個資料庫裡開了第二個
# schema 並先建了同名約束，這幾個 ALTER TABLE 就會被靜靜跳過。已回報，不在本次範圍內修。
_CONNAME_CHECK = re.compile(r"(FROM\s+pg_constraint\s+WHERE\s+conname\s*=\s*'[a-z0-9_]+')",
                            re.IGNORECASE)


def scope_constraint_checks(sql: str) -> str:
    return _CONNAME_CHECK.sub(
        r"\1 AND connamespace = current_schema()::regnamespace", sql)


def _guard_sql(schema: str, migration: str) -> str:
    """貼在每個遷移檔前面，確認 search_path 的第一站還是隔離 schema。

    2026-09-02 抓到的事故：full suite 跑到一半，某次 `create()` 的
    `CREATE TABLE IF NOT EXISTS tenants` 沒有建進隔離 schema，接著的
    `INSERT INTO tenants` 就落到了 `public.tenants`。錯誤訊息裡那筆資料有
    10 個欄位（多了 003 才加的 service_id），而剛建好的隔離 tenants 只有 9 個——
    這是它打到正式資料表的鐵證。

    Postgres 決定「沒寫 schema 前綴的物件要建在哪」時，取的是 search_path 裡
    **第一個存在的** schema。隔離 schema 一旦消失，下一站就是 public，
    於是整份遷移檔安靜地套到正式資料表上，一個錯誤都不會噴。
    實際損害查得到：`public.tenants` 只有 4 筆，序列卻已經走到 197——
    中間 176 次都是被 `ON CONFLICT DO NOTHING` 吞掉的洩漏。

    這段 DO 區塊跟遷移檔在**同一次 execute**、也就是同一個隱含交易裡，
    所以它擋下來的時候，那個檔案一行都還沒生效。
    """
    return (
        "DO $guard$ BEGIN "
        f"IF current_schema() IS DISTINCT FROM '{schema}' THEN "
        "RAISE EXCEPTION "
        f"'ISOLATED_SCHEMA_LOST：套用 {migration} 前 current_schema() 是 %，不是 {schema}。"
        "search_path 退回去了，再跑下去會寫進正式資料表。', current_schema(); "
        "END IF; END $guard$;\n"
    )


async def create(conn, prefix: str, extra_migrations: tuple[str, ...] = ()) -> str:
    """建立隔離 schema 並套用核心遷移，回傳 schema 名稱。

    `conn` 用完之後 search_path 會停在這個 schema，呼叫端可以直接下 DDL 造資料。
    `extra_migrations` 讓個別測試在核心遷移之後追加自己需要的遷移檔
    （例如 knowledge_changes 需要 sql/009），套用方式與防護跟核心遷移完全相同。
    """
    schema = f"{prefix}_{uuid.uuid4().hex[:12]}"
    await conn.execute(f'CREATE SCHEMA "{schema}"')
    # 建表期間要看得到 public，唯一的理由是 `vector` 型別在那裡。
    # 先寫隔離 schema，所以 CREATE TABLE IF NOT EXISTS 會建在這裡，
    # 不會因為 public 已經有同名表就跳過——這點實測確認過。
    await conn.execute(f'SET search_path TO "{schema}", public')
    for name in CORE_MIGRATIONS + tuple(extra_migrations):
        sql = (ROOT / "sql" / name).read_text(encoding="utf-8")
        await conn.execute(
            _guard_sql(schema, name) + scope_constraint_checks(_strip_transaction(sql)))
    present = {row["table_name"] for row in await conn.fetch(
        "SELECT table_name FROM information_schema.tables WHERE table_schema=$1", schema)}
    missing = [name for name in REQUIRED_TABLES if name not in present]
    if missing:
        raise AssertionError(
            f"隔離 schema {schema} 少了這些表：{missing}。"
            "遷移檔的內容或順序變了，請先修好 tests/db_isolated_schema.py 的清單。")
    # 上面那個 conname 的坑會讓約束「安靜地不存在」，而少了約束的測試會紅在很遠的地方。
    # 這裡指名檢查幾條最容易被跳過的，讓失敗訊息直接指向真正的原因。
    constraints = {row["conname"] for row in await conn.fetch(
        "SELECT conname FROM pg_constraint WHERE connamespace=$1::regnamespace", schema)}
    absent = [name for name in REQUIRED_CONSTRAINTS if name not in constraints]
    if absent:
        raise AssertionError(
            f"隔離 schema {schema} 少了這些約束：{absent}。"
            "多半是遷移檔的 pg_constraint 判斷又被 public 的同名約束騙過去了。")
    return schema


async def drop(conn, schema: str) -> None:
    await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def pool_settings(schema: str) -> dict:
    """測試期間的 search_path：**只給隔離 schema**。

    故意不帶 public。少了一張表時我們要的是立刻紅，
    而不是安靜地寫進正式資料表——那正是這個檔案要消滅的風險。
    """
    return {"search_path": schema}


class IsolatedSchemaTestCase(unittest.IsolatedAsyncioTestCase):
    """需要寫入的資料庫測試共用的殼：走 db_guard 的閘門，並備妥隔離 schema 與連線池。

    子類別覆寫 `WHAT`（沒跑到時要告訴人「哪一項保護沒驗到」）與 `PREFIX`（schema 名稱前綴），
    之後直接用 `self.pool` 就好。schema 在 tearDown 一定會被丟掉，
    即使測試中途炸掉也一樣——這是它跟「自己 DELETE 收尾」最主要的差別。
    """

    WHAT = ""
    PREFIX = "qf_test"
    POOL_MAX_SIZE = 4
    EXTRA_MIGRATIONS: tuple = ()   # 子類別可加掛核心清單以外的遷移檔

    async def asyncSetUp(self):
        dsn = db_guard.require_database(self, self.WHAT)
        try:
            import asyncpg
        except ImportError as exc:
            db_guard.database_unavailable(
                self, f"裝不到 asyncpg：{exc}（pip install -r requirements.txt）", self.WHAT)
        self.dsn = dsn
        self.schema = None
        self.pool = None
        try:
            conn = await asyncio.wait_for(asyncpg.connect(dsn), timeout=10)
        except Exception as exc:
            db_guard.database_unavailable(self, f"連不上資料庫：{exc}", self.WHAT)
        try:
            self.schema = await create(conn, self.PREFIX, self.EXTRA_MIGRATIONS)
        finally:
            await conn.close()
        self.pool = await asyncpg.create_pool(
            dsn, min_size=1, max_size=self.POOL_MAX_SIZE,
            server_settings=pool_settings(self.schema))

    async def asyncTearDown(self):
        import asyncpg

        if self.pool is not None:
            await self.pool.close()
        if self.schema:
            conn = await asyncpg.connect(self.dsn)
            try:
                await drop(conn, self.schema)
            finally:
                await conn.close()
