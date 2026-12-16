"""具審核與撤回能力的內部知識修訂流程。"""
from __future__ import annotations

import re
import hashlib
import unicodedata

from opencc import OpenCC

from . import cache
from .retrieval import _to_pgvector, embed

S2T = OpenCC("s2t")
TRADITIONAL_EXCEPTIONS = ("核准", "批准", "准予")
KANA = re.compile(r"[\u3040-\u30ff]")
HANGUL = re.compile(r"[\uac00-\ud7af]")
HAN = re.compile(r"[\u3400-\u9fff]")
SIMPLIFIED_EXCLUSIVE = frozenset(
    "请绍垫这为与个们说问让从还对过应开关现实业东书车门间题网软远进连转药复务优传统么"
    "产览认义习买卖众价伤动区华协单卫历县参变叶听启员园围国场块坚处备头学宝导层属"
    "岁师帐带广庄庆库异张归录忆怀态总恶惊愿戏户执扩损换据摆数断无旧显条标样楼欢"
    "气汉汤沟济测灯灵点爱环电画疗盘码礼离种称稳笔级练组细终经结给络绝续维综绿线"
    "编缘职联脑脏节范获营虑虽观规视觉订计议识诈评词询该详语误读课调败账质购费赶"
    "跃辆轮输边达迁选递逻遗邮邻郑释里鉴钉销锁锅错镜长闷闻队阳阴页顶顾预领额风飞"
    "饭饮馆马验鱼鸟麦黄齐齿龙"
)
JAPANESE_SHARED_FORMS = frozenset("学国区体会来数画礼旧麦黄与参宝属庄条点称")
INTERNAL_REFERENCE = re.compile(
    r"(?:qa://|file://|internal://|[a-z]:[\\/]|\\\\|\.(?:xlsx|xls|csv|jsonl?)\b)", re.I
)


class KnowledgeChangeError(ValueError):
    pass


def validate_customer_text(question: str, answer: str) -> tuple[str, str]:
    question, answer = question.strip(), answer.strip()
    if not question or len(question) > 200:
        raise KnowledgeChangeError("QUESTION_LENGTH_INVALID")
    if not answer or len(answer) > 300:
        raise KnowledgeChangeError("ANSWER_LENGTH_INVALID")
    combined = question + "\n" + answer
    # 逐字比對避免 OpenCC 詞組規則把台灣常用「核准」改成「覈准」而誤擋；
    # 只要任一字在 s2t 字典有明確繁體對應，就視為含簡體字。
    if _contains_simplified_chinese(combined):
        raise KnowledgeChangeError("SIMPLIFIED_CHINESE_DENIED")
    normalized = re.sub(r"\s+", "", unicodedata.normalize("NFKC", combined)).lower()
    if INTERNAL_REFERENCE.search(normalized):
        raise KnowledgeChangeError("INTERNAL_REFERENCE_DENIED")
    return question, answer


def _contains_simplified_chinese(text: str) -> bool:
    """只檢查中文段；假名／韓文主導段不拿日韓漢字套簡體規則。"""
    for segment in re.split(r"[\n。！？!?；;]", text):
        if not segment:
            continue
        kana = len(KANA.findall(segment))
        hangul = len(HANGUL.findall(segment))
        han = len(HAN.findall(segment))
        letters = kana + hangul + han
        # 至少兩個目標文字且占東亞文字三成，避免在簡體句尾加一個假名繞過。
        japanese = bool(letters and kana >= 2 and kana / letters >= 0.30)
        korean = bool(letters and hangul >= 2 and hangul / letters >= 0.30)
        denied_chars = (SIMPLIFIED_EXCLUSIVE - JAPANESE_SHARED_FORMS
                        if japanese else SIMPLIFIED_EXCLUSIVE)
        if any(char in denied_chars for char in segment):
            return True
        if japanese or korean:
            continue
        probe = segment
        for accepted in TRADITIONAL_EXCEPTIONS:
            probe = probe.replace(accepted, "")
        if any(S2T.convert(char) != char for char in probe):
            return True
    return False


def published_content(question: str, answer: str) -> str:
    return f"{question}\n{answer}"


def content_hash(content: str | None) -> str | None:
    return hashlib.sha256(content.encode("utf-8")).hexdigest() if content is not None else None


