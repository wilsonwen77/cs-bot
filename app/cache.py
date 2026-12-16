"""語意快取：把「已經通過六道閘門的成功回答」存起來，用問題向量比對命中。

為什麼值得做
    常見問題（運費、退貨、付款、隱私權）佔客服流量的大宗，答案長期不變。
    每次都跑「檢索 → 重排序 → LLM 生成 → 引用驗證」既慢（數秒）又要付 API 費用。
    快取命中時是一次向量查詢，數十毫秒，零 LLM 成本。

為什麼是「語意」快取而不是字串比對
    客戶不會用同一種問法。「運費多少」「寄送要錢嗎」「多少錢免運」是同一個意圖，
    字串比對只會命中第一種。用問題的 embedding 算相似度才能讓三種問法共用一份答案，
    這正是快取價值的來源。

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
安全紀律（兩條紅線，違反任何一條都比「沒有快取」更糟）
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

紅線一：只有「通過驗證的成功回答」可以進快取。

    任何轉真人（`Reply.handoff` 為真）、任何 `answerable=false` 的結果，
    **絕對不可以**寫入。理由不只是「品質不好」：

      1. 轉人工的回覆內容是流程提示，不是答案。
         把它快取起來，下一位客戶問同一題會拿到這句話卻沒有真的建立工單——
         機器人承諾了轉接卻沒轉接，客戶空等。
      2. `handoff_reason` 為 fabricated_citation / ungrounded 的回覆，
         代表那次生成是**幻覺**。把幻覺寫進快取等於把六道閘門好不容易攔下來的
         錯誤答案永久保存，而且之後每次命中都繞過閘門直接送給客戶——
         閘門只在生成路徑上，快取路徑不會再驗一次。
      3. 高風險攔截（退款、法律類）也走 handoff。那類問題被架構排除在 AI 之外，
         快取如果收了，等於偷偷把它放回 AI 路徑。

    所以判斷寫不寫快取，一律用 `is_cacheable()`，不要在呼叫端自己寫條件——
    條件散落各處就一定有一處會漏。

紅線二：查詢必須帶 tenant 過濾。

    跨品牌命中就是資料外洩，而且比檢索層外洩更嚴重：快取存的是**成品答案**，
    命中後會原封不動送給客戶，中間沒有任何一道閘門會再看一次。
    本模組所有 SQL 都寫死 `WHERE tenant_id = $n`，且回傳前再核對一次 row 的
    tenant_id——兩道防線，因為這條路徑漏了就是事故。

失效機制
    知識庫更新後呼叫 `bump_version()`，版本號 +1，所有舊快取因為 `kb_version`
    不符而自動失效。不刪除舊列：更新知識庫不需要掃全表，也留下「誰在哪個版本
    答了什麼」的紀錄。真的要回收空間再跑 sql/004 檔尾的 DELETE。

    失效是「整個品牌一起」而不是「只失效受影響的段落」，這是刻意的。
    2026-09-02 查過真實資料：品牌 21 的 kb_chunks 現在的 id 落在 2883～3337，
    但 113 筆快取引用的 chunk id 從 260 到 3284，只有 2 筆的引用段落還全部存在——
    也就是說 08-29 那次重建是把段落刪掉重寫、id 整批換新。
    在 id 會整批換新的前提下，做「只失效受影響段落」的相依追蹤，
    省下的是 113 筆裡的 2 筆，卻要換來一套要維護的相依表。不划算，所以不做。

暖機（為什麼失效之後要自動補）
    只有失效沒有補回，快取就永遠是空的——這正是 2026-08-29 之後發生的事：
    205 筆裡只剩 2 筆有效，`answer_cache.last_used_at` 最新停在 08-25，
    等於快取整整一週沒有命中過任何一次，每一輪都走完整生成。
    更糟的是空快取不是零成本：每輪仍會為了查快取算一次問題向量
    （台帳 `embedding_cache_lookup` 未命中時平均 410ms），付了錢卻換不到東西。

    所以 `bump_version()` 之後會排一個背景暖機工作，把該品牌「今天還會走完整
    LLM 生成」的高頻問題重新跑一次真實流程再寫回快取（怎麼挑見 `top_questions`）。
    三個限制寫死在這裡：
      1. 不擋 reindex：暖機是 `asyncio.create_task`，而且先睡一段延遲才開始。
      2. 不無限燒錢：每次最多 `CACHE_WARM_MAX_QUESTIONS` 題（預設 20），
         連續失敗達上限就中止。
      3. 不寫進過期答案：暖機期間如果版本又被 bump，立刻中止並讓新的 bump
         重新排一次——寧可少暖一輪，也不可以把「用舊知識產生的答案」
         蓋上新版本號送給顧客。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from uuid import uuid4

from .retrieval import _to_pgvector, embed, embed_metered
from .usage_ledger import UsageContext, UsageLedgerUnavailable, UsageTransitionInvalid

logger = logging.getLogger(__name__)

# 預設門檻。0.95 很嚴——只讓「幾乎同一句話」命中。
# 校準原則與 MIN_RELEVANCE_SCORE 相同：寧可少命中（多花一次生成），
# 不可誤命中（把 A 問題的答案回給 B 問題）。放寬前必須用真實問句量過。
DEFAULT_THRESHOLD = 0.95


# ---------------------------------------------------------------
# 暖機預算
# ---------------------------------------------------------------
# 這幾個旋鈕控制的是「一次 bump 之後最多花多少錢」，不是效能微調——
# 暖機每一題都會真的呼叫一次付費 LLM，所以預設值取保守值。
#
# 直接讀 os.environ 而不是進 config.Settings：只有本模組用得到，
# 而且每次呼叫現讀，維運改完環境變數不必重啟也能生效、測試也好蓋掉。
WARM_ENABLED_ENV = "CACHE_WARM_AFTER_BUMP"        # 0 可整個關掉自動暖機
WARM_LIMIT_ENV = "CACHE_WARM_MAX_QUESTIONS"       # 每次 bump 最多暖幾題
WARM_DELAY_ENV = "CACHE_WARM_DELAY_SEC"           # 開始暖機前先等多久
WARM_MAX_FAILURES_ENV = "CACHE_WARM_MAX_FAILURES"  # 連續失敗幾次就放棄


def _env_int(key: str, default: int) -> int:
    try:
        return int(os.environ.get(key, default))
    except (TypeError, ValueError):
        return default


def _warm_enabled() -> bool:
    raw = os.environ.get(WARM_ENABLED_ENV)
    if raw is None:
        return True
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def warm_limit() -> int:
    # 上限本身也設上限：有人把它設成 9999 時，該擋的是程式不是荷包。
    return max(0, min(_env_int(WARM_LIMIT_ENV, 20), 200))


def _warm_delay() -> float:
    """暖機前的等待秒數。

    兩個作用：一是徹底離開 reindex 的關鍵路徑（管理員在畫面前等的是 reindex，
    不是暖機）；二是把「連續好幾次 bump」收斂成一次暖機——後台重建索引會對
    每個品牌各 bump 一次，匯入流程也可能連續 bump，延遲期間來的新 bump 會
    取消前一個工作，只有最後一次真的跑。
    """
    try:
        return max(0.0, float(os.environ.get(WARM_DELAY_ENV, 20.0)))
    except (TypeError, ValueError):
        return 20.0


def _warm_max_failures() -> int:
    return max(1, _env_int(WARM_MAX_FAILURES_ENV, 3))


# tenant_id -> 正在跑的暖機工作。留強參考，否則 asyncio 可能把工作回收掉。
_warm_tasks: dict[int, asyncio.Task] = {}


# ---------------------------------------------------------------
# 版本號
# ---------------------------------------------------------------


async def current_version(pool, tenant_id: int) -> int:
    """取得該品牌目前的知識庫版本。沒有列就建一列（版本 0）。

    自動補列是刻意的：新品牌不該因為少了一列設定資料就讓快取整組壞掉。
    """
    async with pool.acquire() as conn:
        version = await conn.fetchval(
            "SELECT version FROM kb_versions WHERE tenant_id = $1", tenant_id
        )
        if version is None:
            version = await conn.fetchval(
                """
                INSERT INTO kb_versions (tenant_id) VALUES ($1)
                ON CONFLICT (tenant_id) DO UPDATE SET tenant_id = EXCLUDED.tenant_id
                RETURNING version
                """,
                tenant_id,
            )
    return int(version or 0)


async def bump_version(pool, tenant_id: int) -> int:
    """知識庫更新後呼叫，讓該品牌所有舊快取失效。回傳新版本號。

    應該接在「任何會改動 kb_documents / kb_chunks 的動作」之後：
    匯入、刪除文件、重新切塊。漏了就是客戶拿到過期答案，
    而且因為答案有出處，聽起來反而更可信。

    升版之後會**排一個背景暖機工作**（不等它，也不讓它的失敗影響本函式），
    把該品牌最常命中的問題重新生成寫回快取。理由見模組開頭「暖機」段：
    只失效不補回，等於整個快取自那一刻起就是死的。
    """
    async with pool.acquire() as conn:
        version = await conn.fetchval(
            """
            INSERT INTO kb_versions (tenant_id, version, updated_at)
            VALUES ($1, 1, NOW())
            ON CONFLICT (tenant_id) DO UPDATE
                SET version = kb_versions.version + 1, updated_at = NOW()
            RETURNING version
            """,
            tenant_id,
        )
    version = int(version)
    logger.info("品牌 %s 知識庫版本升至 %s，舊快取已失效", tenant_id, version)
    schedule_warm(pool, tenant_id, version)
    return version


# ---------------------------------------------------------------
# 查詢
# ---------------------------------------------------------------


async def _has_valid_rows(pool, tenant_id: int, version: int) -> bool:
    """這個品牌在目前版本下還有沒有任何一筆有效快取。

    只回答「有沒有」，不回答「是哪一筆」——所以可以用 LIMIT 1 走索引，
    不必碰向量。tenant_id 條件照樣寫死，理由同本模組其他查詢。
    """
    async with pool.acquire() as conn:
        found = await conn.fetchval(
            """
            SELECT 1 FROM answer_cache
            WHERE tenant_id = $1 AND kb_version = $2 AND question_embedding IS NOT NULL
            LIMIT 1
            """,
            tenant_id, version,
        )
    return found is not None


async def lookup_with_version(
    pool, tenant_id: int, question: str, threshold: float = DEFAULT_THRESHOLD,
    *, usage_context: UsageContext | None = None
) -> tuple[dict | None, int | None]:
    """在該品牌的快取裡找語意相近且未過期的答案，並回傳查詢時看到的版本。

    回傳 `(hit, version)`。hit 是原本 lookup() 的 dict 或 None；version 是
    開始查詢快取時讀到的知識庫版本。呼叫端把它當後續寫入的 expect_version，
    就能避免「用舊檢索結果寫進新版本快取」（2026-09-02 Codex 審查第二案）。
    hit dict：{answer, sources, cited_chunk_ids, similarity, question, cache_id}

    任何一步出錯都回 None（視同沒有快取），絕不讓快取故障變成客服故障——
    最壞情況只是這一題走正常生成路徑，多花幾秒與一次 API 費用。
    """
    question = (question or "").strip()
    if not question:
        return None, None

    version: int | None = None
    try:
        version = await current_version(pool, tenant_id)
        # 先確認這個品牌在目前版本下「至少有一筆快取」再去算向量。
        # 為什麼多這一次查詢：算向量要打 embedding 服務，台帳實測未命中時
        # 平均 410ms 而且要付費；知識庫剛更新完的那段時間快取是空的，
        # 每一輪都會為了一定落空的查詢付這筆錢。這個探測走
        # idx_answer_cache_tenant_version 索引，只是一次索引查找。
        if not await _has_valid_rows(pool, tenant_id, version):
            return None, version
        vec = (await embed_metered(question, usage_context, "embedding_cache_lookup")
               if usage_context is not None else await embed(question))
    except (UsageLedgerUnavailable, UsageTransitionInvalid):
        raise
    except Exception:
        logger.exception("快取查詢的前置作業失敗（版本或向量化），跳過快取")
        return None, version

    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT id, tenant_id, question, answer, sources, cited_chunk_ids,
                       1 - (question_embedding <=> $1::vector) AS similarity
                FROM answer_cache
                WHERE tenant_id = $2                    -- 安全邊界，不可省略
                  AND kb_version = $3                   -- 過期的不算命中
                  AND question_embedding IS NOT NULL
                ORDER BY question_embedding <=> $1::vector
                LIMIT 1
                """,
                _to_pgvector(vec), tenant_id, version,
            )
    except Exception:
        logger.exception("快取查詢失敗，改走正常生成路徑")
        return None, version

    if row is None:
        return None, version

    # 第二道防線：即使 SQL 被改壞，回傳前再核對一次品牌。
    # 這種「不可能發生」的檢查值得留著——它防的是未來某次改動，不是現在的程式。
    if row["tenant_id"] != tenant_id:
        logger.error(
            "快取回傳了別的品牌的資料（要 %s 拿到 %s），已丟棄。這是嚴重缺陷，請立即檢查 SQL。",
            tenant_id, row["tenant_id"],
        )
        return None, version

    similarity = float(row["similarity"] or 0.0)
    if similarity < threshold:
        return None, version

    # 命中才更新統計。更新失敗不影響回覆——統計是我們的事，不是客戶的事。
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE answer_cache
                SET hit_count = hit_count + 1, last_used_at = NOW()
                WHERE id = $1 AND tenant_id = $2
                """,
                row["id"], tenant_id,
            )
    except Exception:
        logger.exception("快取命中統計更新失敗（不影響回覆）")

    logger.info(
        "快取命中 品牌=%s 相似度=%.4f 原問句=%r", tenant_id, similarity, row["question"][:40]
    )
    return {
        "cache_id": row["id"],
        "question": row["question"],
        "answer": row["answer"],
        "sources": _as_list(row["sources"]),
        "cited_chunk_ids": list(row["cited_chunk_ids"] or []),
        "similarity": similarity,
    }, version


async def lookup(
    pool, tenant_id: int, question: str, threshold: float = DEFAULT_THRESHOLD,
    *, usage_context: UsageContext | None = None
) -> dict | None:
    """在該品牌的快取裡找語意相近且未過期的答案。沒有就回 None。

    既有呼叫端的相容包裝；要拿版本號給 expect_version 用的，
    請改呼叫 lookup_with_version()。
    """
    hit, _version = await lookup_with_version(
        pool, tenant_id, question, threshold, usage_context=usage_context)
    return hit


# ---------------------------------------------------------------
# 寫入
# ---------------------------------------------------------------


def is_cacheable(reply) -> bool:
    """這個回覆可不可以進快取？唯一的判準來源（紅線一的機械化版本）。

    收 `chat_core.Reply`。把條件集中在這裡，是因為條件散落在各個呼叫端時，
    一定有一處會漏掉——而漏掉的後果是把幻覺或轉真人話術永久保存下來。

    四個條件全過才收：
      - 沒有轉真人（handoff 為真的內容是話術或被閘門攔下的幻覺）
      - 沒有 handoff_reason（防禦性：有原因就代表流程不正常）
      - 有實質答案內容
      - 有引用來源（cited_chunk_ids 非空）——沒引用的答案沒有接地，
        閘門⑥本來就會攔，這裡再確認一次
    """
    if reply is None:
        return False
    if getattr(reply, "handoff", False):
        return False
    if getattr(reply, "handoff_reason", None):
        return False
    if not (getattr(reply, "text", "") or "").strip():
        return False
    if not getattr(reply, "cited_chunk_ids", None):
        return False
    return True


async def store(
    pool,
    tenant_id: int,
    question: str,
    answer: str,
    sources: list[str] | None = None,
    cited_chunk_ids: list[int] | None = None,
    *,
    usage_context: UsageContext | None = None,
    expect_version: int | None = None,
) -> int | None:
    """寫入快取。回傳 answer_cache.id，失敗回 None。

    呼叫端有義務先用 `is_cacheable()` 過濾——本函式不認識 Reply 物件，
    無法自己判斷這是不是轉真人的話術。

    同一品牌的同一句問法會覆寫（ON CONFLICT），不累積重複列。

    `expect_version`：呼叫端在「開始產生這個答案時」看到的版本號。
    傳了就會在寫入前核對，版本已經又被 bump 過就整筆放棄。
    這是給暖機用的：暖機一題要跑好幾秒，期間管理員可能又改了知識庫，
    沒有這道核對就會把「用舊知識產生的答案」蓋上新版本號變成有效快取——
    那是這個模組最不能出的錯（顧客拿到過期答案，而且附了出處）。
    """
    question = (question or "").strip()
    answer = (answer or "").strip()
    if not question or not answer:
        logger.warning("問題或答案是空的，不寫入快取")
        return None

    try:
        version = await current_version(pool, tenant_id)
        if expect_version is not None and version != expect_version:
            logger.info(
                "寫入快取前發現版本已從 %s 變成 %s，放棄這筆（答案是用舊知識產生的）",
                expect_version, version,
            )
            return None
        vec = (await embed_metered(question, usage_context, "embedding_cache_store")
               if usage_context is not None else await embed(question))
    except (UsageLedgerUnavailable, UsageTransitionInvalid):
        raise
    except Exception:
        logger.exception("快取寫入的前置作業失敗（版本或向量化），略過")
        return None

    try:
        async with pool.acquire() as conn:
            cache_id = await conn.fetchval(
                """
                INSERT INTO answer_cache
                    (tenant_id, question, question_embedding, answer,
                     sources, cited_chunk_ids, kb_version)
                VALUES ($1, $2, $3::vector, $4, $5::jsonb, $6, $7)
                ON CONFLICT (tenant_id, md5(question)) DO UPDATE
                    SET answer             = EXCLUDED.answer,
                        question_embedding = EXCLUDED.question_embedding,
                        sources            = EXCLUDED.sources,
                        cited_chunk_ids    = EXCLUDED.cited_chunk_ids,
                        kb_version         = EXCLUDED.kb_version,
                        created_at         = NOW()
                RETURNING id
                """,
                tenant_id,
                question,
                _to_pgvector(vec),
                answer,
                json.dumps(list(sources or []), ensure_ascii=False),
                [int(c) for c in (cited_chunk_ids or [])],
                version,
            )
    except Exception:
        logger.exception("快取寫入失敗（不影響本次回覆）")
        return None

    return int(cache_id) if cache_id is not None else None


# ---------------------------------------------------------------
# 暖機：失效之後把常用問題補回來
# ---------------------------------------------------------------


# 「哪些問題值得花錢暖」的主要來源：對話紀錄裡真正走完 LLM 生成、
# 而且產出的答案當時是可收錄的那些回合。
#
# 為什麼不是照 answer_cache 的 hit_count 排（2026-09-02 實測後改的）：
# 品牌 21 的 hit_count 前 20 名拿去跑真實流程，20 題全部不可收錄——
# 因為那些題目現在都被 local-menu 之類的本地快路徑接走了，2～6ms 就回完，
# 比快取命中（359ms）還快。暖它們既補不進快取、也沒有任何價值。
# 真正值得暖的是「今天還會走完整生成」的題目，那才是 1 秒以上的成本所在。
_LLM_ANSWERED_QUESTIONS_SQL = """
SELECT q.content AS question, count(*) AS n, max(a.created_at) AS last_at
FROM messages a
JOIN conversations c ON c.id = a.conversation_id
JOIN LATERAL (
    SELECT content FROM messages q
    WHERE q.conversation_id = a.conversation_id AND q.role = 'user' AND q.id < a.id
    ORDER BY q.id DESC LIMIT 1
) q ON TRUE
WHERE c.tenant_id = $1
  AND a.role = 'assistant'
  AND a.model_used IN ('pro', 'flash')   -- 真的花了一次 LLM 的回合
  AND a.handoff_reason IS NULL           -- 轉真人與被閘門攔下的不算
  AND cardinality(a.cited_chunk_ids) > 0 -- 當時有引用，也就是收得進快取
  AND length(q.content) BETWEEN 2 AND 200
