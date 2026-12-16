"""混合檢索：BM25 + 向量雙路召回 → RRF 融合 → Cross-Encoder 重排序。

為什麼不用 PostgreSQL 內建全文檢索做 BM25：
    內建的 to_tsvector 不會斷中文詞（整句被當成一個 token），對繁中知識庫等於失效。
    要修得裝 pg_jieba / zhparser 擴充，維運麻煩。
    知識庫在數萬段以內時，用 Python 端 jieba + rank_bm25 在記憶體算又快又準，
    啟動時載入一次即可。真的長到百萬段再考慮換 Elasticsearch。
"""
from __future__ import annotations

import asyncio
import re
from collections import OrderedDict
import logging
import time
from dataclasses import dataclass
from typing import Sequence

import httpx
import jieba
from rank_bm25 import BM25Okapi

from . import http_client
from .config import settings
from .llm import ProviderCallFailed, normalize_provider_error
from .usage_ledger import (UsageContext, UsageLedgerUnavailable,
                           UsageTransitionInvalid, begin, fail,
                           mark_dispatched, succeed)

logger = logging.getLogger(__name__)

_CJK = re.compile(r"[一-鿿]")


@dataclass
class Chunk:
    id: int
    content: str
    title: str
    source_url: str | None = None


@dataclass
class ScoredChunk:
    chunk: Chunk
    score: float
    # 這段在 RRF 融合後的名次（1 = 兩路檢索共同認定最相關）。
    # 存在理由：重排序模型對短口語問句的分數極不穩定——
    # 【實測 2026-08-14】同樣撈到 fit-notes-supplement，
    #   「有哪些商品」0.847、「你們有什麼產品」0.126、「你們賣什麼」0.033，
    #   意思相同、分數差 25 倍。把「敢不敢答」全押在這一個分數上並不安全。
    # 融合名次是**獨立於重排序模型**的第二個訊號：名次 1 代表
    # BM25（字面）與向量（語意）兩路都認為這段最相關，這件事本身就有意義。
    fused_rank: int = 99


def tokenize(text: str) -> list[str]:
    """中英混合斷詞。中文用 jieba，英文用空白＋小寫。"""
    text = text.strip()
    if not text:
        return []
    if _CJK.search(text):
        # jieba 的 search 模式會多切出子詞，對短查詢的召回較友善
        return [t for t in jieba.cut_for_search(text) if t.strip()]
    return [t for t in re.split(r"\W+", text.lower()) if t]


