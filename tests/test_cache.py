"""語意快取驗收測試。

需要：真的 PostgreSQL（pgvector）＋ 真的 embedding 服務。不需要 LLM 金鑰——
這裡測的是快取本身，不是生成品質。

前置（注意：這支腳本走 db_guard，永遠連測試庫 <庫名>_test，不會碰正式庫）：
    docker exec -i csbot-pg psql -U postgres -d csbot_test < sql/schema.sql
    docker exec -i csbot-pg psql -U postgres -d csbot_test < sql/002-multi-tenant.sql
    docker exec -i csbot-pg psql -U postgres -d csbot_test < sql/003-service-management.sql
    docker exec -i csbot-pg psql -U postgres -d csbot_test < sql/004-answer-cache.sql

執行：
    .venv/Scripts/python.exe tests/test_cache.py

最重要的一項是「不同品牌的相同問題不會互相命中」。快取存的是**成品答案**，
命中後會原封不動送給客戶，中間沒有任何閘門會再看一次——
所以快取層的跨品牌外洩比檢索層的更嚴重，是紅線不是加分項。

測試資料用專屬的臨時品牌（slug 前綴 cachetest-），結束一律刪除；
tenants 的外鍵是 ON DELETE CASCADE，刪品牌就會連快取與版本列一起清掉。
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest

import asyncpg

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # 找得到 db_guard

# 直接執行不會載入 conftest.py，用錯直譯器的攔截沒機會跑（理由見 venv_guard）。
import venv_guard  # noqa: E402

venv_guard.refuse_foreign_interpreter()

if __name__ != "__main__":
    raise unittest.SkipTest("legacy executable smoke; run directly as tests/test_cache.py")

import db_guard                          # noqa: E402
from app import cache                    # noqa: E402

passed = failed = 0

SLUG_A = "cachetest-a"
SLUG_B = "cachetest-b"

# 兩個品牌問「同一句話」，但答案完全不同——這樣一旦串味，測試就看得出來
QUESTION = "運費要多少錢？"
ANSWER_A = "A 品牌：單筆滿 1000 元免運，未達門檻運費 60 元。"
ANSWER_B = "B 品牌：全站不分金額一律免運。"


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✅ {name}")
    else:
        failed += 1
        print(f"  ❌ {name} {detail}")


async def create_tenant(pool, slug: str) -> int:
    """建立臨時測試品牌。

    service_id 是 sql/003 加的 NOT NULL 欄位（後台分組用，不是隔離邊界），
    這裡沿用既有的第一個服務，不另外造一個——測試不該在維運資料上長出新東西。
    """
    async with pool.acquire() as conn:
        service_id = await conn.fetchval("SELECT id FROM services ORDER BY id LIMIT 1")
        if service_id is None:
            raise SystemExit(
                "services 表是空的。先套用 sql/003-service-management.sql。"
            )
        return await conn.fetchval(
            """
            INSERT INTO tenants (slug, name, service_id) VALUES ($1, $2, $3)
            ON CONFLICT (slug) DO UPDATE SET name = EXCLUDED.name
            RETURNING id
            """,
            slug, f"快取測試品牌 {slug}", service_id,
        )


async def cleanup(pool) -> None:
    """刪品牌即可——answer_cache / kb_versions 的外鍵都是 ON DELETE CASCADE。"""
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM tenants WHERE slug = ANY($1::text[])",
                           [SLUG_A, SLUG_B])


class FakeReply:
    """模擬 chat_core.Reply，用來測 is_cacheable 的收錄判準。"""

    def __init__(self, **kw):
        self.text = kw.get("text", "答案")
        self.handoff = kw.get("handoff", False)
        self.handoff_reason = kw.get("handoff_reason")
        self.cited_chunk_ids = kw.get("cited_chunk_ids", [101])


async def main() -> None:
    # 走 db_guard：庫名保證以 _test 結尾，正式庫（csbot）永遠不會被這支腳本碰到。
    dsn = db_guard.database_url()
    if not dsn:
        raise SystemExit("找不到資料庫設定：請設 DATABASE_URL 或 CSBOT_TEST_DATABASE_URL。")
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4)

    async with pool.acquire() as conn:
        exists = await conn.fetchval("SELECT to_regclass('public.answer_cache')")
    if exists is None:
        await pool.close()
        raise SystemExit(
            "answer_cache 資料表不存在。先把遷移套到**測試庫**（見檔頭前置說明）：\n"
            "  docker exec -i csbot-pg psql -U postgres -d csbot_test < sql/004-answer-cache.sql"
        )

    await cleanup(pool)          # 前一次跑到一半留下的殘骸
    a = await create_tenant(pool, SLUG_A)
    b = await create_tenant(pool, SLUG_B)

    try:
        # -----------------------------------------------------------
        print("\n【寫入與命中】")
        cache_id = await cache.store(
            pool, a, QUESTION, ANSWER_A,
            sources=["https://example.com/shipping"], cited_chunk_ids=[101, 102],
        )
        check("成功寫入快取", cache_id is not None)

        first = await cache.lookup(pool, a, QUESTION)
        check("同一問題第二次命中快取", first is not None)
        if first:
            check("命中的答案正確", first["answer"] == ANSWER_A,
                  f"(拿到 {first['answer']!r})")
            check("相似度接近 1（同一句話）", first["similarity"] > 0.99,
                  f"(相似度 {first['similarity']:.4f})")
            check("來源網址有帶回來", first["sources"] == ["https://example.com/shipping"],
                  f"(拿到 {first['sources']!r})")
            check("引用段落有帶回來", first["cited_chunk_ids"] == [101, 102],
                  f"(拿到 {first['cited_chunk_ids']!r})")

        async with pool.acquire() as conn:
            hits = await conn.fetchval(
                "SELECT hit_count FROM answer_cache WHERE id = $1", cache_id)
            used = await conn.fetchval(
                "SELECT last_used_at FROM answer_cache WHERE id = $1", cache_id)
        check("命中會累加 hit_count", hits == 1, f"(hit_count = {hits})")
        check("命中會更新 last_used_at", used is not None)

        # -----------------------------------------------------------
        print("\n【跨租戶隔離（紅線）】")
        leaked = await cache.lookup(pool, b, QUESTION)
        check("B 品牌問同一句話不會命中 A 品牌的快取", leaked is None,
              f"(外洩答案：{leaked['answer'] if leaked else ''!r})")

        # B 自己也存一份同樣問法但不同答案，確認兩邊各拿各的
        await cache.store(pool, b, QUESTION, ANSWER_B, sources=[], cited_chunk_ids=[201])
        got_a = await cache.lookup(pool, a, QUESTION)
        got_b = await cache.lookup(pool, b, QUESTION)
        check("A 拿到 A 的答案", got_a is not None and got_a["answer"] == ANSWER_A,
              f"(拿到 {got_a['answer'] if got_a else None!r})")
        check("B 拿到 B 的答案", got_b is not None and got_b["answer"] == ANSWER_B,
              f"(拿到 {got_b['answer'] if got_b else None!r})")
        check("兩者不是同一列", got_a and got_b and got_a["cache_id"] != got_b["cache_id"])

        async with pool.acquire() as conn:
            wrong_tenant = await conn.fetchval(
                "SELECT count(*) FROM answer_cache WHERE tenant_id = $1 AND answer = $2",
                a, ANSWER_B,
            )
        check("A 品牌的快取列裡沒有 B 的答案", wrong_tenant == 0)

        # -----------------------------------------------------------
        print("\n【知識庫改版後舊快取失效】")
        before = await cache.current_version(pool, a)
        new_version = await cache.bump_version(pool, a)
        check("版本號有遞增", new_version == before + 1,
              f"({before} → {new_version})")

        stale = await cache.lookup(pool, a, QUESTION)
        check("bump_version 之後舊快取不再命中", stale is None,
              f"(仍命中：{stale['answer'] if stale else ''!r})")

        untouched = await cache.lookup(pool, b, QUESTION)
        check("只影響被 bump 的品牌，B 的快取不受影響", untouched is not None)

        await cache.store(pool, a, QUESTION, ANSWER_A + "（新版）", cited_chunk_ids=[103])
        refreshed = await cache.lookup(pool, a, QUESTION)
        check("新版本重新寫入後可再命中",
              refreshed is not None and refreshed["answer"].endswith("（新版）"),
              f"(拿到 {refreshed['answer'] if refreshed else None!r})")

        # -----------------------------------------------------------
        print("\n【相似度低於門檻不命中】")
        far = await cache.lookup(pool, a, "你們的辦公室養了幾隻貓？")
        check("完全不相干的問題不命中", far is None,
              f"(誤命中：{far['answer'] if far else ''!r})")

        # 門檻本身要真的有作用：把門檻拉到 1.01（不可能達到）就該全部落空
        impossible = await cache.lookup(pool, a, QUESTION, threshold=1.01)
        check("門檻拉到 1.01 時連完全相同的問句也不命中", impossible is None)

        # 反過來，門檻放到 0 時不相干的問題就會命中——證明擋住它的確實是門檻
        loose = await cache.lookup(pool, a, "你們的辦公室養了幾隻貓？", threshold=0.0)
        check("門檻放到 0 時才會命中（證明是門檻在擋，不是查不到）", loose is not None)

        # -----------------------------------------------------------
        print("\n【收錄判準：只有通過驗證的成功回答可以進快取】")
        check("正常回答可收錄", cache.is_cacheable(FakeReply()) is True)
        check("轉真人不可收錄",
              cache.is_cacheable(FakeReply(handoff=True, handoff_reason="high_risk")) is False)
        check("引用造假不可收錄",
              cache.is_cacheable(FakeReply(handoff=True, handoff_reason="fabricated_citation")) is False)
        check("未接地不可收錄",
              cache.is_cacheable(FakeReply(handoff=True, handoff_reason="ungrounded")) is False)
        check("有 handoff_reason 但 handoff 旗標沒設也不可收錄",
              cache.is_cacheable(FakeReply(handoff_reason="model_declined")) is False)
        check("沒有任何引用不可收錄",
              cache.is_cacheable(FakeReply(cited_chunk_ids=[])) is False)
        check("空答案不可收錄", cache.is_cacheable(FakeReply(text="   ")) is False)
        check("None 不可收錄", cache.is_cacheable(None) is False)

        # -----------------------------------------------------------
        print("\n【清除】")
        stats_a = await cache.stats(pool, a)
        check("stats 回報得出筆數", stats_a["total"] >= 1, f"({stats_a})")

        removed = await cache.clear(pool, a)
        check("clear 指定品牌有刪到東西", removed >= 1, f"(刪除 {removed} 筆)")
        check("清掉後查不到", await cache.lookup(pool, a, QUESTION) is None)

        async with pool.acquire() as conn:
            b_left = await conn.fetchval(
                "SELECT count(*) FROM answer_cache WHERE tenant_id = $1", b)
        check("clear 指定品牌不會誤刪別的品牌", b_left >= 1, f"(B 還有 {b_left} 筆)")

    finally:
        await cleanup(pool)
        async with pool.acquire() as conn:
            left = await conn.fetchval(
                """
                SELECT count(*) FROM answer_cache a
                JOIN tenants t ON t.id = a.tenant_id
                WHERE t.slug = ANY($1::text[])
                """,
                [SLUG_A, SLUG_B],
            )
        check("測試資料已清乾淨", left == 0, f"(殘留 {left} 筆)")
        await pool.close()


asyncio.run(main())

print("\n" + "=" * 60)
print(f"快取測試結果：{passed} 通過，{failed} 失敗")
if failed:
    print("⛔ 快取不可上線。跨租戶或失效機制有缺口時尤其不可以。")
print("=" * 60)
sys.exit(1 if failed else 0)