async def propose(pool, actor, tenant_id: int, question: str, answer: str,
                  reason: str = "", target_chunk_id: int | None = None) -> str:
    question, answer = validate_customer_text(question, answer)
    reason = reason.strip()
    if len(reason) < 3:
        raise KnowledgeChangeError("EVIDENCE_REQUIRED")
    if actor.role != "admin" and tenant_id not in actor.tenant_ids:
        raise KnowledgeChangeError("TENANT_FORBIDDEN")
    async with pool.acquire() as conn:
        target_hash = None
        if target_chunk_id is not None:
            target_content = await conn.fetchval(
                "SELECT content FROM kb_chunks WHERE id=$1 AND tenant_id=$2",
                target_chunk_id, tenant_id,
            )
            if target_content is None:
                raise KnowledgeChangeError("TARGET_TENANT_MISMATCH")
            target_hash = content_hash(target_content)
        async with conn.transaction():
            row = await conn.fetchrow("""
                INSERT INTO knowledge_change_requests(
                    tenant_id,target_chunk_id,target_content_hash,question,proposed_answer,reason,
                    proposer_user_id,proposer_username)
                VALUES($1,$2,$3,$4,$5,$6,$7,$8) RETURNING id,created_at
            """, tenant_id, target_chunk_id, target_hash, question, answer, reason[:1000],
                actor.user_id, actor.username)
            serial = f"KA-{row['created_at']:%Y%m%d}-{row['id']:06d}"
            await conn.execute("UPDATE knowledge_change_requests SET serial=$2 WHERE id=$1",
                               row["id"], serial)
    return serial


async def _finish_publication(app, tenant_id: int) -> None:
    await app.state.retriever.build_bm25_index()


async def _bump_version(conn, tenant_id: int) -> int:
    """與知識內容放在同一交易，避免新內容已發布但舊快取仍有效。

    這裡刻意**不**呼叫 `cache.bump_version()`：它的簽章是
    `bump_version(pool, tenant_id)`，會自己去 pool 借一條新連線，
    沒辦法加入本模組已經開著的交易。詳見 `_schedule_cache_warm` 的說明。
    """
    return int(await conn.fetchval("""INSERT INTO kb_versions(tenant_id,version,updated_at)
        VALUES($1,1,NOW()) ON CONFLICT(tenant_id) DO UPDATE
        SET version=kb_versions.version+1,updated_at=NOW() RETURNING version""", tenant_id))


def _schedule_cache_warm(pool, tenant_id: int, version: int) -> None:
    """升版只讓快取整組失效，這裡把「把常用問題補回來」的背景暖機排上去。

    沒有這一句時，審核通過／撤回這條路徑只失效不補回——接下來一段時間
    每位顧客都走完整 LLM 生成（慢又付費），而且空快取每輪仍要算一次問題向量，
    等於付了錢換不到東西。`cache.bump_version()` 內建這一步，本模組因為
    自己在交易裡升版而繞過了它，所以要在這裡補回同一個行為。

    為什麼不直接改成呼叫 `cache.bump_version(pool, ...)`：
        它只收 pool、自己開新連線，塞進本模組的交易裡會有兩個後果——
        1. 版本號在另一條連線上**先行提交**，知識內容卻還沒提交。
           交易之後若回滾，版本已經升掉，`_bump_version` 要求的
           「內容與版本同一交易」這條不變式就破了。
        2. 它會在那個時間點就把暖機排出去。暖機是背景工作、用的是另一條連線，
           讀 kb_chunks 時看到的是**尚未提交**的舊內容——用舊知識產生答案
           再蓋上新版本號寫回快取，比完全不暖機更糟。
        所以版本號照舊在交易內用 `_bump_version(conn, ...)` 升，
        只把 cache.py 裡的排程函式 `schedule_warm()` 拿過來用。

    呼叫時機（兩個條件都要滿足，不可以往前搬進交易裡）：
        a. 交易已經提交——保證暖機讀得到的是新內容。
        b. BM25 索引已經重建成功——暖機跑的是真實生成流程，
           索引還是舊的就會拿舊段落去答，答案照樣是過期的。
    不可以靠 cache 的 `CACHE_WARM_DELAY_SEC` 延遲來代替 a：
    那是環境變數、可以被設成 0，時序正確性不該建立在一個可調旋鈕上。
    """
    cache.schedule_warm(pool, tenant_id, version)


