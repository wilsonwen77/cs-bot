"""Wave 8 canned_suggester：miss log 分群 + AI 建議新罐頭。

Wilson 2026-11-11 全計畫 P2 骨架：
- cluster_misses：用 embedding + greedy threshold clustering（不依賴 sklearn）
- ai_suggest_intent：把一群 miss 問題送 LLM、拿回「候選 intent + 罐頭文字 + keywords」
- batch_suggest：週批次、把 unreviewed 全跑一遍

純函式（_greedy_cluster / _parse_suggestion / _format_prompt）可獨立測試。
embedding 與 LLM 透過 injectable fn、測試時 mock。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable, Sequence

from . import miss_log

logger = logging.getLogger(__name__)

MIN_CLUSTER_SIZE = 5
SIMILARITY_THRESHOLD = 0.75

_SYSTEM_PROMPT = """你是客服主管的分析師。我會給你一群「bot 答不出來」的顧客問句。
你要判斷這群問題是不是同一個意圖、並建議一條新的 FAQ 罐頭。

輸出純 JSON（不要 markdown、不要說明）：
{
  "intent_code": "snake_case 英文、2-4 字",
  "canned_text": "客服風的中文回答、30-120 字、不要編造具體數字",
  "keywords": ["3-8 個中文關鍵字、能命中這群問句"],
  "reason": "一句話說明你為什麼認為這群是同意圖"
}

如果這群問句太發散、沒有共同意圖，請回：
{"intent_code": null, "reason": "問句太發散"}
"""


# ============ 純函式（好測） ============

def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """純 Python cosine similarity、不依賴 numpy。"""
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def _greedy_cluster(
    vectors: Sequence[Sequence[float]],
    threshold: float = SIMILARITY_THRESHOLD,
) -> list[int]:
    """貪婪分群：對每個向量、跟已有 cluster 的第一個 member 比、超過 threshold 就加入。
    回傳 cluster_id 列表（跟 vectors 同長度、從 0 開始編號）。
    """
    n = len(vectors)
    labels: list[int] = [-1] * n
    cluster_reps: list[int] = []  # 每個 cluster 的代表 index
    for i, v in enumerate(vectors):
        assigned = False
        for cid, rep_idx in enumerate(cluster_reps):
            if _cosine(v, vectors[rep_idx]) >= threshold:
                labels[i] = cid
                assigned = True
                break
        if not assigned:
            labels[i] = len(cluster_reps)
            cluster_reps.append(i)
    return labels


def _parse_suggestion(raw: dict | str | None) -> dict | None:
    """把 LLM 的 JSON 轉成乾淨的 suggestion dict。無效回 None。"""
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return None
    if not isinstance(raw, dict):
        return None
    intent_code = raw.get("intent_code")
    if not intent_code or not isinstance(intent_code, str):
        return None
    # 格式驗證：snake_case 英文、2-30 字
    import re
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,30}", intent_code):
        return None
    canned_text = raw.get("canned_text")
    keywords = raw.get("keywords")
    if not isinstance(canned_text, str) or not (20 <= len(canned_text) <= 200):
        return None
    if not isinstance(keywords, list) or not (2 <= len(keywords) <= 10):
        return None
    if not all(isinstance(k, str) and k.strip() for k in keywords):
        return None
    return {
        "intent_code": intent_code.strip(),
        "canned_text": canned_text.strip(),
        "keywords": [k.strip() for k in keywords],
        "reason": str(raw.get("reason", ""))[:200],
    }


def _format_prompt(questions: Sequence[str]) -> str:
    """把一群問句組成給 LLM 看的 user message。"""
    numbered = [f"{i+1}. {q[:200]}" for i, q in enumerate(questions[:30])]
    return "以下是本週 bot 答不出來的顧客問句：\n\n" + "\n".join(numbered)


# ============ 跟 DB / 外部服務整合的函式 ============


async def _fetch_unclustered(pool, tenant_id: int, days: int) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT id, question FROM chatbot_miss_log
               WHERE tenant_id = $1 AND reviewed = FALSE AND cluster_id IS NULL
                 AND created_at >= now() - ($2 || ' days')::interval
               ORDER BY created_at ASC""",
            tenant_id, str(days),
        )
        return [dict(r) for r in rows]


