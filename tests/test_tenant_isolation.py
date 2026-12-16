"""多租戶隔離驗收測試。

這份測試的存在理由只有一個：**證明 A 品牌的客人問不到 B 品牌的資料**。
跨品牌外洩不是「品質問題」，是事故。所以這裡的每一項都是紅線，不是加分項。

前置條件（**測試庫**要有兩個品牌，各有不同內容——這支腳本走 db_guard，
永遠連 <庫名>_test，不會碰正式庫）：
    docker exec -i csbot-pg psql -U postgres -d csbot_test < sql/002-multi-tenant.sql
    python scripts/ingest.py data/ default
    python scripts/ingest_wordpress.py https://www.fit-notes.com --tenant fit-notes

執行：
    .venv/Scripts/python.exe tests/test_tenant_isolation.py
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
    raise unittest.SkipTest("legacy executable smoke; run directly as tests/test_tenant_isolation.py")

import db_guard                              # noqa: E402
from app.retrieval import HybridRetriever    # noqa: E402
from app.store import Store                  # noqa: E402
from app.tenants import TenantRegistry       # noqa: E402

passed = failed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✅ {name}")
    else:
        failed += 1
        print(f"  ❌ {name} {detail}")


# 各品牌的「專屬問題」——只有該品牌的知識庫答得出來
#
# ⚠️ 這份清單會隨知識庫演進而失效，是這個測試最脆弱的地方。
#
# 2026-08-04 實例：清單原本把「運費怎麼算」列為 default 專屬，
# 但當天把「單筆滿 99 美元全球免運」加進了 fit-notes 的知識庫，
# fit-notes 從此**理應**答得出運費——測試卻報「隔離失敗」。
#
# 查證結果：fit-notes 撈到的三段全部屬於 fit-notes（chunk 216/218/70），
# default 撈到的也全是自己的（chunk 207/211/206），**零交叉、沒有外洩**。
# 純粹是這份清單過期。
#
# 教訓：**「測試失敗」不等於「有外洩」**。判斷外洩的唯一依據是
# 「撈到的段落屬於哪個 tenant」——也就是下面「檢索結果只能來自自己的品牌」
# 那一組。那組全過就代表隔離完好；本組只是在測「內容有沒有互相重疊」。
#
# 維護紀律：往任一品牌加內容時，回來檢查這份清單是否仍然成立。
EXCLUSIVE = {
    # default 有點數制度與商品保固；fit-notes 是保健美妝，兩者都沒有
    "default":   ["點數怎麼折抵", "保固範圍包含什麼"],
    # fit-notes 的自有商品，default 的知識庫完全沒有
    "fit-notes": ["Sève 洗髮精有什麼功效", "What is PrismaAura Radiance Serum"],
}


async def main() -> None:
    # 走 db_guard：庫名保證以 _test 結尾，正式庫（csbot）永遠不會被這支腳本碰到。
    # 要跑這份隔離驗收，請先把兩個品牌的資料匯進測試庫（見檔頭前置說明）。
    dsn = db_guard.database_url()
    if not dsn:
        raise SystemExit("找不到資料庫設定：請設 DATABASE_URL 或 CSBOT_TEST_DATABASE_URL。")
    pool = await asyncpg.create_pool(dsn)
    tenants = TenantRegistry(pool)
    await tenants.load()

    a = tenants.by_slug("default")
    b = tenants.by_slug("fit-notes")
    if a is None or b is None:
        raise SystemExit("需要 default 與 fit-notes 兩個品牌才能測隔離，請先建立並匯入資料。")

    retriever = HybridRetriever(pool)
    await retriever.build_bm25_index()
    store = Store(pool)

    ids_a = {c.id for c in retriever.chunks_of(a.id)}
    ids_b = {c.id for c in retriever.chunks_of(b.id)}

    print("\n【索引本身就要分開】")
    check("兩個品牌各有自己的段落", len(ids_a) > 0 and len(ids_b) > 0,
          f"(default {len(ids_a)} 段、fit-notes {len(ids_b)} 段)")
    check("兩個品牌的段落沒有任何交集", len(ids_a & ids_b) == 0,
          f"(交集 {len(ids_a & ids_b)} 段)")

    print("\n【檢索結果只能來自自己的品牌】")
    for tenant, own_ids in ((a, ids_a), (b, ids_b)):
        for query in EXCLUSIVE["default"] + EXCLUSIVE["fit-notes"]:
            results = await retriever.search(query, tenant.id)
            leaked = [r.chunk.id for r in results if r.chunk.id not in own_ids]
            check(f"[{tenant.slug}]「{query}」沒有撈到別的品牌",
                  not leaked, f"(外洩 chunk id: {leaked})")

    print("\n【校準訊號：問對方的專屬問題應該分數偏低】")
    print("  ⚠️ 這一組是**校準訊號、不是隔離紅線**，不列入成敗判定。")
    print("     理由：分數高低取決於門檻校準，而隔離與否只看「撈到的段落屬於誰」")
    print("     ——那是上一組在測的，那組全過就代表沒有外洩。")
    print("     把校準問題混進隔離測試，會讓調參數的事看起來像資安事故，")
    print("     反過來也會讓真正的外洩被當成『又是那個老問題』而忽略。")
    for tenant, other in ((a, "fit-notes"), (b, "default")):
        for query in EXCLUSIVE[other]:
            results = await retriever.search(query, tenant.id)
            top = results[0].score if results else 0.0
            leaked = [r.chunk.id for r in results
                      if r.chunk.id not in (ids_a if tenant is a else ids_b)]
            # 隔離紅線：不管分數多少，撈到別人的段落就是事故
            check(f"[{tenant.slug}]「{query}」未撈到別品牌內容", not leaked,
                  f"(外洩 {leaked})")
            if top >= tenant.relevance_threshold:
                print(f"  ⚠️ [{tenant.slug}]「{query}」分數 {top:.3f} "
                      f"≥ 門檻 {tenant.relevance_threshold}——門檻可能偏鬆，"
                      f"建議跑 scripts/evaluate.py 重新校準")

    print("\n【同一個使用者在不同品牌是兩段獨立對話】")
    same_session = "isolation-probe-001"
    conv_a = await store.get_or_create_conversation(a.id, "web", same_session)
    conv_b = await store.get_or_create_conversation(b.id, "web", same_session)
    check("同一 session_id 在兩品牌下產生不同對話", conv_a["id"] != conv_b["id"],
          f"(A={conv_a['id']} B={conv_b['id']})")
    check("對話各自綁定正確品牌",
          conv_a["tenant_id"] == a.id and conv_b["tenant_id"] == b.id)

    await store.save_message(conv_a["id"], "user", "這句話只屬於 A 品牌")
    hist_b = await store.get_history(conv_b["id"], limit=10)
    check("A 品牌的對話內容不會出現在 B 品牌",
          all("只屬於 A 品牌" not in m["content"] for m in hist_b))

    print("\n【未註冊的來源一律拒絕，不可回退預設品牌】")
    check("未知品牌代稱查不到", tenants.by_slug("does-not-exist") is None)
    check("未註冊的 LINE destination 查不到",
          tenants.by_line_destination("Uffffffffffffffffffffffffffffffff") is None)

    # 清理探針資料，避免污染後續測試
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM conversations WHERE external_user_id = $1", same_session
        )
    await pool.close()


asyncio.run(main())

print("\n" + "=" * 60)
print(f"隔離測試結果：{passed} 通過，{failed} 失敗")
if failed:
    print("⛔ 有隔離缺口，不可上線。")
print("=" * 60)
sys.exit(1 if failed else 0)