async def approve(app, actor, request_id: int, note: str = "") -> str:
    if actor.role not in {"admin", "supervisor"}:
        raise KnowledgeChangeError("REVIEW_ROLE_REQUIRED")
    pool = app.state.pool
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT * FROM knowledge_change_requests WHERE id=$1 FOR UPDATE", request_id)
            if row is None or row["status"] != "pending":
                raise KnowledgeChangeError("REQUEST_NOT_PENDING")
            if actor.role != "admin" and row["tenant_id"] not in actor.tenant_ids:
                raise KnowledgeChangeError("TENANT_FORBIDDEN")
            content = published_content(row["question"], row["proposed_answer"])
            vector = _to_pgvector(await embed(content))
            previous = None
            previous_embedding = None
            previous_token_count = None
            document_id = None
            chunk_id = row["target_chunk_id"]
            if row["target_chunk_id"]:
                chunk = await conn.fetchrow(
                    "SELECT content,embedding::text AS embedding_text,token_count FROM kb_chunks WHERE id=$1 AND tenant_id=$2 FOR UPDATE",
                    row["target_chunk_id"], row["tenant_id"])
                if chunk is None:
                    raise KnowledgeChangeError("TARGET_TENANT_MISMATCH")
                if content_hash(chunk["content"]) != row["target_content_hash"]:
                    raise KnowledgeChangeError("TARGET_VERSION_DRIFT")
                previous = chunk["content"]
                previous_embedding = chunk["embedding_text"]
                previous_token_count = chunk["token_count"]
                await conn.execute("""UPDATE kb_chunks SET content=$3,embedding=$4::vector,
                    token_count=$5 WHERE id=$1 AND tenant_id=$2""",
                                   row["target_chunk_id"], row["tenant_id"], content,
                                   vector, len(content))
            else:
                document_id = await conn.fetchval("""INSERT INTO kb_documents(
                    tenant_id,title,source_url,category) VALUES($1,$2,NULL,'internal-approved') RETURNING id""",
                                                    row["tenant_id"], f"內部核准問答 {row['serial']}")
                chunk_id = await conn.fetchval("""INSERT INTO kb_chunks(
                    tenant_id,document_id,chunk_index,content,embedding,token_count)
                    VALUES($1,$2,0,$3,$4::vector,$5) RETURNING id""",
                                   row["tenant_id"], document_id, content, vector, len(content))
            version = await _bump_version(conn, row["tenant_id"])
            await conn.execute("""UPDATE knowledge_change_requests SET status='published',
                reviewer_user_id=$2,reviewer_username=$3,review_note=$4,previous_content=$5,
                previous_embedding=$6::vector,previous_token_count=$7,published_content=$8,
                published_embedding=$9::vector,published_token_count=$10,
                published_content_hash=$11,published_chunk_id=$12,
                published_document_id=$13,published_version=$14,reviewed_at=NOW(),published_at=NOW()
                WHERE id=$1""", request_id, actor.user_id, actor.username, note.strip()[:1000],
                               previous, previous_embedding, previous_token_count, content, vector, len(content),
                               content_hash(content), chunk_id, document_id, version)
    try:
        await _finish_publication(app, row["tenant_id"])
    except Exception as exc:
        await _compensate_failed_publish(app, request_id, str(exc))
        raise KnowledgeChangeError("INDEX_REFRESH_FAILED_REVERTED") from exc
    _schedule_cache_warm(pool, row["tenant_id"], version)
    return row["serial"]


