"""檢索分層診斷：正確段落在哪一層掉出去。

回答的問題：口語問法失敗，是「召回沒撈到」還是「重排序打低分」？
這兩者的解法完全不同——前者要補知識庫或改召回，後者才需要換 reranker。

用法：
    python scripts/diagnose-recall.py                 # 用預設 reranker
    RERANKER_URL=http://127.0.0.1:18082/rerank python scripts/diagnose-recall.py
"""
from __future__ import annotations

import asyncio
import os
import sys

import asyncpg

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import settings          # noqa: E402
from scripts.script_db_guard import guard_script_database
from app.retrieval import HybridRetriever, rerank  # noqa: E402

# (問句, 期望命中的文件標題關鍵字)
CASES = [
    ("什麼時候會到貨", "出貨與到貨時間"),
    ("出貨要多久", "出貨與到貨時間"),
    ("到貨時間", "出貨與到貨時間"),
    ("東西還沒到怎麼辦", "東西還沒收到怎麼辦"),
    ("我的包裹到哪了", "包裹目前在哪裡"),
    ("運費怎麼算", "運費怎麼計算"),
    ("保固多久", "商品保固範圍"),
    ("點數怎麼折抵", "會員點數如何使用"),
]


def _rank_of(target_ids: set[int], ranking: list[int]) -> str:
    for i, cid in enumerate(ranking, start=1):
        if cid in target_ids:
            return f"#{i}"
    return "—"


async def main() -> None:
    guard_script_database(settings.database_url, script=__file__, writes=False)
    pool = await asyncpg.create_pool(settings.database_url, min_size=1, max_size=4)
    retriever = HybridRetriever(pool)
    await retriever.build_bm25_index()

    print(f"reranker = {settings.reranker_url}")
    print(f"門檻 MIN_RELEVANCE_SCORE = {settings.min_relevance_score}\n")
    header = f"{'問句':<18} {'BM25':<7} {'向量':<7} {'RRF20':<7} {'重排分數':<10} {'結果'}"
    print(header)
    print("-" * 72)

    for query, expect_title in CASES:
        # 章節標題被切在 content 的第一行，不在 document 的 title 欄位
        target_ids = {c.id for c in retriever._chunks if expect_title in c.content}
        if not target_ids:
            print(f"{query:<18} 找不到期望文件「{expect_title}」，跳過")
            continue

        bm25_ids = retriever._bm25_recall(query, settings.recall_top_k)
        try:
            vector_ids = await retriever._vector_recall(query, settings.recall_top_k)
        except Exception as exc:
            print(f"{query:<18} 向量檢索失敗：{exc}")
            vector_ids = []

        fused = retriever.rrf_fuse(bm25_ids, vector_ids)[: settings.rerank_top_k]
        by_id = {c.id: c for c in retriever._chunks}
        candidates = [by_id[i] for i in fused if i in by_id]

        score_txt, verdict = "—", "候選集沒有正確段落"
        if candidates:
            scores = await rerank(query, [c.content for c in candidates])
            pairs = sorted(zip(candidates, scores), key=lambda x: x[1], reverse=True)
            hit = next((s for c, s in pairs if c.id in target_ids), None)
            top_score = pairs[0][1]
            if hit is not None:
                score_txt = f"{hit:.3f}"
                if hit >= settings.min_relevance_score:
                    verdict = "✅ 過門檻"
                elif _rank_of(target_ids, fused) != "—":
                    verdict = f"❌ 有召回但分數低（最高分 {top_score:.3f}）"
            else:
                verdict = "❌ 正確段落未進候選"

        print(
            f"{query:<18} {_rank_of(target_ids, bm25_ids):<7} "
            f"{_rank_of(target_ids, vector_ids):<7} {_rank_of(target_ids, fused):<7} "
            f"{score_txt:<10} {verdict}"
        )

    await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
