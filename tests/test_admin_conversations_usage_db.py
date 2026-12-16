"""後台的對話明細與用量統計：租戶邊界要擋得住，分類數字要算得對。

這在驗什麼、為什麼重要：

`app/observability.py` 裡的 `CONVERSATION_DETAIL_SQL` 與 `USAGE_SQL` 是後台兩個
「一眼就會被相信」的畫面——某一通對話的內容，以及每個品牌用了多少。它們有兩個要害：

  1. **租戶邊界**：對話明細是用 `tenant_id = ANY($2)` 過濾的。這個條件寫錯或漏寫，
     A 品牌的客服就會看到 B 品牌顧客的對話全文。這是外洩，不是顯示錯誤。
  2. **分類語意**：用量統計靠 `model_used` 把回答分成快取／模型／真人／本地／未分類。
     這幾個 FILTER 條件互相排斥又要涵蓋全部，少一種或重複算一種，
     成本與自動化率的數字就是錯的，而錯的數字看起來跟對的一模一樣。

這兩件事都必須讓真的 PostgreSQL 跑一次才驗得出來：SQL 字串裡有 `tenant_id` 這幾個字，
不代表它真的過濾掉了東西；FILTER 條件寫在那裡，也不代表它落在正確的那一格。

這個檔案原本只有 `async def main()`，pytest 收集到 0 個測試，
所以上面兩項保護從來沒有在任何一次 `verify.sh` 裡跑過。

原本的寫法是在正式資料庫上開交易、寫入、最後 rollback，並依賴正式資料裡
「至少有兩個 tenant」。現在改成在隨機命名的隔離 schema 裡自己造資料
（見 tests/db_isolated_schema.py），好處有兩個：不碰正式資料表，
而且因為資料是自己造的，斷言可以從「至少幾筆」收緊成「剛好幾筆」。
沒有資料庫時的處置走共用閘門 tests/db_guard.py。
"""
from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # 直接執行本檔時也找得到共用模組

import db_isolated_schema
from app.observability import CONVERSATION_DETAIL_SQL, USAGE_SQL

WHAT = "後台對話明細的租戶邊界與用量統計的分類語意，"

# 一通對話裡刻意放滿五種來源，外加一則顧客訊息。
# 每一種只放一則，這樣任何一格算錯（少算、多算、算到別格）都會讓數字對不上。
MESSAGES = [
    ("user", "hello", None, None),
    ("assistant", "cached", "cache", 20),          # 快取
    ("assistant", "generated", "flash", 100),      # 模型
    ("assistant", "flow", None, None),             # 未分類（走固定流程，沒有模型）
    ("assistant", "human", "human-agent", None),   # 真人
    ("assistant", "menu", "local-menu", 0),        # 本地
]


class ObservabilityContractTests(unittest.TestCase):
    """不需要資料庫的底線檢查：查詢一定要帶租戶過濾。"""

    def test_both_queries_filter_by_tenant(self):
        for name, sql in (("CONVERSATION_DETAIL_SQL", CONVERSATION_DETAIL_SQL),
                          ("USAGE_SQL", USAGE_SQL)):
            normalized = sql.replace(" ", "")
            self.assertIn("tenant_id", normalized, f"{name} 沒有租戶過濾")
            self.assertIn("ANY(", normalized, f"{name} 沒有用允許清單過濾")