async def _compensate_failed_publish(app, request_id: int, error: str) -> None:
    """索引刷新失敗時回復內容，避免資料庫與記憶體索引處於兩個版本。"""
    pool = app.state.pool
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT * FROM knowledge_change_requests WHERE id=$1 FOR UPDATE", request_id)
            if row is None or row["status"] != "published":
                return
            if row["target_chunk_id"]:
                current = await conn.fetchval("SELECT content FROM kb_chunks WHERE id=$1 AND tenant_id=$2 FOR UPDATE",
                                              row["published_chunk_id"], row["tenant_id"])
                if content_hash(current) != row["published_content_hash"]:
                    raise KnowledgeChangeError("COMPENSATION_VERSION_CONFLICT")
                await conn.execute("""UPDATE kb_chunks SET content=$3,embedding=$4::vector,token_count=$5
                    WHERE id=$1 AND tenant_id=$2""", row["published_chunk_id"], row["tenant_id"],
                                   row["previous_content"], row["previous_embedding"],
                                   row["previous_token_count"])
            else:
                chunks = await conn.fetch("""SELECT id,content FROM kb_chunks
                    WHERE document_id=$1 AND tenant_id=$2 ORDER BY id FOR UPDATE""",
                                          row["published_document_id"], row["tenant_id"])
                if (len(chunks) != 1 or chunks[0]["id"] != row["published_chunk_id"]
                        or content_hash(chunks[0]["content"]) != row["published_content_hash"]):
                    raise KnowledgeChangeError("COMPENSATION_VERSION_CONFLICT")
                await conn.execute("""DELETE FROM kb_documents WHERE id=$1 AND tenant_id=$2
                    AND category='internal-approved'""", row["published_document_id"], row["tenant_id"])
            reverted_version = await _bump_version(conn, row["tenant_id"])
            await conn.execute("""UPDATE knowledge_change_requests SET status='pending',
                review_note=$2,reviewer_user_id=NULL,reviewer_username=NULL,reviewed_at=NULL,
                published_at=NULL,published_chunk_id=NULL,published_document_id=NULL,
                previous_embedding=NULL,previous_token_count=NULL,published_embedding=NULL,
                published_token_count=NULL,published_content=NULL,published_content_hash=NULL,
                published_version=NULL WHERE id=$1""",
                               request_id, ("索引更新失敗，已自動回復：" + error)[:1000])
    # build 採完成後才原子替換；第一次 build 失敗時，記憶體仍是舊索引，
    # 此處資料庫也已回復舊版，因此不再冒險重建。
    # 補償同樣升了版＝快取同樣整組失效，所以同樣要暖機，否則這條錯誤路徑
    # 會留下和「只失效不補回」一模一樣的空快取。記憶體索引與資料庫此刻都是舊版，
    # 兩邊一致，暖機產生的答案有效。
    _schedule_cache_warm(pool, row["tenant_id"], reverted_version)


async def reject(pool, actor, request_id: int, note: str) -> str:
    if actor.role not in {"admin", "supervisor"}:
        raise KnowledgeChangeError("REVIEW_ROLE_REQUIRED")
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow("SELECT * FROM knowledge_change_requests WHERE id=$1 FOR UPDATE",
                                      request_id)
            if row is None or row["status"] != "pending":
                raise KnowledgeChangeError("REQUEST_NOT_PENDING")
            if actor.role != "admin" and row["tenant_id"] not in actor.tenant_ids:
                raise KnowledgeChangeError("TENANT_FORBIDDEN")
            await conn.execute("""UPDATE knowledge_change_requests SET status='rejected',
                reviewer_user_id=$2,reviewer_username=$3,review_note=$4,reviewed_at=NOW() WHERE id=$1""",
                               request_id, actor.user_id, actor.username, note.strip()[:1000])
    return row["serial"]