GROUP BY q.content
ORDER BY n DESC, last_at DESC
LIMIT $2
"""

# 備援來源：快取自己的歷史。對話紀錄被清過、或這個部署還沒累積對話時用。
_CACHED_QUESTIONS_SQL = """
SELECT question, max(hit_count) AS hits, max(last_used_at) AS used
FROM answer_cache
WHERE tenant_id = $1 AND question <> ''
GROUP BY question
ORDER BY hits DESC, used DESC NULLS LAST, question
LIMIT $2
"""


async def top_questions(pool, tenant_id: int, limit: int) -> list[str]:
    """挑出這個品牌最值得重新暖的問題，最多 limit 題。

    先取「真的花過一次 LLM 生成」的題目（見上面 SQL 的註解），不夠再用
    answer_cache 的歷史補齊。兩個來源都是真實流量的紀錄，不必有人維護清單檔。

    任何查詢失敗都只是少幾題可暖，不該讓 bump_version 或命令列工具整個爆掉，
    所以這裡把例外吞掉並記 log。
    """
    if limit <= 0:
        return []

    questions: list[str] = []
    seen: set[str] = set()

    for sql in (_LLM_ANSWERED_QUESTIONS_SQL, _CACHED_QUESTIONS_SQL):
        if len(questions) >= limit:
            break
        try:
            async with pool.acquire() as conn:
                rows = await conn.fetch(sql, tenant_id, limit)
        except Exception:
            logger.exception("挑暖機題目時有一個來源查不到，改用其他來源")
            continue
        for row in rows:
            question = (row["question"] or "").strip()
            if not question or question in seen:
                continue
            seen.add(question)
            questions.append(question)
            if len(questions) >= limit:
                break

    return questions


async def warm_questions(
    pool, core, tenant, questions: list[str], *,
    expect_version: int | None = None,
    report=None,
) -> dict:
    """把一串問題跑過真實生成流程，成功的寫回快取。回傳統計 dict。

    這裡是自動暖機與 `scripts/warm_cache.py` 共用的唯一一份實作。
    共用是刻意的：兩邊各寫一份的話，總有一邊會漏掉收錄判準或版本核對，
    而這兩件事漏掉的後果都是把不該給顧客的答案存進快取。

    為什麼跑真實的 `core.handle()` 而不是直接寫答案：
    直接寫等於繞過六道防幻覺閘門。走真實流程的意思是——
    **進得了快取的，都是已經通過全部閘門的答案**。

    `report(kind, question, detail)`：可選的逐題回報，給命令列版印進度用。
    kind 是 hit / created / skipped / failed / aborted。
    """
    from .chat_core import detect_lang   # 延遲載入：chat_core 會 import 本模組

    stats_out = {"hit": 0, "created": 0, "skipped": 0, "failed": 0, "aborted": None}
    max_failures = _warm_max_failures()
    consecutive_failures = 0

    def say(kind: str, question: str, detail: str = "") -> None:
        if report is not None:
            report(kind, question, detail)

    for question in questions:
        # 版本漂移檢查：暖到一半知識庫又變了，繼續暖下去產生的都是舊答案。
        # 中止就好——新的 bump 會自己排一輪新的暖機。
        if expect_version is not None:
            try:
                if await current_version(pool, tenant.id) != expect_version:
                    stats_out["aborted"] = "version_changed"
                    say("aborted", question, "知識庫版本又變了，中止本輪暖機")
                    break
            except Exception:
                logger.exception("暖機時讀不到版本號，保守中止")
                stats_out["aborted"] = "version_unreadable"
                break

        # 已經有語意相近的有效快取就不必再花一次 LLM 費用。
        # 這同時處理了「同一題的不同問法」——清單裡的第二種問法會命中第一種。
        try:
            existing = await lookup(pool, tenant.id, question)
        except Exception:
            logger.exception("暖機查快取失敗，當作沒有")
            existing = None
        if existing:
            stats_out["hit"] += 1
            consecutive_failures = 0
            say("hit", question, f"相似度 {existing['similarity']:.4f}")
            continue

        try:
            # subject_kind="cache" 不是裝飾，是必要的：ChatCore 的 LLM 路徑一定要有
            # 用量台帳的 UsageContext，沒有 conversation_id 就必須給 subject 這一對，
            # 否則整題會以 ONLINE_USAGE_CONTEXT_REQUIRED / USAGE_LEDGER_BEGIN_FAILED 失敗。
            # （2026-09-02 實測：舊版 warm_cache.py 沒帶，所以只要題目會走到 LLM 就必定
            #  失敗——這是「沒人暖機」的第二個原因，工具本身早就不能用了。）
            # 順帶的好處：暖機的花費在台帳裡是 subject_kind='cache'，
            # 跟顧客對話的花費分得開，要查「暖機花了多少」直接篩這個欄位。
            reply = await core.handle(
                question, tenant, lang=detect_lang(question),
                request_id=uuid4(), subject_kind="cache", subject_id=str(uuid4()),
            )
        except Exception as exc:
            stats_out["failed"] += 1
            consecutive_failures += 1
            say("failed", question, f"生成失敗：{exc}")
            if consecutive_failures >= max_failures:
                # 連續失敗通常代表供應商掛了或金鑰失效，不是這幾題的問題。
                # 繼續跑只會把預算燒在必定失敗的呼叫上。
                stats_out["aborted"] = "too_many_failures"
                logger.warning("暖機連續失敗 %s 次，中止本輪", consecutive_failures)
                break
            continue
        consecutive_failures = 0

        # 唯一的收錄判準。條件寫在 is_cacheable，不在這裡自己判。
        if not is_cacheable(reply):
            stats_out["skipped"] += 1
            reason = getattr(reply, "handoff_reason", None) or (
                "無引用" if not getattr(reply, "cited_chunk_ids", None) else "無內容")
            say("skipped", question, f"轉真人：{reason}")
            continue

        cache_id = await store(
            pool, tenant.id, question, reply.text,
            sources=reply.sources, cited_chunk_ids=reply.cited_chunk_ids,
            expect_version=expect_version,
        )
        if cache_id is None:
            stats_out["failed"] += 1
            say("failed", question, "寫入快取失敗（見 log）")
            continue

        stats_out["created"] += 1
        say("created", question, f"分數 {getattr(reply, 'top_score', 0.0):.3f}")

    return stats_out


def _default_warm_target(tenant_id: int):
    """從已經在跑的服務身上借 ChatCore 與品牌設定，借不到就回 None。

    用 `sys.modules.get` 而不是 `import`：這個函式也會在命令列腳本與測試裡
    被走到，真的去 import app.main 會把整個服務（後台、LINE、Web 通道）
    拉起來當副作用。查 sys.modules 的語意剛好是我們要的——
    「服務有在跑就借它的，沒在跑就不要暖機」。

    借的只有 retriever（建 BM25 索引很貴，而 reindex 當下服務剛剛才建過一次）；
    ChatCore 本身是重新包一個、**刻意不帶 pool**。

    原因是 2026-09-02 Codex 審查抓到的時序洞（已獨立重現路徑確認）：
    服務的 ChatCore 帶著 pool，`core.handle()` 生成成功後會自己走
    `_cache_store()` 寫一次快取，而那條路沒有 `expect_version`——它寫入時
    讀的是「當下」的版本號。於是「v10 的暖機題還在生成、版本已升到 v11」
    這個窗口裡，舊檢索結果會被蓋上 v11 的戳記寫進快取，外層 warm_questions
    帶 expect_version 的防線根本輪不到出手。knowledge_changes 把排程推遲到
    commit＋BM25 之後，這個窗口只會更寬。

    pool=None 時 `_cache_store` 直接 return（chat_core.py 的第一行檢查），
    快取寫入就只剩外層那條帶 expect_version 的路——版本移動時寫入被拒，
    這正是我們要的。usage_pool 照帶：暖機的花費仍要進台帳。
    手動的 scripts/warm_cache.py 從一開始就是這個形狀，這裡只是對齊它。
    """
    main = sys.modules.get("app.main")
    state = getattr(getattr(main, "app", None), "state", None)
    core = getattr(state, "core", None)
    registry = getattr(state, "tenants", None)
    pool = getattr(state, "pool", None)
    if core is None or registry is None or pool is None:
        return None
    tenant = registry.by_id(tenant_id)
    if tenant is None:
        return None
    from .chat_core import ChatCore
    warm_core = ChatCore(core.retriever, pool=None, usage_pool=pool)
    return warm_core, tenant


# 可替換的取得方式，讓測試不必把整個服務拉起來就能驗暖機流程。
_warm_target_resolver = _default_warm_target


def set_warm_target_resolver(resolver) -> None:
    """換掉「去哪裡拿 ChatCore 與品牌」的方式。傳 None 還原成預設。"""
    global _warm_target_resolver
    _warm_target_resolver = resolver or _default_warm_target


def schedule_warm(pool, tenant_id: int, version: int) -> asyncio.Task | None:
    """排一個背景暖機工作。回傳工作物件，沒有排就回 None。

    刻意做成「排完就回」：呼叫端是 reindex／匯入這種管理員盯著畫面等的操作，
    暖機要跑好幾十秒，絕對不可以擋在它前面。
    """
    if not _warm_enabled() or warm_limit() <= 0:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None      # 沒有事件迴圈（同步腳本），不排
    if _warm_target_resolver(tenant_id) is None:
        return None      # 服務沒在跑，借不到 ChatCore，排了也只是空轉

    # 同一品牌只留最新一個工作。前一個還在等或還在暖的話直接取消：
    # 版本已經又變了，它接下來要產生的答案都是舊的。
    previous = _warm_tasks.pop(tenant_id, None)
    if previous is not None and not previous.done():
        previous.cancel()

    task = loop.create_task(_warm_after_bump(pool, tenant_id, version))
    _warm_tasks[tenant_id] = task
    task.add_done_callback(lambda t: _warm_tasks.pop(tenant_id, None)
                           if _warm_tasks.get(tenant_id) is t else None)
    return task


async def _warm_after_bump(pool, tenant_id: int, version: int) -> None:
    """背景暖機本體。任何例外都吞掉——暖機失敗只是慢，不可以變成服務故障。"""
    try:
        await asyncio.sleep(_warm_delay())

        target = _warm_target_resolver(tenant_id)
        if target is None:
            return
        core, tenant = target

        # 睡醒後再確認一次：這段期間如果又 bump 過，那一次會排它自己的工作。
        current = await current_version(pool, tenant_id)
        if current != version:
            logger.info("品牌 %s 暖機取消：版本已從 %s 變成 %s", tenant_id, version, current)
            return

        questions = await top_questions(pool, tenant_id, warm_limit())
        if not questions:
            logger.info("品牌 %s 沒有歷史問題可暖（快取表是空的），略過", tenant_id)
            return

        logger.info("品牌 %s 開始暖機：版本 %s，%s 題", tenant_id, version, len(questions))
        result = await warm_questions(
            pool, core, tenant, questions, expect_version=version)
        logger.info(
            "品牌 %s 暖機結束：新建 %s、已在快取 %s、略過 %s、失敗 %s%s",
            tenant_id, result["created"], result["hit"], result["skipped"],
            result["failed"],
            f"（中止：{result['aborted']}）" if result["aborted"] else "",
        )
    except asyncio.CancelledError:
        logger.info("品牌 %s 的暖機被新的知識庫更新取代", tenant_id)
        raise
    except Exception:
        logger.exception("品牌 %s 暖機失敗（不影響服務）", tenant_id)


# ---------------------------------------------------------------
# 清除
# ---------------------------------------------------------------


async def clear(pool, tenant_id: int | None = None) -> int:
    """清除快取。指定品牌只清該品牌，不指定清全部。回傳刪除筆數。

    tenant_id=None 是「清全部」——刻意要求明確傳 None 才會發生，
    避免某個變數意外是 None 就把所有品牌的快取一起清掉。
    """
    async with pool.acquire() as conn:
        if tenant_id is None:
            result = await conn.execute("DELETE FROM answer_cache")
        else:
            result = await conn.execute(
                "DELETE FROM answer_cache WHERE tenant_id = $1", tenant_id
            )
    deleted = int(result.split()[-1]) if result else 0
    logger.info("已清除快取 %d 筆（品牌=%s）", deleted, tenant_id if tenant_id else "全部")
    return deleted


async def stats(pool, tenant_id: int) -> dict:
    """該品牌的快取概況，給維運與 warm_cache 收尾用。"""
    version = await current_version(pool, tenant_id)
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT count(*)                                  AS total,
                   count(*) FILTER (WHERE kb_version = $2)   AS valid,
                   COALESCE(sum(hit_count), 0)               AS hits
            FROM answer_cache WHERE tenant_id = $1
            """,
            tenant_id, version,
        )
    return {
        "kb_version": version,
        "total": int(row["total"]),
        "valid": int(row["valid"]),
        "hits": int(row["hits"]),
    }


def _as_list(value) -> list[str]:
    """asyncpg 對 JSONB 可能回 list 也可能回 str，兩種都要能吃（同 tenants._as_dict）。"""
    if isinstance(value, list):
        return [str(v) for v in value]
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return [str(v) for v in parsed] if isinstance(parsed, list) else []
        except ValueError:
            return []
    return []
