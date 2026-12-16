"""整合測試：真的連 PostgreSQL、真的跑向量檢索與 BM25、真的寫對話紀錄。

前置：
  1. 資料庫已建好並匯入知識庫（scripts/ingest.py）
  2. tests/stub_services.py 已啟動（或已接上真的 embedding / reranker）

執行（要用專案 .venv 的直譯器，用錯的會當場以 97 中止）：
  Windows        DATABASE_URL=... EMBEDDING_URL=... RERANKER_URL=... .venv\\Scripts\\python.exe tests/test_integration.py
  macOS / Linux  DATABASE_URL=... EMBEDDING_URL=... RERANKER_URL=... ./.venv/bin/python tests/test_integration.py
  （DATABASE_URL 的庫名會被 db_guard 改寫成 <庫名>_test；要直接指定測試庫
    請改設 CSBOT_TEST_DATABASE_URL，庫名必須以 _test 結尾。）

LLM 呼叫仍以假回應替代——這裡要驗證的是資料庫與檢索管線，不是模型品質。
"""
from __future__ import annotations

import asyncio
import pathlib
import sys

import asyncpg

# 底下的結果是用 ✅／❌ 印的，而 Windows 主控台預設是 gbk，編不出這兩個字元。
# 少了這一行，這支在這台機器上會在第一項就 UnicodeEncodeError 中止
# （同一個病在 test_offline.py 已實測過）。
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # 找得到 db_guard

import db_guard  # noqa: E402
from app import llm  # noqa: E402
from app.chat_core import ChatCore  # noqa: E402
from app.tenants import TenantRegistry  # noqa: E402
from app.retrieval import HybridRetriever  # noqa: E402
from app.store import Store  # noqa: E402

passed = failed = 0


def check(name: str, actual, expected) -> None:
    global passed, failed
    if actual == expected:
        passed += 1
        print(f"  ✅ {name}")
    else:
        failed += 1
        print(f"  ❌ {name}\n       預期：{expected!r}\n       實際：{actual!r}")


