"""把既有的對話紀錄補成會員事件。

會員事件流是 2026-09-04 才接上的，接上之前的互動全部沒有留下事件。
結果是 17 個既有會員的一人一頁時間軸是空白的，而更糟的是分眾條件——
`did_event` / `never_did_event` 會把這些人一律當成「從來沒講過話」。
「久未互動喚回」那條旅程若在這個狀態下啟用，會把所有老顧客一次撈進來。

所以這一支的工作不是補資料好看，是補到**判斷會出錯的那些地方**。

## 為什麼預設不寫

事件表是 append-only，沒有唯一鍵，寫錯了不好清。而且事件會餵給旅程與
貼標規則，也就是「誰會收到下一則訊息」。所以 `run()` 預設 `apply=False`，
只回報會發生什麼；要真的寫必須明確帶參數。與群發那一側同一個理由，
也刻意做成同一個形狀——兩處的安全預設如果長得不一樣，遲早有一處會被改掉。

## 為什麼重跑不會產生重複

每一筆回填的 `source` 是 `backfill:message:<訊息編號>`，塞入前先查有沒有
同樣的 source。沒有唯一鍵可以靠，就得自己保證冪等：回填這種事一定會被
重跑（跑到一半斷線、不確定有沒有成功、之後又匯了一批舊資料），
而重跑會不會製造重複，是它能不能安心執行的唯一問題。

`source` 也讓回填的事件與真實 webhook 記下的事件分得出來。時間軸上
兩者一樣都是「他說了一句話」，但如果哪天發現回填算錯了，
分得出來才刪得掉。
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

SOURCE_PREFIX = "backfill:message:"

# occurred_at 取訊息自己的時間，不是現在。用 NOW() 的話這些人會全部
# 變成「剛剛才互動過」，於是喚回旅程一個都撈不到——把「時間軸有東西看」
# 換成「判斷全錯」，那比不回填還糟。
_BACKFILL = f"""
    INSERT INTO member_events (member_id, tenant_id, channel, event_type,
                               source, payload, occurred_at)
    SELECT m.id, m.tenant_id, m.channel, 'message',
           '{SOURCE_PREFIX}' || msg.id,
           jsonb_build_object('message_id', msg.id),
           msg.created_at
      FROM messages msg
      JOIN conversations c ON c.id = msg.conversation_id
      JOIN members m ON m.tenant_id = c.tenant_id
                    AND m.channel = c.channel
                    AND m.external_user_id = c.external_user_id
     WHERE msg.role = 'user'
       AND ($1::int IS NULL OR m.tenant_id = $1)
       AND NOT EXISTS (
             SELECT 1 FROM member_events e
              WHERE e.source = '{SOURCE_PREFIX}' || msg.id)
"""

# 預演走同一組 JOIN 與同一組條件，只是把 INSERT 換成 count。
# 兩句必須是同一個形狀——預演與實際不一致的預演，比沒有預演更危險。
_PLAN = f"""
    SELECT count(*) AS pending, count(DISTINCT m.id) AS people,
           min(msg.created_at) AS earliest, max(msg.created_at) AS latest
      FROM messages msg
      JOIN conversations c ON c.id = msg.conversation_id
      JOIN members m ON m.tenant_id = c.tenant_id
                    AND m.channel = c.channel
                    AND m.external_user_id = c.external_user_id
     WHERE msg.role = 'user'
       AND ($1::int IS NULL OR m.tenant_id = $1)
       AND NOT EXISTS (
             SELECT 1 FROM member_events e
              WHERE e.source = '{SOURCE_PREFIX}' || msg.id)
"""


async def plan(pool, tenant_id: int | None = None) -> dict:
    """還有多少筆沒回填、涉及幾個人、涵蓋哪一段時間。純唯讀。"""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(_PLAN, tenant_id)
    return {"pending": row["pending"], "people": row["people"],
            "earliest": row["earliest"], "latest": row["latest"]}


async def run(pool, tenant_id: int | None = None, *, apply: bool = False) -> dict:
    """回填。`apply=False`（預設）只回報，一列都不寫。

    回傳與 `plan()` 同一種結構再加上 `written`，這樣「預演看到的」與
    「真的做的」是同一份資料，不必兩邊各讀一種格式。
    """
    report = await plan(pool, tenant_id)
    report["applied"] = apply
    report["written"] = 0
    if not apply or not report["pending"]:
        return report

    async with pool.acquire() as conn:
        result = await conn.execute(_BACKFILL, tenant_id)
    # asyncpg 的 execute 回傳 'INSERT 0 220'，最後一段是實際寫入列數。
    # 讀它比再查一次資料庫便宜，也比相信 pending 準——兩者之間
    # 可能剛好有 webhook 寫進了同一筆。
    try:
        report["written"] = int(str(result).rsplit(" ", 1)[-1])
    except ValueError:
        report["written"] = 0
    logger.info("會員事件回填完成 品牌=%s 寫入 %s 筆", tenant_id or "全部", report["written"])
    return report