async def _fetch_cluster(pool, cluster_id: int) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT id, question FROM chatbot_miss_log
               WHERE cluster_id = $1 AND reviewed = FALSE
               ORDER BY created_at ASC""",
            cluster_id,
        )
        return [dict(r) for r in rows]


async def cluster_misses(
    pool, *, tenant_id: int, days: int = 7,
    embed_fn: Callable[[str], Awaitable[Sequence[float]]] | None = None,
    min_size: int = MIN_CLUSTER_SIZE,
    threshold: float = SIMILARITY_THRESHOLD,
    cluster_id_base: int = 1,
) -> list[int]:
    """把 unclustered miss 分群、把達 min_size 的群標上 cluster_id。回傳實際分配的 cluster_ids。"""
    if embed_fn is None:
        from .retrieval import embed
        embed_fn = embed
    misses = await _fetch_unclustered(pool, tenant_id, days)
    if len(misses) < min_size:
        return []
    vectors: list[Sequence[float]] = []
    for m in misses:
        try:
            vectors.append(await embed_fn(m["question"]))
        except Exception:
            logger.exception("embed_fn failed for miss %s", m["id"])
            vectors.append([])  # 空向量、跟誰都不相似、自己一群
    labels = _greedy_cluster(vectors, threshold=threshold)

    # 按 label 分組、只保留 >= min_size 的
    from collections import defaultdict
    groups: dict[int, list[int]] = defaultdict(list)
    for idx, lab in enumerate(labels):
        groups[lab].append(misses[idx]["id"])
    kept: list[int] = []
    next_cluster_id = cluster_id_base
    for _lab, ids in groups.items():
        if len(ids) >= min_size:
            await miss_log.mark_cluster(pool, miss_ids=ids, cluster_id=next_cluster_id)
            kept.append(next_cluster_id)
            next_cluster_id += 1
    return kept


async def ai_suggest_intent(
    pool, *, cluster_id: int, usage_context,
    llm_fn: Callable[..., Awaitable[Any]] | None = None,
) -> dict | None:
    """把一群 miss 送 LLM、拿回建議、寫回 DB。失敗回 None。"""
    rows = await _fetch_cluster(pool, cluster_id)
    if not rows:
        return None
    if llm_fn is None:
        from . import llm as _llm
        llm_fn = _llm.complete_json
    prompt = _format_prompt([r["question"] for r in rows])
    try:
        raw = await llm_fn(
            _SYSTEM_PROMPT, [{"role": "user", "content": prompt}],
            usage_context=usage_context, max_tokens=400,
        )
    except Exception:
        logger.exception("ai_suggest_intent LLM call failed cluster=%s", cluster_id)
        return None
    suggestion = _parse_suggestion(raw)
    if suggestion is None:
        logger.info("ai_suggest_intent cluster=%s rejected: invalid suggestion", cluster_id)
        return None
    await miss_log.attach_suggestion(
        pool, cluster_id=cluster_id,
        intent_code=suggestion["intent_code"],
        canned_text=suggestion["canned_text"],
        keywords=suggestion["keywords"],
    )
    return suggestion


async def batch_suggest(pool, *, tenant_id: int, usage_context) -> int:
    """週批次：對該品牌所有 cluster_id IS NOT NULL 且 suggested_intent_code IS NULL 的群跑一遍。
    回傳成功建議數。
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT DISTINCT cluster_id FROM chatbot_miss_log
               WHERE tenant_id = $1 AND cluster_id IS NOT NULL
                 AND suggested_intent_code IS NULL AND reviewed = FALSE
               ORDER BY cluster_id ASC""",
            tenant_id,
        )
    count = 0
    for r in rows:
        if await ai_suggest_intent(
            pool, cluster_id=r["cluster_id"], usage_context=usage_context,
        ):
            count += 1
    return count