class ObservabilityDatabaseTests(db_isolated_schema.IsolatedSchemaTestCase):
    WHAT = WHAT
    PREFIX = "qf_obs"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.pool.acquire() as conn:
            service = await conn.fetchval("SELECT id FROM services ORDER BY id LIMIT 1")
            self.tenant_a = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'obs-a','Obs A','{}') RETURNING id", service)
            self.tenant_b = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'obs-b','Obs B','{}') RETURNING id", service)
            self.conv_a = await conn.fetchval(
                "INSERT INTO conversations(tenant_id,channel,external_user_id)"
                " VALUES($1,'web','obs-user-a') RETURNING id", self.tenant_a)
            self.conv_b = await conn.fetchval(
                "INSERT INTO conversations(tenant_id,channel,external_user_id)"
                " VALUES($1,'web','obs-user-b') RETURNING id", self.tenant_b)
            for role, content, model, latency in MESSAGES:
                await conn.execute(
                    "INSERT INTO messages(conversation_id,role,content,model_used,latency_ms)"
                    " VALUES($1,$2,$3,$4,$5)", self.conv_a, role, content, model, latency)

    async def _counts(self):
        async with self.pool.acquire() as conn:
            return tuple(await conn.fetchrow(
                "SELECT (SELECT count(*) FROM conversations) c,"
                "       (SELECT count(*) FROM messages) m,"
                "       (SELECT count(*) FROM handoffs) h"))

    async def test_conversation_detail_is_hidden_from_another_tenant(self):
        async with self.pool.acquire() as conn:
            blocked = await conn.fetchrow(CONVERSATION_DETAIL_SQL, self.conv_a, [self.tenant_b])
        self.assertIsNone(
            blocked,
            "B 租戶查得到 A 租戶的對話明細，這是顧客對話全文的跨品牌外洩")

    async def test_conversation_detail_is_visible_to_its_own_tenant(self):
        async with self.pool.acquire() as conn:
            allowed = await conn.fetchrow(CONVERSATION_DETAIL_SQL, self.conv_a, [self.tenant_a])
        self.assertIsNotNone(allowed, "自己的對話反而查不到，過濾條件寫過頭了")
        self.assertEqual(allowed["id"], self.conv_a)
        self.assertEqual(allowed["tenant_id"], self.tenant_a)

    async def test_usage_counts_each_answer_source_exactly_once(self):
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(USAGE_SQL, [self.tenant_a])
        self.assertEqual([row["id"] for row in rows], [self.tenant_a],
                         "只允許看 A 租戶時卻回了別的租戶")
        row = rows[0]
        self.assertEqual(row["customer_messages"], 1)
        self.assertEqual(row["assistant_messages"], 5)
        # 五則助理回答要剛好落在五個不同的格子裡，一格一則。
        self.assertEqual(row["cache_answers"], 1)
        self.assertEqual(row["model_answers"], 1)
        self.assertEqual(row["human_answers"], 1)
        self.assertEqual(row["local_answers"], 1)
        self.assertEqual(row["unclassified_answers"], 1)
        self.assertEqual(
            row["cache_answers"] + row["model_answers"] + row["human_answers"]
            + row["local_answers"] + row["unclassified_answers"],
            row["assistant_messages"],
            "五種分類加起來必須等於助理回答總數：不能有回答沒被分類，也不能被算兩次")
        # 只有帶 latency_ms 的三則該進平均，沒填的不能被當成 0 拉低數字。
        self.assertEqual(row["latency_samples"], 3)

    async def test_usage_does_not_leak_other_tenants_rows(self):
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(USAGE_SQL, [self.tenant_b])
        self.assertEqual([row["id"] for row in rows], [self.tenant_b])
        # B 租戶只有一通空對話，A 的六則訊息一則都不該算進來。
        self.assertEqual(rows[0]["assistant_messages"], 0)
        self.assertEqual(rows[0]["customer_messages"], 0)

    async def test_both_queries_are_read_only(self):
        # 這兩段 SQL 是後台的唯讀報表。哪天有人在裡面塞了 CTE 寫入，
        # 或是接了會產生副作用的函式，這裡的前後筆數就會對不上。
        before = await self._counts()
        async with self.pool.acquire() as conn:
            await conn.fetchrow(CONVERSATION_DETAIL_SQL, self.conv_a, [self.tenant_a])
            await conn.fetch(USAGE_SQL, [self.tenant_a, self.tenant_b])
        self.assertEqual(before, await self._counts(),
                         "查一次報表就改動了資料筆數，這兩段查詢有副作用")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