async def rollback(app, actor, request_id: int, note: str = "") -> str:
    if actor.role not in {"admin", "supervisor"}:
        raise KnowledgeChangeError("REVIEW_ROLE_REQUIRED")
    pool = app.state.pool
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT * FROM knowledge_change_requests WHERE id=$1 FOR UPDATE", request_id)
            if row is None or row["status"] != "published":
                raise KnowledgeChangeError("REQUEST_NOT_PUBLISHED")
            if actor.role != "admin" and row["tenant_id"] not in actor.tenant_ids:
                raise KnowledgeChangeError("TENANT_FORBIDDEN")
            if row["target_chunk_id"]:
                if row["previous_content"] is None:
                    raise KnowledgeChangeError("ROLLBACK_SNAPSHOT_MISSING")
                current = await conn.fetchval("SELECT content FROM kb_chunks WHERE id=$1 AND tenant_id=$2 FOR UPDATE",
                                              row["published_chunk_id"], row["tenant_id"])
                if content_hash(current) != row["published_content_hash"]:
                    raise KnowledgeChangeError("ROLLBACK_VERSION_CONFLICT")
                changed = await conn.execute("""UPDATE kb_chunks SET content=$3,embedding=$4::vector,
                    token_count=$5 WHERE id=$1 AND tenant_id=$2""",
                                             row["published_chunk_id"], row["tenant_id"],
                                             row["previous_content"], row["previous_embedding"],
                                             row["previous_token_count"])
                if changed != "UPDATE 1":
                    raise KnowledgeChangeError("ROLLBACK_TARGET_MISSING")
            else:
                chunks = await conn.fetch("""SELECT id,content FROM kb_chunks
                    WHERE document_id=$1 AND tenant_id=$2 ORDER BY id FOR UPDATE""",
                                          row["published_document_id"], row["tenant_id"])
                if (len(chunks) != 1 or chunks[0]["id"] != row["published_chunk_id"]
                        or content_hash(chunks[0]["content"]) != row["published_content_hash"]):
                    raise KnowledgeChangeError("ROLLBACK_VERSION_CONFLICT")
                deleted = await conn.execute("""DELETE FROM kb_documents WHERE id=$1 AND tenant_id=$2
                    AND category='internal-approved'""", row["published_document_id"], row["tenant_id"])
                if deleted != "DELETE 1":
                    raise KnowledgeChangeError("ROLLBACK_TARGET_MISSING")
            rolled_version = await _bump_version(conn, row["tenant_id"])
            await conn.execute("""UPDATE knowledge_change_requests SET status='rolled_back',
                review_note=CASE WHEN $2='' THEN review_note ELSE review_note||E'\n撤回：'||$2 END,
                rollback_user_id=$3,rollback_username=$4,rolled_back_version=$5,
                rolled_back_at=NOW() WHERE id=$1""", request_id, note.strip()[:1000],
                               actor.user_id, actor.username, rolled_version)
    try:
        await _finish_publication(app, row["tenant_id"])
    except Exception as exc:
        await _compensate_failed_rollback(app, row)
        raise KnowledgeChangeError("ROLLBACK_INDEX_REFRESH_FAILED") from exc
    _schedule_cache_warm(pool, row["tenant_id"], rolled_version)
    return row["serial"]


async def _compensate_failed_rollback(app, row) -> None:
    """撤回後索引刷新失敗時重新套回已發布版，與仍在記憶體中的索引一致。"""
    async with app.state.pool.acquire() as conn:
        async with conn.transaction():
            if row["target_chunk_id"]:
                current = await conn.fetchval("SELECT content FROM kb_chunks WHERE id=$1 AND tenant_id=$2 FOR UPDATE",
                                              row["published_chunk_id"], row["tenant_id"])
                if content_hash(current) != content_hash(row["previous_content"]):
                    raise KnowledgeChangeError("ROLLBACK_COMPENSATION_CONFLICT")
                await conn.execute("""UPDATE kb_chunks SET content=$3,embedding=$4::vector,token_count=$5
                    WHERE id=$1 AND tenant_id=$2""", row["published_chunk_id"], row["tenant_id"],
                                   row["published_content"], row["published_embedding"],
                                   row["published_token_count"])
            else:
                await conn.execute("""INSERT INTO kb_documents(id,tenant_id,title,source_url,category)
                    VALUES($1,$2,$3,NULL,'internal-approved')""", row["published_document_id"],
                                   row["tenant_id"], f"內部核准問答 {row['serial']}")
                await conn.execute("""INSERT INTO kb_chunks(id,tenant_id,document_id,chunk_index,content,embedding,token_count)
                    VALUES($1,$2,$3,0,$4,$5::vector,$6)""", row["published_chunk_id"], row["tenant_id"],
                                   row["published_document_id"], row["published_content"],
                                   row["published_embedding"], row["published_token_count"])
            version = await _bump_version(conn, row["tenant_id"])
            await conn.execute("""UPDATE knowledge_change_requests SET status='published',
                published_document_id=$2,published_chunk_id=$3,published_version=$4,
                rollback_user_id=NULL,rollback_username=NULL,rolled_back_version=NULL,
                rolled_back_at=NULL WHERE id=$1""", row["id"], row["published_document_id"],
                               row["published_chunk_id"], version)
    # 理由同 `_compensate_failed_publish`：補償也升了版，快取同樣整組失效。
    _schedule_cache_warm(app.state.pool, row["tenant_id"], version)