def check_true(name: str, cond, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✅ {name}")
    else:
        failed += 1
        print(f"  ❌ {name} {detail}")


TENANT = None      # 由 main() 從資料庫載入，測試固定用 default 品牌


async def main() -> None:
    global TENANT
    # 走 db_guard：庫名保證以 _test 結尾，正式庫（csbot）永遠不會被這支腳本碰到。
    dsn = db_guard.database_url()
    if not dsn:
        raise SystemExit("找不到資料庫設定：請設 DATABASE_URL 或 CSBOT_TEST_DATABASE_URL。")
    pool = await asyncpg.create_pool(dsn)

    tenants = TenantRegistry(pool)
    await tenants.load()
    TENANT = tenants.by_slug("default")
    if TENANT is None:
        raise SystemExit("找不到 default 品牌，請先套用 sql/002-multi-tenant.sql")

    retriever = HybridRetriever(pool)
    await retriever.build_bm25_index()
    store = Store(pool)

    print("\n【索引建立】")
    own = retriever.chunks_of(TENANT.id)
    check_true("BM25 索引已載入知識庫段落", len(own) > 0, f"(載入 {len(own)} 段)")

    print("\n【向量檢索（pgvector）】")
    vec_ids = await retriever._vector_recall("運費多少錢", TENANT.id, 5)
    check_true("向量檢索有回傳結果", len(vec_ids) > 0, f"(回傳 {len(vec_ids)} 筆)")

    print("\n【BM25 檢索】")
    bm25_ids = retriever._bm25_recall("運費", TENANT.id, 5)
    check_true("BM25 檢索有回傳結果", len(bm25_ids) > 0, f"(回傳 {len(bm25_ids)} 筆)")

    print("\n【完整混合檢索】")
    cases = [
        ("運費怎麼算", "運費"),
        ("多久會到貨", "出貨"),
        ("點數怎麼折抵", "點數"),
        ("保固多久", "保固"),
    ]
    for question, keyword in cases:
        results = await retriever.search(question, TENANT.id)
        top_content = results[0].chunk.content if results else ""
        check_true(
            f"「{question}」檢索到正確段落",
            keyword in top_content,
            f"(實際檢索到：{top_content[:25]!r}，分數 {results[0].score if results else 0:.3f})",
        )

    print("\n【不相關問題應得到低分】")
    results = await retriever.search("今天天氣如何", TENANT.id)
    top = results[0].score if results else 0.0
    check_true("不相關問題分數低於門檻",
               top < TENANT.relevance_threshold,
               f"(分數 {top:.3f}，門檻 {TENANT.relevance_threshold})")

    print("\n【對話狀態儲存】")
    conv = await store.get_or_create_conversation(TENANT.id, "web", "test-session-001")
    check("建立對話成功", conv["channel"], "web")
    check("預設語言為繁中", conv["preferred_lang"], "zh-TW")

    conv2 = await store.get_or_create_conversation(TENANT.id, "web", "test-session-001")
    check("重複取得回傳同一筆對話", conv2["id"], conv["id"])

    await store.save_message(conv["id"], "user", "運費多少")
    await store.save_message(conv["id"], "assistant", "標準運費 60 元。",
                             top_score=0.82, cited_chunk_ids=[1],
                             model_used="flash", latency_ms=1200)
    history = await store.get_history(conv["id"])
    check("對話紀錄筆數正確", len(history), 2)
    check("對話紀錄為時間正序", history[0]["role"], "user")

    print("\n【低分連續次數統計】")
    await store.save_message(conv["id"], "assistant", "無法回答",
                             top_score=0.1, handoff_reason="low_confidence")
    streak = await store.count_recent_low_score(conv["id"], TENANT.relevance_threshold)
    check("正確算出連續低分次數", streak, 1)

    print("\n【轉真人工單】")
    await store.create_handoff(conv["id"], "low_confidence", "zh-TW")
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT reason, transcript, lang FROM handoffs WHERE conversation_id = $1",
            conv["id"],
        )
        status = await conn.fetchval(
            "SELECT status FROM conversations WHERE id = $1", conv["id"]
        )
    check("工單原因正確", row["reason"], "low_confidence")
    check_true("工單帶完整對話脈絡", "運費多少" in row["transcript"])
    check("對話狀態轉為 handoff", status, "handoff")

    print("\n【知識缺口 view】")
    # 迴歸測試：handoff_reason 記在 assistant 訊息上，
    # view 必須往前抓到對應的「客戶問句」，否則整張表會是空的。
    async with pool.acquire() as conn:
        gaps = await conn.fetch(
            """
            SELECT user_question, handoff_reason FROM v_knowledge_gaps
            WHERE handoff_reason = 'low_confidence'
            """
        )
    check_true("v_knowledge_gaps 有抓到轉真人紀錄", len(gaps) > 0,
               f"(查到 {len(gaps)} 筆)")
    check_true("缺口紀錄帶得出客戶原始問句",
               any(g["user_question"] for g in gaps))

    print("\n【端到端對話（真檢索 + 假 LLM）】")

    async def fake_json(system, messages, **kwargs):
        # 從真實檢索結果裡取出第一個 chunk 編號來引用，模擬正常模型行為
        ctx = messages[-1]["content"]
        import re
        ids = re.findall(r"\[chunk:(\d+)\]", ctx)
        cid = int(ids[0]) if ids else 1
        return {"answerable": True, "answer": f"標準運費為 60 元 [chunk:{cid}]。",
                "cited_chunk_ids": [cid], "confidence": 0.9}

    async def fake_text(system, messages, **kwargs):
        return "運費怎麼計算"

    llm.complete_json = fake_json
    llm.complete = fake_text

    core = ChatCore(retriever)
    # 注意：stub reranker 是「詞彙重疊率」，不是語意模型。
    # 「運費多少」這種同義改寫在 stub 下只會拿到約 0.33 分而被門檻擋下——
    # 這正是為什麼正式環境一定要換成真的 BGE-reranker：
    # 語意相近但用詞不同的問法，才是客服的日常。
    reply = await core.handle("運費怎麼計算", TENANT, lang="zh-TW")
    check("端到端回答成功（未轉真人）", reply.handoff, False)
    check_true("有引用真實存在的段落",
               all(cid in {c.id for c in retriever.chunks_of(TENANT.id)}
                for cid in reply.cited_chunk_ids),
               f"(引用 {reply.cited_chunk_ids})")
    check_true("檢索分數已記錄", reply.top_score > 0, f"(分數 {reply.top_score:.3f})")

    reply2 = await core.handle("今天天氣如何", TENANT, lang="zh-TW")
    check("日常閒聊不誤轉真人", reply2.handoff, False)
    check_true("日常閒聊仍有簡短回覆", bool(reply2.text) and len(reply2.text) <= 300)

    # 清理測試資料
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM conversations WHERE external_user_id = 'test-session-001'")

    await pool.close()

    print("\n" + "=" * 60)
    print(f"整合測試結果：{passed} 通過，{failed} 失敗")
    print("=" * 60)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    asyncio.run(main())