class HybridRetriever:
    """啟動時把知識庫的 BM25 索引建在記憶體，向量檢索走 pgvector。

    多租戶：每個品牌一份獨立的 BM25 索引與段落清單，向量檢索在 SQL 層過濾。
    所有對外的檢索入口都必須帶 tenant_id——沒有「查全部」這個選項，
    因為那正是跨品牌外洩的形態。
    """

    def __init__(self, pool, *, onnx_engine=None):
        self._pool = pool
        self._bm25: dict[int, BM25Okapi] = {}
        self._chunks: dict[int, list[Chunk]] = {}
        self._onnx_engine = onnx_engine

    # ---------------- 索引 ----------------

    async def build_bm25_index(self) -> None:
        """從資料庫載入所有段落，依品牌各建一份 BM25 索引。

        知識庫更新後要重呼叫一次（POST /admin/reindex）。
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT c.id, c.tenant_id, c.content, d.title, d.source_url
                FROM kb_chunks c
                JOIN kb_documents d ON d.id = c.document_id
                ORDER BY c.tenant_id, c.id
                """
            )

        chunks: dict[int, list[Chunk]] = {}
        for r in rows:
            chunks.setdefault(r["tenant_id"], []).append(
                Chunk(id=r["id"], content=r["content"],
                      title=r["title"], source_url=r["source_url"])
            )

        bm25: dict[int, BM25Okapi] = {}
        for tenant_id, items in chunks.items():
            corpus = [tokenize(f"{c.title} {c.content}") for c in items]
            bm25[tenant_id] = BM25Okapi(corpus)

        self._chunks, self._bm25 = chunks, bm25
        if self._onnx_engine is not None and getattr(self._onnx_engine, "enabled", False):
            for tenant_id, items in chunks.items():
                try:
                    count = self._onnx_engine.index_chunks(tenant_id, items)
                    logger.info("ONNX 語意索引預熱完成：品牌 %s %d 段", tenant_id, count)
                except Exception:
                    logger.exception("ONNX 語意索引預熱失敗：品牌 %s", tenant_id)
        if not chunks:
            logger.warning("知識庫是空的，BM25 索引未建立")
            return
        logger.info(
            "BM25 索引建立完成：%s",
            "、".join(f"品牌 {tid} {len(v)} 段" for tid, v in chunks.items()),
        )

    def chunks_of(self, tenant_id: int) -> list[Chunk]:
        return self._chunks.get(tenant_id, [])

    # ---------------- 召回 ----------------

    def _bm25_recall(self, query: str, tenant_id: int, top_k: int) -> list[int]:
        """回傳 chunk id 的排名列表（僅限該品牌）。"""
        bm25 = self._bm25.get(tenant_id)
        items = self._chunks.get(tenant_id)
        if bm25 is None or not items:
            return []
        tokens = tokenize(query)
        if not tokens:
            return []
        scores = bm25.get_scores(tokens)
        ranked = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
        return [items[i].id for i in ranked[:top_k] if scores[i] > 0]

    async def _vector_recall(self, query: str, tenant_id: int, top_k: int,
                             usage_context: UsageContext | None = None,
                             use_memory_cache: bool = True) -> list[int]:
        vec = (await embed_metered(query, usage_context, "embedding_search",
                                   use_memory_cache=use_memory_cache)
               if usage_context is not None else await embed(query))
        # pgvector 的 <=> 是 cosine distance，越小越相關。
        # tenant_id 直接寫在 kb_chunks 上就是為了讓這個過濾條件無法被漏寫。
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id FROM kb_chunks
                WHERE embedding IS NOT NULL AND tenant_id = $3
                ORDER BY embedding <=> $1::vector
                LIMIT $2
                """,
                _to_pgvector(vec),
                top_k,
                tenant_id,
            )
        return [r["id"] for r in rows]

    # ---------------- 融合 ----------------

    @staticmethod
    def rrf_fuse(*rankings: Sequence[int], k: int = 60) -> list[int]:
        """Reciprocal Rank Fusion: score(d) = Σ 1/(k + rank)

        k=60 是文獻上的通用預設值，實務上不需要調參。
        比起加權合併分數，RRF 的好處是不用煩惱 BM25 分數與 cosine 相似度
        量綱不同的正規化問題——它只看名次。
        """
        scores: dict[int, float] = {}
        for ranking in rankings:
            for rank, doc_id in enumerate(ranking, start=1):
                scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + rank)
        return sorted(scores, key=lambda d: scores[d], reverse=True)

    # ---------------- 對外主流程 ----------------

    async def search(self, query: str, tenant_id: int, *,
                     usage_context: UsageContext | None = None,
                     use_memory_cache: bool = True) -> list[ScoredChunk]:
        """完整三階段檢索，回傳已重排序、附分數的段落（僅限指定品牌）。"""
        bm25_ids = self._bm25_recall(query, tenant_id, settings.recall_top_k)
        try:
            vector_ids = await self._vector_recall(
                query, tenant_id, settings.recall_top_k, usage_context, use_memory_cache)
        except (UsageLedgerUnavailable, UsageTransitionInvalid):
            raise
        except Exception:
            logger.exception("向量檢索失敗，退回只用 BM25")
            vector_ids = []

        if not bm25_ids and not vector_ids:
            candidate_pool = self._chunks.get(tenant_id, [])
        elif (self._onnx_engine is not None and getattr(self._onnx_engine, "enabled", False)
              and len(self._chunks.get(tenant_id, [])) <= settings.onnx_full_scan_limit):
            candidate_pool = self._chunks.get(tenant_id, [])
        else:
            ranked_seed = self.rrf_fuse(bm25_ids, vector_ids)[: settings.recall_top_k]
            by_id_for_seed = {c.id: c for c in self._chunks.get(tenant_id, [])}
            candidate_pool = [by_id_for_seed[i] for i in ranked_seed if i in by_id_for_seed]

        onnx_ids: list[int] = []
        if self._onnx_engine is not None and getattr(self._onnx_engine, "enabled", False):
            try:
                onnx_ids = [
                    item.chunk_id for item in self._onnx_engine.recall_indexed(
                        tenant_id, query, candidate_pool, top_k=settings.recall_top_k)
                ]
            except Exception:
                logger.exception("ONNX 語意召回例外，退回既有檢索融合")
                onnx_ids = []

        if not bm25_ids and not vector_ids and not onnx_ids:
            return []

        fused_ids = self.rrf_fuse(bm25_ids, vector_ids, onnx_ids)[: settings.rerank_top_k]
        # by_id 只取該品牌的段落——即使前面某一路意外回傳了別的品牌的 id，
        # 這裡也會被濾掉。兩道防線，因為這條路徑漏了就是資料外洩。
        by_id = {c.id: c for c in self._chunks.get(tenant_id, [])}
        candidates = [by_id[i] for i in fused_ids if i in by_id]
        if not candidates:
            return []

        # 記下每段在融合後的名次，讓上層能在重排序分數不可靠時有第二個依據
        rank_of = {cid: i + 1 for i, cid in enumerate(fused_ids)}

        scores = (await rerank_metered(query, [c.content for c in candidates], usage_context)
                  if usage_context is not None else await rerank(query, [c.content for c in candidates]))
        scored = [
            ScoredChunk(chunk=c, score=s, fused_rank=rank_of.get(c.id, 99))
            for c, s in zip(candidates, scores)
        ]
        scored.sort(key=lambda x: x.score, reverse=True)
        return scored[: settings.context_top_k]


# ---------------- 外部模型服務 ----------------


def _to_pgvector(vec: list[float]) -> str:
    return "[" + ",".join(f"{v:.6f}" for v in vec) + "]"


# 同一句話在一輪對話裡會被向量化三次——查快取、檢索、寫回快取。
# 【實測 2026-08-14】每次 0.4–0.6 秒，三次就是 1.5 秒的純浪費。
# 用一個小的 LRU 記住最近算過的向量，就能把後兩次變成 0 秒。
#
# 為什麼可以安全地快取：同樣的字串一定得到同樣的向量（模型是確定性的），
# 而且只存在單一行程的記憶體裡，不跨請求污染、重啟即清空。
# 上限 256 筆：足以覆蓋一輪對話的重複，又不會讓記憶體無限成長。
_EMBED_MEMO: OrderedDict[str, list[float]] = OrderedDict()
_EMBED_MEMO_MAX = 256


async def embed(text: str) -> list[float]:
    """呼叫自架的 embedding 服務（BGE-M3 / text-embeddings-inference）。

    同一段文字在短時間內重複呼叫時走記憶體快取，不重打服務。
    """
    key = text.strip()
    cached = _EMBED_MEMO.get(key)
    if cached is not None:
        _EMBED_MEMO.move_to_end(key)      # LRU：用過的往後排，最舊的先被擠掉
        return cached

    # 共用連線池，不要每次重建——實測差 277ms，見 app/http_client.py。
    resp = await http_client.get_client().post(
        settings.embedding_url, json={"inputs": text}, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    # text-embeddings-inference 回傳 [[...]]，其他服務可能直接回 [...]
    if isinstance(data, list) and data and isinstance(data[0], list):
        vec = data[0]
    elif isinstance(data, dict) and "embedding" in data:
        vec = data["embedding"]
    else:
        vec = data

    if key:
        _EMBED_MEMO[key] = vec
        while len(_EMBED_MEMO) > _EMBED_MEMO_MAX:
            _EMBED_MEMO.popitem(last=False)
    return vec


async def embed_metered(text: str, usage_context: UsageContext, operation: str,
                        *, use_memory_cache: bool = True) -> list[float]:
    """線上 embedding；記憶體命中與網路呼叫使用不同、不可混淆的事件語意。"""
    key = text.strip()
    cached = _EMBED_MEMO.get(key) if use_memory_cache else None
    if cached is not None:
        event_id = await begin(usage_context, operation, "internal-cache", cache_hit=True)
        await succeed(usage_context, event_id, usage_state="not_applicable", latency_ms=0)
        _EMBED_MEMO.move_to_end(key)
        return cached

    event_id = await begin(usage_context, operation, "self-hosted-bge")
    if not await mark_dispatched(usage_context, event_id):
        raise UsageTransitionInvalid("USAGE_DISPATCH_TRANSITION_INVALID")
    started = time.monotonic()
    try:
        resp = await http_client.get_client().post(
            settings.embedding_url, json={"inputs": text}, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list) and data and isinstance(data[0], list):
            vec = data[0]
        elif isinstance(data, dict) and "embedding" in data:
            vec = data["embedding"]
        else:
            vec = data
    except asyncio.CancelledError:
        await fail(usage_context, event_id, "cancelled",
                   latency_ms=int((time.monotonic() - started) * 1000))
        raise
    except Exception as exc:
        code = normalize_provider_error(exc)
        await fail(usage_context, event_id, code,
                   latency_ms=int((time.monotonic() - started) * 1000))
        raise ProviderCallFailed(code) from None
    await succeed(usage_context, event_id, usage_state="not_reported",
                  latency_ms=int((time.monotonic() - started) * 1000))
    if key and use_memory_cache:
        _EMBED_MEMO[key] = vec
        while len(_EMBED_MEMO) > _EMBED_MEMO_MAX:
            _EMBED_MEMO.popitem(last=False)
    return vec


def _degraded_score_ceiling() -> float:
    """重排序服務掛掉時，替代分數的上限。

    必須同時滿足兩件事：
      * 高於 min_relevance_score —— 否則客服會因為「相關度太低」而全部轉真人，
        等於重排序一掛掉整套機器人就停擺。RRF 名次是獨立的訊號，沒必要全盤否定。
      * 低於 high_confidence_score —— 否則會被判定為高信心而改用便宜模型，
        而這正是最不該省的時候。

    取兩者中間。門檻是可設定的，所以這裡跟著算而不是寫死數字；
    萬一有人把兩個門檻設反了，退回一個明確保守的值。
    """
    low = settings.min_relevance_score
    high = settings.high_confidence_score
    if not (0.0 <= low < high <= 1.0):
        return max(0.0, min(low, high))
    return (low + high) / 2.0


async def rerank(query: str, documents: list[str]) -> list[float]:
    """Cross-Encoder 重排序。回傳與 documents 等長、順序一致的分數陣列。

    分數需落在 0–1（BGE-reranker 搭配 sigmoid 即是），
    因為 min_relevance_score 門檻是以此為基準設定的。
    """
    if not documents:
        return []
    try:
        resp = await http_client.get_client().post(
            settings.reranker_url,
            json={"query": query, "texts": documents, "raw_scores": False},
            timeout=20)
        resp.raise_for_status()
        data = resp.json()
        # TEI reranker 回傳 [{"index": i, "score": s}, ...]，順序不保證
        scores = [0.0] * len(documents)
        for item in data:
            scores[item["index"]] = float(item["score"])
        return scores
    except Exception:
        # 重排序掛掉時不能讓整個客服停擺：退回 RRF 名次的遞減分數。
        #
        # 但分數的上限刻意壓在 high_confidence_score 以下。
        # 2026-09-02 Codex 分析指出、我重現確認：原本第一名給滿分 1.0，
        # 而 min_relevance_score 是 0.5、high_confidence_score 是 0.75，
        # 於是重排序一掛掉：
        #     1.0 > 0.5  → 永遠不會因為「相關度太低」轉真人
        #     1.0 > 0.75 → 反而改用比較便宜的模型
        # 也就是**我們最沒把握的時候，系統表現得最有把握**——
        # 跟這段註解原本寫的「寧可偏保守」正好相反。
        #
        # RRF 名次本身是有意義的訊號（BM25 與向量兩路都認同），
        # 所以不是把分數全部歸零讓客服停擺，而是壓進
        # 「高於轉真人門檻、低於高信心門檻」這個區間：
        # 還是會回答，但會走比較好的模型，也仍受引用驗證約束。
        logger.exception("重排序服務失敗，改用 RRF 名次遞減分數（分數上限已壓低）")
        n = len(documents)
        ceiling = _degraded_score_ceiling()
        return [max(0.0, ceiling * (1.0 - i / max(n, 1))) for i in range(n)]


async def rerank_metered(query: str, documents: list[str], usage_context: UsageContext) -> list[float]:
    if not documents:
        return []
    event_id = await begin(usage_context, "rerank_search", "self-hosted-bge")
    if not await mark_dispatched(usage_context, event_id):
        raise UsageTransitionInvalid("USAGE_DISPATCH_TRANSITION_INVALID")
    started = time.monotonic()
    try:
        resp = await http_client.get_client().post(
            settings.reranker_url,
            json={"query": query, "texts": documents, "raw_scores": False},
            timeout=20)
        resp.raise_for_status()
        data = resp.json()
        scores = [0.0] * len(documents)
        for item in data:
            scores[item["index"]] = float(item["score"])
    except (UsageLedgerUnavailable, UsageTransitionInvalid):
        raise
    except asyncio.CancelledError:
        await fail(usage_context, event_id, "cancelled",
                   latency_ms=int((time.monotonic() - started) * 1000))
        raise
    except Exception as exc:
        code = normalize_provider_error(exc)
        try:
            await fail(usage_context, event_id, code,
                       latency_ms=int((time.monotonic() - started) * 1000))
        except (UsageLedgerUnavailable, UsageTransitionInvalid):
            raise
        # 分數上限壓在 high_confidence_score 以下，理由見 rerank() 裡的長註解。
        # 這一支才是正式路徑會走的（帶用量台帳的那個），所以更不能漏。
        logger.warning("重排序服務失敗，改用 RRF 名次遞減分數（分數上限已壓低）code=%s", code)
        n = len(documents)
        ceiling = _degraded_score_ceiling()
        return [max(0.0, ceiling * (1.0 - i / max(n, 1))) for i in range(n)]
    await succeed(usage_context, event_id, usage_state="not_reported",
                  latency_ms=int((time.monotonic() - started) * 1000))
    return scores
