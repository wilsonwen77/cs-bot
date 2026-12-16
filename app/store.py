"""對話狀態存取：conversations / messages / handoffs。"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone
from uuid import UUID, uuid4

from . import customer_card, members
from .brand_profiles import profile_for
from .config import settings
from .service_hours import PRESENCE_TTL_SECONDS, TAIPEI
from .usage_ledger import UsageContext

from .notify import notify_handoff

logger = logging.getLogger(__name__)

# A 超時提醒的「本張已提醒」機械標記：寫成 handoff_events 的 note（kind='note' 在合法清單內、
# 且會顯示在工作台時間軸＝客服看得到），detail 以此前綴開頭；find_overdue 以 NOT EXISTS 此前綴
# 排除＝per-ticket 冪等。前綴刻意用非人工會打的字樣，避免誤判人工 note。
SLA_REMINDER_MARK = "⏰SLA超時系統提醒"

SUMMARY_PREFIX = "conversation_summary:"
CUSTOMER_CARD_PREFIX = "customer_card:"

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?:\+?886[-\s]?)?0?9\d{2}[-\s]?\d{3}[-\s]?\d{3}")


def _redact_contact(text: str) -> str:
    text = _EMAIL_RE.sub("[EMAIL]", text)
    return _PHONE_RE.sub("[PHONE]", text)


def _infer_customer_card(history: list[dict], last_visit: str = "",
                         had_handoff: bool = False, *, tenant_slug: str = "",
                         labels: customer_card.CardLabels | None = None) -> str:
    """組出存進 messages 的那張顧客卡。

    身份與主題兩欄的判定搬去 `customer_card` 了，理由寫在那個模組的開頭：
    舊的那份詞表是「UTTEC 專屬詞 ＋ 通用電商詞」混在一起、沒有品牌界線，
    於是別的品牌問保養問政策一個都判不出來，反而會被 UTTEC 的機構詞誤中。

    `labels` 傳進來就直接用（背景 Qwen 判完補寫時走這條），
    沒傳就用同品牌的關鍵詞比對現算——這一步在顧客的路徑上，不能等模型。

    其餘四欄留在這裡：它們是資料庫欄位的直接改寫，沒有判斷可言。
    欄名一個字都不能動——`admin_members._parse_customer_card` 是照字面取的。
    """
    resolved = labels or customer_card.fallback_labels(history, tenant_slug)
    user_text = "\n".join(m["content"] for m in history if m["role"] == "user")
    latest_need = next((m["content"] for m in reversed(history) if m["role"] == "user"), "")
    contact_provided = "是" if (_EMAIL_RE.search(user_text) or _PHONE_RE.search(user_text)) else "否"
    return "\n".join([
        "【顧客卡】",
        f"可能身份：{'、'.join(resolved.identities) or customer_card.UNDETERMINED}",
        f"關注方向：{'、'.join(resolved.topics) or customer_card.UNDETERMINED}",
        f"已提供聯絡方式：{contact_provided}",
        f"上次互動：{last_visit or '第一次來訪'}",
        f"曾轉人工：{'是' if had_handoff else '否'}",
        f"最近需求：{_redact_contact(latest_need)[:120] or '尚未整理'}",
    ])


def _summarize_conversation(history: list[dict], tenant=None) -> str:
    recent_user = [_redact_contact(m["content"]).strip() for m in history if m["role"] == "user"]
    if not recent_user:
        return "【對話摘要】目前還沒有足夠內容。"
    profile = profile_for(tenant)
    key_points = []
    joined = "\n".join(recent_user)
    product_label = (
        f"顧客在評估 {profile.assistant_name.replace(' 客服小幫手', '')} 產品或購物服務"
        if profile else "顧客在評估尋易定位鞋墊或 Ultra Tag 相關服務"
    )
    order_label = (
        f"顧客正在查詢 {profile.assistant_name.replace(' 客服小幫手', '')} 訂單/配送狀態"
        if profile else "顧客正在查詢訂單/配送狀態"
    )
    for label, pattern in (
        (product_label, r"鞋墊|Ultra|定位|產品|APP|app|保養|保健|洗髮|晚霜|益生菌|膠原|商品"),
        ("顧客關心外出安全/走失預防", r"外出|走失|安全|自行離開"),
        ("顧客可能有機構導入或報價意願", r"日照|長照|機構|導入|報價|方案"),
        ("顧客可能需要客服接續", r"客服|人工|聯絡|電話|Email|email"),
        (order_label, r"訂單|order|出貨|配送|到貨|包裹|追蹤"),
        ("顧客有付款/發票問題", r"付款|刷卡|信用卡|發票|統編|載具|金流"),
        ("顧客有退換貨/退款問題", r"退貨|換貨|退款|取消訂單|修改訂單"),
    ):
        if re.search(pattern, joined):
            key_points.append(label)
    tail = "；".join(recent_user[-4:])
    return "【對話摘要】" + ("；".join(key_points) if key_points else "顧客正在探索需求") + f"。最近提到：{tail[:240]}"


# 催促通知節流（刀 A，團隊 2026-09-03 核准閾值，上線後可調）。
# 白話：顧客連按十次轉真人，客服不需要十封信——
#   15 分鐘內的重複只記數；隔 30 分鐘或累計第 3 次補一封「顧客又催了」；
#   單子擺超過 4 小時還被催，寄升級通知。
ESCALATION_QUIET_MINUTES = 15
ESCALATION_REMIND_MINUTES = 30
ESCALATION_REMIND_COUNT = 3
ESCALATION_URGENT_HOURS = 4


def should_notify_escalation(*, count: int, minutes_since_last: float,
                             hours_since_created: float) -> tuple[bool, str]:
    """再催時要不要寄通知。回 (寄不寄, 標籤)。

    count＝含本次的累計發起次數（第一張單建立時不走這裡，一定寄）。

    Codex 審查（Major）修正：靜默期是最外層的閘——老單連催 5 次不能連寄
    5 封升級信。urgent 只在「跨過 4 小時門檻」且「距上次已滿靜默期」時寄。
    """
    if minutes_since_last < ESCALATION_QUIET_MINUTES:
        return False, "quiet"
    if hours_since_created >= ESCALATION_URGENT_HOURS:
        return True, "urgent"
    if minutes_since_last >= ESCALATION_REMIND_MINUTES or count >= ESCALATION_REMIND_COUNT:
        return True, "remind"
    return False, "quiet"


# 顧客卡背景補寫的節流與任務保管。
#
# 節流的理由：顧客連打十句話會觸發十次記憶重整，十次都送去跑模型只是把 Ollama
# 塞住，而那十句話判出來的結果幾乎一樣。這是程序內的記憶體字典，多個 worker
# 各節流各的——真正防重複的是 `pg_try_advisory_lock`，這裡只是先擋掉大部分。
_card_refine_seen: dict[int, float] = {}
# 保存 task 的強參考。asyncio 只保留弱參考，不留著的話任務可能在跑完前被回收
# （web_channel 的 _track_background 是同一個理由）。
_card_refine_tasks: set = set()
# 正在跑的對話。這是「同一場對話不要同時跑兩個」的互斥，刻意放程序內而不是
# 資料庫的 advisory lock——理由寫在 refine_customer_card_with_qwen 的說明裡：
# 資料庫鎖要握著連線，而這條路徑一跑就是十幾秒。
_card_refine_inflight: set[int] = set()


def _card_refine_due(conversation_id: int, now: float | None = None) -> bool:
    """這場對話現在該不該重跑模型判定。"""
    cooldown = settings.qwen_customer_card_cooldown_sec
    stamp = time.monotonic() if now is None else now
    last = _card_refine_seen.get(conversation_id)
    if last is not None and stamp - last < cooldown:
        return False
    _card_refine_seen[conversation_id] = stamp
    return True


def _track_card_refine(task) -> None:
    _card_refine_tasks.add(task)
    task.add_done_callback(_card_refine_tasks.discard)


async def _notify_safely(tenant, reason: str, question: str, transcript: str) -> None:
    """背景寄信。失敗只記 log——工單已經進資料庫了，不會遺失。"""
    try:
        await notify_handoff(tenant, reason, question, transcript)
    except Exception:
        logger.exception("背景寄送轉真人通知失敗（工單已在資料庫，不影響客戶）")


# 在線列的寫入。ON CONFLICT 的 WHERE 是競爭寫入的最後一道：兩個帳號同時對還沒綁定的列心跳，
# 前置檢查都看到 NULL，後寫的那個會被這裡擋下（更新 0 列），不會蓋掉前者。
# 抽成常數讓測試直接對它送「已綁 A、送 B」（tests/test_handoff_actor_ids_db.py）。
PRESENCE_UPSERT_SQL = """
    INSERT INTO agent_presence(session_id, tenant_id, display_name, status, user_id)
    SELECT $1, id, $2, $3, $5 FROM tenants WHERE id=$4 AND is_active
    ON CONFLICT(session_id, tenant_id) DO UPDATE
       SET display_name = EXCLUDED.display_name,
           user_id = COALESCE(EXCLUDED.user_id, agent_presence.user_id),
           status = EXCLUDED.status, last_seen_at = NOW()
     WHERE agent_presence.user_id IS NULL OR EXCLUDED.user_id IS NULL
        OR agent_presence.user_id = EXCLUDED.user_id
"""


class Store:
    def __init__(self, pool):
        self._pool = pool

    async def heartbeat_agent(self, session_id: UUID, tenant_id: int, status: str,
                              display_name: str = "客服人員", user_id: int | None = None) -> None:
        """user_id：登入者的帳號 ID（sql/041，刀 B）。名字會重複、會改，ID 不會；
        緊急救援權杖沒有帳號列，傳 None 是正確的。"""
        if status not in {"online", "busy", "offline"}:
            raise ValueError("AGENT_STATUS_INVALID")
        async with self._pool.acquire() as conn:
            # 這個工作階段（UUID）已經綁了別人的帳號 ID 就不收：agent cookie 被拿到另一個登入去用時，
            # 不能把在線列改成第二個人（Codex 異質審查 2026-09-11）。
            # 一個 UUID 在所有品牌只能是同一個人。「查所有品牌的綁定 → 寫入」整段用
            # 以 UUID 為鍵的 advisory lock 序列化（Codex r4：兩個帳號同時對不同品牌心跳，
            # 兩個主鍵都插得進去，只靠同一列的 ON CONFLICT WHERE 擋不住）。
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", str(session_id))
                if user_id is not None:
                    bound = [r["user_id"] for r in await conn.fetch(
                        "SELECT DISTINCT user_id FROM agent_presence WHERE session_id=$1 AND user_id IS NOT NULL", session_id)]
                    if any(b != user_id for b in bound):
                        raise ValueError("AGENT_SESSION_MISMATCH")
                result = await conn.execute(
                    PRESENCE_UPSERT_SQL, session_id, display_name[:80] or "客服人員", status, tenant_id, user_id)
                if result == "INSERT 0 0":
                    # 品牌不存在時 SELECT 沒有列，也是 0；那一種本來就靜默。分辨方式：列存在但沒更新＝身分不符。
                    clash = await conn.fetchval(
                        "SELECT user_id FROM agent_presence WHERE session_id=$1 AND tenant_id=$2", session_id, tenant_id)
                    if clash is not None and user_id is not None and clash != user_id:
                        raise ValueError("AGENT_SESSION_MISMATCH")

    async def agent_bound_user_ids(self, session_id: UUID) -> set[int]:
        """這個工作階段在**所有**品牌綁過的帳號 ID（正常只會有一個）。"""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT DISTINCT user_id FROM agent_presence WHERE session_id=$1 AND user_id IS NOT NULL", session_id)
        return {r["user_id"] for r in rows}

    async def bind_agent_session(self, session_id: UUID, user_id: int | None) -> None:
        """工單操作前把工作階段綁到登入者：跟心跳同一把 advisory lock，核對與綁定是同一個交易。

        沒綁過的 UUID 當場綁上（之後別人的心跳就會被擋）；已綁別人 → AGENT_SESSION_MISMATCH。
        Codex r5 F3：只查不綁的話，「查到沒綁 → 別人心跳綁走 → 我用它接手」這個窗口關不掉。
        user_id None（救援權杖）只核對、不綁。
        """
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", str(session_id))
                rows = await conn.fetch("SELECT user_id FROM agent_presence WHERE session_id=$1", session_id)
                if not rows:
                    # 這個 UUID 連一列在線紀錄都沒有：沒有東西可以綁，放行等於留一個
                    # 「別人先心跳綁走、我再拿它操作」的窗口（Codex r6 F3）。先心跳才能動工單。
                    raise ValueError("AGENT_SESSION_INVALID")
                bound = {r["user_id"] for r in rows if r["user_id"] is not None}
                if user_id is not None and any(b != user_id for b in bound):
                    raise ValueError("AGENT_SESSION_MISMATCH")
                if user_id is not None:
                    await conn.execute(
                        "UPDATE agent_presence SET user_id=$2 WHERE session_id=$1 AND user_id IS NULL", session_id, user_id)

    async def mark_agent_offline(self, session_id: UUID) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE agent_presence SET status='offline', last_seen_at=NOW() WHERE session_id=$1",
                session_id,
            )

    async def agent_display_name(self, session_id: UUID) -> str | None:
        """這個客服工作階段目前的顯示名稱（事件流的 actor 用）。"""
        identity = await self.agent_identity(session_id)
        return identity[0] if identity else None

    async def agent_identity(self, session_id: UUID) -> tuple[str, int | None] | None:
        """(顯示名稱, 帳號 ID)。事件流兩個都記：名字給人看，ID 給「我的帳號」對帳。"""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT display_name, user_id FROM agent_presence WHERE session_id=$1"
                " ORDER BY last_seen_at DESC LIMIT 1", session_id)
        return (row["display_name"], row["user_id"]) if row else None

    async def add_handoff_event(self, handoff_id: int, actor: str, kind: str,
                                detail: str | None = None, conn=None,
                                actor_user_id: int | None = None) -> None:
        """工單事件流（刀 B）：append-only，一列一動作。失敗只記 log——
        事件是稽核不是交易主體，不准反過來弄掛主流程。
        actor_user_id：人做的動作帶帳號 ID（sql/041）；customer／system 沒有，留 None。"""
        sql = ("INSERT INTO handoff_events(handoff_id, actor, kind, detail, actor_user_id)"
               " VALUES($1, $2, $3, $4, $5)")
        try:
            if conn is not None:
                # Codex 審查（Major）修正：在外層交易內直接吞例外是謊言——
                # 陳述一失敗整個交易就進 aborted，後面的主流程 SQL 全掛。
                # 包一層 nested transaction（=SAVEPOINT）：事件炸掉只回滾自己，
                # claim/resolve/create 的主體照走。
                async with conn.transaction():
                    await conn.execute(sql, handoff_id, actor, kind, detail, actor_user_id)
            else:
                async with self._pool.acquire() as c:
                    await c.execute(sql, handoff_id, actor, kind, detail, actor_user_id)
        except Exception:
            logger.exception("工單事件寫入失敗 handoff=%s kind=%s", handoff_id, kind)

    async def handoff_events(self, handoff_ids: list[int]) -> dict[int, list[dict]]:
        """一次撈整頁工單的事件，回 {handoff_id: [事件…時間正序]}。"""
        if not handoff_ids:
            return {}
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT handoff_id, at, actor, kind, detail FROM handoff_events"
                " WHERE handoff_id = ANY($1) ORDER BY at, id", handoff_ids)
        grouped: dict[int, list[dict]] = {}
        for r in rows:
            grouped.setdefault(r["handoff_id"], []).append(dict(r))
        return grouped

    async def find_overdue_unreminded_handoffs(self, older_than_hours: int) -> list[dict]:
        """A 超時提醒：未結、建立超過門檻、且尚未提醒過（無 sla_reminded 事件）的工單。
        回每張的 handoff_id/conversation_id/tenant_id/lang/age_hours/收件人(品牌 notify_email 或 None)/最後問句。
        per-ticket 冪等靠 NOT EXISTS sla_reminded 事件＋提醒後補一筆該事件（見 handoff_sla.sweep_once）。"""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT h.id AS handoff_id, h.conversation_id, c.tenant_id, c.preferred_lang,
                       EXTRACT(EPOCH FROM (NOW() - h.created_at)) / 3600.0 AS age_hours,
                       t.settings->>'notify_email' AS tenant_email,
                       (SELECT m.content FROM messages m
                         WHERE m.conversation_id = c.id AND m.role = 'user'
                         ORDER BY m.id DESC LIMIT 1) AS question
                  FROM handoffs h
                  JOIN conversations c ON c.id = h.conversation_id
                  JOIN tenants t ON t.id = c.tenant_id
                 WHERE h.resolved_at IS NULL
                   AND h.created_at < NOW() - ($1 * INTERVAL '1 hour')
                   AND NOT EXISTS (SELECT 1 FROM handoff_events e
                                    WHERE e.handoff_id = h.id AND e.kind = 'note'
                                      AND e.detail LIKE $2)
                 ORDER BY h.created_at
                """,
                older_than_hours, SLA_REMINDER_MARK + "%",
            )
        return [dict(r) for r in rows]

    async def count_monthly_pushes(self, tenant_id: int) -> int:
        """B 月額度：本租戶本月 push 送出數。月界以台北時區為準（與 quota_reminder 的月標記
        %Y-%m 台北同一口徑）：date_trunc 在台北牆鐘上切月、再轉回 timestamptz 與 occurred_at 比，
        避免每月初台北 00:00–08:00 計數窗與月標記落在不同月（2026-10-03 修 Minor 2）。"""
        async with self._pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT count(*) FROM member_events "
                "WHERE tenant_id = $1 AND event_type = 'push' "
                "AND occurred_at >= date_trunc('month', NOW() AT TIME ZONE 'Asia/Taipei') "
                "AT TIME ZONE 'Asia/Taipei'",
                tenant_id,
            ) or 0

    async def mark_sla_reminded(self, handoff_id: int, detail: str) -> None:
        """A 超時提醒的冪等標記：寫一筆 note 事件。與 add_handoff_event 不同，**失敗會丟例外**——
        冪等的前提是標記真的落庫；若吞掉例外，DB 一抖（寫入失敗）就會害下一輪重撈、重寄同一張
        （2026-10-03 修 Minor 1：sweep_once 標記落庫成功才寄信/計數，失敗則本輪跳過、下輪重試）。"""
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO handoff_events(handoff_id, actor, kind, detail) "
                "VALUES($1, 'system', 'note', $2)",
                handoff_id, detail)

    async def get_quota_reminded_month(self, tenant_id: int) -> str | None:
        """B 冪等：這個租戶上次被提醒額度的月份（YYYY-MM），存在 tenants.settings。"""
        async with self._pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT settings->>'quota_reminded_month' FROM tenants WHERE id = $1", tenant_id)

    async def mark_quota_reminded(self, tenant_id: int, month: str) -> None:
        """B 冪等：記下這個租戶本月已提醒，避免同月重複提醒。"""
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE tenants SET settings = "
                "jsonb_set(COALESCE(settings, '{}'::jsonb), '{quota_reminded_month}', to_jsonb($2::text)) "
                "WHERE id = $1", tenant_id, month)

    async def claim_handoff(self, handoff_id: int, session_id: UUID) -> str:
        """以列鎖保證同一張工單只能有一位擁有者。"""
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT h.resolved_at, h.assigned_session_id, c.tenant_id
                      FROM handoffs h JOIN conversations c ON c.id=h.conversation_id
                     WHERE h.id=$1 FOR UPDATE OF h
                    """, handoff_id,
                )
                if row is None or row["resolved_at"] is not None:
                    return "HANDOFF_UNAVAILABLE"
                agent = await conn.fetchrow(
                    """
                    SELECT display_name, user_id FROM agent_presence
                     WHERE session_id=$1 AND tenant_id=$2 AND status = 'online'
                       AND last_seen_at >= NOW() - ($3 * INTERVAL '1 second')
                    """, session_id, row["tenant_id"], PRESENCE_TTL_SECONDS,
                )
                if agent is None:
                    return "AGENT_NOT_ACTIVE"
                owner = row["assigned_session_id"]
                if owner == session_id:
                    return "CLAIMED"
                if owner is not None:
                    return "HANDOFF_ALREADY_CLAIMED"
                await conn.execute(
                    """UPDATE handoffs SET assigned_session_id=$2,
                           assigned_agent_name=$3, assigned_user_id=$4, assigned_at=NOW() WHERE id=$1""",
                    handoff_id, session_id, agent["display_name"], agent["user_id"],
                )
                await self.add_handoff_event(
                    handoff_id, agent["display_name"], "claim", conn=conn,
                    actor_user_id=agent["user_id"])
                return "CLAIMED"

    async def reassign_handoff(self, handoff_id: int, from_session: UUID,
                               to_session: UUID) -> str:
        """把接手中的工單轉給在線同事（刀 C）。

        規則與 claim 同一家族：列鎖、僅擁有者可轉、目標必須是同品牌、
        在線或忙碌且心跳新鮮的客服（忙碌＝在崗，可承接）——把單轉給下班的人等於把顧客丟進黑洞。
        品牌牆（團隊 裁示）由 presence 的 tenant 比對天然守住。
        """
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT h.resolved_at, h.assigned_session_id,
                           h.assigned_agent_name, h.assigned_user_id, c.tenant_id
                      FROM handoffs h JOIN conversations c ON c.id=h.conversation_id
                     WHERE h.id=$1 FOR UPDATE OF h
                    """, handoff_id,
                )
                if row is None or row["resolved_at"] is not None:
                    return "HANDOFF_UNAVAILABLE"
                if row["assigned_session_id"] != from_session:
                    return "HANDOFF_NOT_OWNED"
                target = await conn.fetchrow(
                    """
                    SELECT display_name, user_id FROM agent_presence
                     WHERE session_id=$1 AND tenant_id=$2
                       AND status IN ('online','busy')
                       AND last_seen_at >= NOW() - ($3 * INTERVAL '1 second')
                    """, to_session, row["tenant_id"], PRESENCE_TTL_SECONDS,
                )
                if target is None:
                    return "TARGET_NOT_ACTIVE"
                # 事件記「按下轉派的人」——從他自己的在線列拿名字與 ID，不拿工單上的舊接手欄
                # （部署前接手的工單那一欄是 NULL，會讓新動作繼續沒有 ID；Codex 異質審查 2026-09-11）。
                operator = await conn.fetchrow(
                    "SELECT display_name, user_id FROM agent_presence WHERE session_id=$1 AND tenant_id=$2",
                    from_session, row["tenant_id"])
                await conn.execute(
                    """UPDATE handoffs SET assigned_session_id=$2,
                           assigned_agent_name=$3, assigned_user_id=$4, assigned_at=NOW() WHERE id=$1""",
                    handoff_id, to_session, target["display_name"], target["user_id"],
                )
                await self.add_handoff_event(
                    handoff_id, (operator["display_name"] if operator else None) or row["assigned_agent_name"] or "客服",
                    "reassign", f"轉給 {target['display_name']}", conn=conn,
                    actor_user_id=(operator["user_id"] if operator else None) or row["assigned_user_id"])
                return "REASSIGNED"

    async def online_agents(self, tenant_ids: list[int]) -> list[dict]:
        """在線同事清單（刀 C）：TTL 過濾、限指定品牌。"""
        if not tenant_ids:
            return []
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT p.session_id, p.tenant_id, p.display_name, p.status, t.slug
                  FROM agent_presence p JOIN tenants t ON t.id = p.tenant_id
                 WHERE p.tenant_id = ANY($1) AND p.status IN ('online','busy')
                   AND p.last_seen_at >= NOW() - ($2 * INTERVAL '1 second')
                 ORDER BY t.slug, p.display_name
                """, tenant_ids, PRESENCE_TTL_SECONDS)
        return [dict(r) for r in rows]

    async def record_urging(self, conversation_id: int, reason: str,
                            question: str = "", tenant=None) -> int:
        """顧客在已轉單狀態下又要求真人：計數＋節流通知，不建新單。

        通道端（網頁）在 handoff 狀態會提早返回、碰不到 create_handoff，
        催促次數因此永遠是 1（2026-09-03 LIVE 實測抓到）。這裡補上同一套
        語義：advisory lock 序列化、marker 進 transcript、事件流留痕、
        通知走 should_notify_escalation 的靜默/提醒/升級三態。
        回傳更新後的次數；沒有未結單就回 0。
        """
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(4207, $1)", conversation_id)
                existing = await conn.fetchrow(
                    """
                    SELECT h.id, h.escalation_count, h.created_at, h.transcript,
                           COALESCE(h.last_escalated_at, h.created_at) AS last_at
                      FROM handoffs h
                     WHERE h.conversation_id = $1 AND h.resolved_at IS NULL
                     ORDER BY h.created_at DESC LIMIT 1
                    """, conversation_id)
                if existing is None:
                    return 0
                count = existing["escalation_count"] + 1
                now = datetime.now(timezone.utc)
                marker = (f"\n\n【顧客再次要求轉真人（第 {count} 次）】\n"
                          f"{reason}：{question[:200]}")
                await conn.execute(
                    """UPDATE handoffs SET escalation_count = $2,
                           last_escalated_at = NOW(), transcript = transcript || $3
                     WHERE id = $1""",
                    existing["id"], count, marker)
                await self.add_handoff_event(
                    existing["id"], "customer", "escalate",
                    f"第 {count} 次要求（{reason}）", conn=conn)
        minutes = (now - existing["last_at"]).total_seconds() / 60.0
        hours = (now - existing["created_at"]).total_seconds() / 3600.0
        notify, label = should_notify_escalation(
            count=count, minutes_since_last=minutes, hours_since_created=hours)
        logger.info("網頁顧客再催 handoff=%s count=%s notify=%s(%s)",
                    existing["id"], count, notify, label)
        if notify:
            prefix = "【升級】等待逾 4 小時仍被催促" if label == "urgent" else "顧客又催了"
            asyncio.create_task(_notify_safely(
                tenant, f"{prefix}（第 {count} 次要求，工單 #{existing['id']}）",
                question, existing["transcript"] or ""))
        return count

    async def get_handoff_assignment(self, conversation_id: int) -> dict:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT assigned_agent_name FROM handoffs
                    WHERE conversation_id=$1 AND resolved_at IS NULL
                    ORDER BY created_at DESC LIMIT 1""", conversation_id,
            )
        return {"state": "assigned", "agent_name": row["assigned_agent_name"]} \
            if row and row["assigned_agent_name"] else {"state": "waiting", "agent_name": ""}

    async def agent_owns_handoff(self, handoff_id: int, session_id: UUID) -> bool:
        async with self._pool.acquire() as conn:
            return bool(await conn.fetchval(
                """SELECT EXISTS(SELECT 1 FROM handoffs
                    WHERE id=$1 AND resolved_at IS NULL AND assigned_session_id=$2)""",
                handoff_id, session_id,
            ))

    async def get_or_create_conversation(
        self, tenant_id: int, channel: str, external_user_id: str,
        channel_account_id: int = 0,
    ) -> dict:
        """同一個使用者在不同品牌下是兩段獨立對話，脈絡不可互通。

        channel_account_id：LINE 進線要帶上事件所屬的官方帳號 id（E2，2026-09-11）——
        這裡順手確保會員存在，帶 0 會另開一列 acct=0 的會員，跟 webhook 事件寫的那列拆開。
        web 沒有帳號座標，維持 0。"""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO conversations (tenant_id, channel, external_user_id)
                VALUES ($1, $2, $3)
                ON CONFLICT (tenant_id, channel, external_user_id) DO UPDATE
                    SET updated_at = NOW()
                RETURNING id, tenant_id, channel, external_user_id, preferred_lang, status
                """,
                tenant_id, channel, external_user_id,
            )
        # 這裡只確保「這個人是會員、剛剛有互動」，不記事件。
        # Codex 2026-09-04 審查抓到：這個函式是「拿 conversation」的工具，
        # 不是「一則顧客訊息」的語義入口——web 的 quick 路徑會先問一次、
        # miss 之後完整流程再問一次，把記事件掛在這裡會一則訊息記成兩筆。
        # 會員存在與否是冪等的，所以放這裡安全；事件由各通道在真正的
        # 語義位置記（LINE webhook 的 message 事件、web 的使用者訊息落庫）。
        # 沒帶帳號座標時由 members.ensure_member 依啟用中的 LINE 帳號補上（見 members.account_id_for）。
        await members.ensure_member(
            self._pool, tenant_id=tenant_id, channel=channel,
            external_user_id=external_user_id, channel_account_id=channel_account_id)
        return dict(row)

    async def set_lang(self, conversation_id: int, lang: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE conversations SET preferred_lang = $2, updated_at = NOW() WHERE id = $1",
                conversation_id, lang,
            )

    async def set_status(self, conversation_id: int, status: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE conversations SET status = $2, updated_at = NOW() WHERE id = $1",
                conversation_id, status,
            )

    async def get_handoff_flow(self, conversation_id: int) -> dict | None:
        async with self._pool.acquire() as conn:
            content = await conn.fetchval(
                "SELECT content FROM messages WHERE conversation_id = $1 "
                "AND role = 'system' AND content LIKE 'handoff_flow:%' "
                "ORDER BY id DESC LIMIT 1", conversation_id,
            )
        if not content:
            return None
        try:
            state = json.loads(content.removeprefix("handoff_flow:"))
            return None if state.get("step") == "idle" else state
        except (TypeError, ValueError):
            return None

    async def set_handoff_flow(self, conversation_id: int, state: dict) -> None:
        # 進行中狀態必須帶 started_at（TTL 起點）。offer() 會寫；等待人工等
        # 直接組 dict 的路徑可能沒寫——這裡補上，已有則不動，不重算時鐘。
        from .handoff_flow import with_started_at
        state = with_started_at(state)
        await self.save_message(
            conversation_id, "system",
            "handoff_flow:" + json.dumps(state, ensure_ascii=False),
        )

    async def find_abandoned_offer_flows(self, not_before, not_after) -> list[dict]:
        """找『被勸轉真人後放棄』的對話：每個對話**真正最新**的 handoff_flow 列若是
        非終結步驟、且該列落在 [not_before, not_after) 這個近窗，就是候選。

        why 取「真正最新那一列再過濾窗」而不是「窗內最新」：顧客若在過期後又回來，
        通道層會補寫一列 idle——那列可能落在窗外（比 not_after 新）。若只看窗內最新，
        會漏看那列 idle、把早已清掉的 offer 當成還在放棄而重複建單。先取每個對話真正
        最新的一列，再要求它落在窗內，兩個問題一起解決。

        窗的上界 not_after=now−TTL（只抓已過期）、下界 not_before=now−TTL−grace
        （不回溯遠古歷史，避免首跑把幾週前的舊狀態一次全補單）。
        c.status<>'handoff' 先擋掉已有工單者；step 是否非終結由呼叫端再以 is_expired 複判。
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT latest.conversation_id, latest.content, latest.preferred_lang
                  FROM (
                    SELECT DISTINCT ON (m.conversation_id)
                           m.conversation_id, m.content, m.created_at, c.preferred_lang
                      FROM messages m
                      JOIN conversations c ON c.id = m.conversation_id
                     WHERE m.role = 'system'
                       AND m.content LIKE 'handoff_flow:%'
                       AND c.status <> 'handoff'
                     ORDER BY m.conversation_id, m.id DESC
                  ) latest
                 WHERE latest.created_at >= $1 AND latest.created_at < $2
                """,
                not_before, not_after,
            )
        out: list[dict] = []
        for r in rows:
            try:
                state = json.loads(r["content"].removeprefix("handoff_flow:"))
            except (TypeError, ValueError):
                continue
            if state.get("step") in (None, "idle", "complete"):
                continue
            out.append({"conversation_id": r["conversation_id"],
                        "state": state, "lang": r["preferred_lang"]})
        return out

    # 表單多輪收答的狀態，存法與 handoff_flow 完全相同（同一張 messages 表的 system 列、
    # 換一個前綴）。兩種流程各自一列，互不覆蓋：客服留言進行中收到表單按鈕、或反過來，
    # 由通道層決定誰讓誰，這裡只負責存與取。到期（form_flow.is_expired）也由通道層判，
    # 因為清掉時要順手記事件，而 store 不該知道事件長什麼樣。
    async def get_form_flow(self, conversation_id: int) -> dict | None:
        async with self._pool.acquire() as conn:
            content = await conn.fetchval(
                "SELECT content FROM messages WHERE conversation_id = $1 "
                "AND role = 'system' AND content LIKE 'form_flow:%' "
                "ORDER BY id DESC LIMIT 1", conversation_id,
            )
        if not content:
            return None
        try:
            state = json.loads(content.removeprefix("form_flow:"))
            return None if state.get("step") != "answering" else state
        except (TypeError, ValueError, AttributeError):
            return None

    async def set_form_flow(self, conversation_id: int, state: dict) -> None:
        await self.save_message(
            conversation_id, "system",
            "form_flow:" + json.dumps(state, ensure_ascii=False),
        )

    async def get_conversation_identity(self, conversation_id: int):
        """對話的身分三元組（tenant_id, channel, external_user_id）。"""
        async with self._pool.acquire() as conn:
            return await conn.fetchrow(
                "SELECT tenant_id, channel, external_user_id FROM conversations WHERE id = $1",
                conversation_id)

    async def append_handoff_contact(self, conversation_id: int, contact: str) -> bool:
        """把離線聯絡資料附加到最新未結案工單，讓後台可直接看到。"""
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE handoffs
                   SET transcript = transcript || E'\n\n【顧客留下資訊】\n' || $2
                 WHERE id = (
                    SELECT id FROM handoffs
                     WHERE conversation_id = $1 AND resolved_at IS NULL
                     ORDER BY created_at DESC LIMIT 1
                 )
                """,
                conversation_id, contact,
            )
        if result == "UPDATE 1":
            # 順手把驗證過的電話／email 掛到顧客個資（customer_profiles），
            # 顧客欄就看得到、客服不用翻對話找號碼。失敗只記 log 不擋留資。
            try:
                from . import customer_profiles
                conv = await self.get_conversation_identity(conversation_id)
                if conv:
                    await customer_profiles.save_contact(
                        self._pool, conv["tenant_id"], conv["channel"],
                        conv["external_user_id"], contact)
            except Exception:
                logger.exception("聯絡方式掛檔失敗（工單本身已寫入）")
        return result == "UPDATE 1"

    async def resolve_handoff_and_resume_bot(self, handoff_id: int,
                                             resolution_status: str = "solved",
                                             actor: str = "system",
                                             actor_user_id: int | None = None) -> str:
        """原子地結案；最後一張未結工單完成後才把對話交回 AI。

        刀 B：結案要記「怎麼結的」（resolution_status）與「誰結的」（事件流）。"""
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT h.conversation_id, h.resolved_at
                      FROM handoffs h
                      JOIN conversations cv ON cv.id = h.conversation_id
                     WHERE h.id = $1
                       FOR UPDATE OF cv
                    """,
                    handoff_id,
                )
                if row is None:
                    return "not_found"
                if row["resolved_at"] is not None:
                    return "already_resolved"
                conv_id = row["conversation_id"]
                await conn.execute(
                    "UPDATE handoffs SET resolved_at = NOW(), resolution_status = $2"
                    " WHERE id = $1 AND resolved_at IS NULL",
                    handoff_id, resolution_status,
                )
                await self.add_handoff_event(
                    handoff_id, actor, "resolve", resolution_status, conn=conn,
                    actor_user_id=actor_user_id)
                still_open = await conn.fetchval(
                    "SELECT count(*) FROM handoffs WHERE conversation_id = $1 AND resolved_at IS NULL",
                    conv_id,
                )
                if still_open:
                    return "handoff_remaining"
                await conn.execute(
                    "UPDATE conversations SET status = 'bot', updated_at = NOW() "
                    "WHERE id = $1 AND status = 'handoff'",
                    conv_id,
                )
                return "resumed_bot"

    async def get_history(self, conversation_id: int, limit: int = 10) -> list[dict]:
        """回傳給模型看的對話紀錄（時間正序）。"""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT role, content FROM messages
                WHERE conversation_id = $1 AND role IN ('user', 'assistant')
                ORDER BY created_at DESC
                LIMIT $2
                """,
                conversation_id, limit,
            )
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    async def record_decision_turn(self, conversation_id: int, *, model_used: str | None, handoff: bool = False,
                                   message: str | None = None, history: list[dict] | None = None):
        """關卡 3 決策狀態（app/decision_state.py）的唯一入口：一輪＝一則已落地的 assistant 回覆。

        save_message(role='assistant') 自動呼叫（步驟 2a）；message／history 不給就在交易內從對話撈。"""
        from . import decision_state
        return await decision_state.record_turn(
            self._pool, conversation_id, route=decision_state.route_label(model_used, handoff),
            message=message, history=history)

    async def refresh_conversation_memory(self, conversation_id: int) -> None:
        """用既有 system messages 保存摘要與顧客卡，不改 schema。

        這支是**顧客的路徑**：line_channel 每收一則訊息就 await 它一次。
        所以這裡一律只做關鍵詞比對，不呼叫任何模型——本機 Qwen 一次 5～8 秒，
        擺進來等於每位顧客每句話都多等那麼久。模型判定在背景補寫（見下一支）。
        """
        history = await self.get_history(conversation_id, limit=60)
        if not history:
            return
        async with self._pool.acquire() as conn:
            visit_row = await conn.fetchrow(
                """
                SELECT (SELECT max(created_at) FROM messages
                         WHERE conversation_id = $1 AND role = 'user') AS last_user_at,
                       EXISTS(SELECT 1 FROM handoffs
                         WHERE conversation_id = $1) AS had_handoff
                """,
                conversation_id,
            )
            last_visit = ""
            if visit_row and visit_row["last_user_at"]:
                stamp = visit_row["last_user_at"]
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                last_visit = stamp.astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M")
            tenant_row = await conn.fetchrow(
                """
                SELECT t.id, t.slug, t.name, t.settings
                  FROM conversations c
                  JOIN tenants t ON t.id = c.tenant_id
                 WHERE c.id = $1
                """,
                conversation_id,
            )
            # 品牌要在算卡之前拿到：判定用哪一份詞表是照品牌分的，
            # 拿不到品牌就只用通用電商詞，不會靜默沿用別人的。
            card = _infer_customer_card(
                history, last_visit=last_visit,
                had_handoff=bool(visit_row and visit_row["had_handoff"]),
                tenant_slug=(tenant_row["slug"] if tenant_row else ""),
            )
            tenant = None
            if tenant_row:
                tenant = type("TenantMemoryContext", (), {
                    "slug": tenant_row["slug"],
                    "name": tenant_row["name"],
                    "settings": tenant_row["settings"] or {},
                })()
            summary = _summarize_conversation(history, tenant)
            await conn.execute(
                """
                INSERT INTO messages (conversation_id, role, content, model_used)
                VALUES ($1, 'system', $2, 'memory-card'),
                       ($1, 'system', $3, 'memory-summary')
                """,
                conversation_id,
                CUSTOMER_CARD_PREFIX + card,
                SUMMARY_PREFIX + summary,
            )
        # 開關先看：關著的時候連冷卻計時都不要動，否則之後一開，
        # 每場對話都要再等一個冷卻期才會補到第一張卡。
        if (settings.qwen_customer_card_enabled and tenant_row
                and _card_refine_due(conversation_id)):
            # 背景補寫，不 await：顧客這一輪的回覆不等模型。
            # 失敗只是這次沒補到卡，下一則訊息還會再排一次。
            _track_card_refine(asyncio.create_task(
                self.refine_customer_card_with_qwen(conversation_id)))

    async def refine_customer_card_with_qwen(self, conversation_id: int) -> bool:
        """用本機 Qwen 重判身份與主題，判得出來就補寫一張新卡。回傳有沒有補寫。

        為什麼是「補寫一張」而不是「改掉那一張」：卡本來就是每次重算就 INSERT
        一筆新的，會員頁取 id 最大的那張（`admin_members._LATEST_CARD_SQL`）。
        沿用這個既有形狀，這條路徑就不必改 schema、不必改會員頁，
        關掉功能時歷史卡片也照樣讀得到。

        **模型跑的時候不佔資料庫連線。** 這一版原本抄 ticket_summary 的
        `pg_try_advisory_lock`，鎖與模型呼叫共用同一條連線、跑多久鎖多久。
        自己複查時發現那在這裡會出事：連線池 max_size=10（`main.lifespan`），
        而這條路徑實測要 2～15 秒（長對話 14.6 秒）。十場對話同時補卡就會把
        連線池佔滿，顧客的訊息開始排隊——為了背景的加分項拖垮前台，
        方向完全反了。ticket_summary 沒踩到是因為它不走記帳；
        這裡走，記帳自己還要再借連線，佔著一條等另一條就是死鎖的形狀。

        所以改成三段：借連線讀素材 → **還掉連線** → 跑模型 → 再借連線寫。
        代價是失去了資料庫層的互斥，改用程序內的 in-flight 集合擋重複。
        多個 worker 各擋各的，最壞情況是同一場對話多寫一張卡——
        卡本來就是多筆取最新，多一張不會錯，只是多花一次推論。

        已知取捨：顧客連續講話時，同步那一步會再寫一張純正則的卡，
        於是冷卻期內會員頁短暫顯示保守版本。可接受——它不會是錯的，只是比較少；
        真正不能接受的是讓顧客等模型。
        """
        if not settings.qwen_customer_card_enabled:
            return False
        if conversation_id in _card_refine_inflight:
            return False
        _card_refine_inflight.add(conversation_id)
        try:
            async with self._pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT c.tenant_id, t.slug, t.name
                      FROM conversations c
                      JOIN tenants t ON t.id = c.tenant_id
                     WHERE c.id = $1
                    """,
                    conversation_id,
                )
                if row is None:
                    return False
                visit_row = await conn.fetchrow(
                    """
                    SELECT (SELECT max(created_at) FROM messages
                             WHERE conversation_id = $1 AND role = 'user') AS last_user_at,
                           EXISTS(SELECT 1 FROM handoffs
                             WHERE conversation_id = $1) AS had_handoff
                    """,
                    conversation_id,
                )
            history = await self.get_history(conversation_id, limit=60)
            if not history:
                return False

            # 這一段沒有握著任何連線。
            labels = await customer_card.classify(
                history, tenant_slug=row["slug"], tenant_name=row["name"],
                usage_context=UsageContext(
                    pool=self._pool, tenant_id=row["tenant_id"],
                    request_id=uuid4(), conversation_id=conversation_id,
                    subject_kind="customer_chat"),
            )
            if labels.is_empty():
                # 判不出來就不補寫：留著同步那張，別把「模型沒話說」
                # 寫成一張更空的卡蓋過去。
                logger.info("顧客卡 Qwen 判定沒有結果 conv=%s reasons=%s",
                            conversation_id, labels.reasons)
                return False

            last_visit = ""
            if visit_row and visit_row["last_user_at"]:
                stamp = visit_row["last_user_at"]
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                last_visit = stamp.astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M")
            card = _infer_customer_card(
                history, last_visit=last_visit,
                had_handoff=bool(visit_row and visit_row["had_handoff"]),
                tenant_slug=row["slug"], labels=labels,
            )
            async with self._pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO messages (conversation_id, role, content, model_used)
                    VALUES ($1, 'system', $2, 'memory-card')
                    """,
                    conversation_id, CUSTOMER_CARD_PREFIX + card,
                )
            return True
        except Exception:
            logger.exception("顧客卡 Qwen 補寫失敗 conv=%s（同步那張還在，不影響顧客）",
                             conversation_id)
            return False
        finally:
            _card_refine_inflight.discard(conversation_id)

    async def get_context_history(self, conversation_id: int, limit: int = 12) -> list[dict]:
        """回傳：顧客卡 + 摘要 + 最近 N 則對話。"""
        recent = await self.get_history(conversation_id, limit=limit)
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT content FROM messages
                WHERE conversation_id = $1 AND role = 'system'
                  AND (content LIKE $2 OR content LIKE $3)
                ORDER BY id DESC
                LIMIT 2
                """,
                conversation_id,
                CUSTOMER_CARD_PREFIX + "%",
                SUMMARY_PREFIX + "%",
            )
        memory = []
        for r in reversed(rows):
            content = r["content"]
            if content.startswith(CUSTOMER_CARD_PREFIX):
                memory.append({"role": "system", "content": content.removeprefix(CUSTOMER_CARD_PREFIX)})
            elif content.startswith(SUMMARY_PREFIX):
                memory.append({"role": "system", "content": content.removeprefix(SUMMARY_PREFIX)})
        return memory + recent

    async def count_recent_low_score(self, conversation_id: int, threshold: float) -> int:
        """算出最近連續幾輪檢索分數過低——用來判斷客戶是不是在鬼打牆。"""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT top_score FROM messages
                WHERE conversation_id = $1 AND role = 'assistant'
                ORDER BY created_at DESC LIMIT 5
                """,
                conversation_id,
            )
        streak = 0
        for r in rows:
            score = r["top_score"]
            if score is not None and score < threshold:
                streak += 1
            else:
                break
        return streak

    async def count_recent_casual_replies(self, conversation_id: int) -> int:
        """算出最近連續幾輪客服在陪聊。

        這和 low_score 不同：low_score 是「檢索不準」，casual 是「我們選擇陪聊」。
        用 model_used 判斷可避免改資料庫 schema，也能讓 LINE、網頁與 quick path
        共用同一個兩輪保護規則。
        """
        casual_models = {
            "smalltalk", "playful-local", "chitchat", "flash", "handoff-chitchat",
        }
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT model_used FROM messages
                WHERE conversation_id = $1 AND role = 'assistant'
                ORDER BY created_at DESC LIMIT 5
                """,
                conversation_id,
            )
        streak = 0
        for r in rows:
            if r["model_used"] in casual_models:
                streak += 1
            else:
                break
        return streak

    @staticmethod
    async def _insert_message(conn, conversation_id: int, role: str, content: str, meta: dict) -> None:
        await conn.execute(
            """
            INSERT INTO messages
                (conversation_id, role, content, top_score, cited_chunk_ids,
                 model_used, handoff_reason, latency_ms)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            """,
            conversation_id, role, content,
            meta.get("top_score"),
            meta.get("cited_chunk_ids"),
            meta.get("model_used"),
            meta.get("handoff_reason"),
            meta.get("latency_ms"),
        )

    async def save_message(
        self, conversation_id: int, role: str, content: str, **meta
    ) -> None:
        from . import decision_state
        async with self._pool.acquire() as conn:
            if role != "assistant":
                await self._insert_message(conn, conversation_id, role, content, meta)
            else:
                # 「機器人／客服回了一句」的語義位置就在這裡（關卡 3 決策狀態，步驟 2a）。
                # 兩個通道共有 30 個存 assistant 回覆的出口（選單、表單、抽獎、留言流程、等待通知…），
                # 逐點接會漏輪（Codex 2026-09-14 D3 r1）；接在這裡，一則已落地的回覆＝一輪，一個都不漏。
                # 先取這條對話的鎖、再存回覆、再推進狀態，三件事同一交易（Codex 2a：回覆與狀態分兩個交易時，
                # A 先存、B 後存、B 先取到鎖，最後的狀態會指向較舊的 A）。
                # 狀態那一段包在 savepoint 裡自己吞例外：狀態寫不進去，回覆照樣落地。
                async with conn.transaction():
                    await decision_state.lock(conn, conversation_id)
                    await self._insert_message(conn, conversation_id, role, content, meta)
                    await decision_state.record_turn_locked(
                        conn, conversation_id,
                        route=decision_state.route_label(meta.get("model_used"), bool(meta.get("handoff_reason"))))
        if role == "user":
            # 「顧客說了一句話」的語義位置就在這裡。web_channel 有四個地方存
            # 使用者訊息，逐點加會漏掉一個；LINE 走 webhook 層記（那裡才涵蓋
            # 貼圖、影片等不會走到這裡的型別），所以下游 SQL 排除 line。
            await members.record_message_from_conversation(self._pool, conversation_id)

    async def save_human_reply(self, conversation_id: int, content: str) -> None:
        """留存人工客服回覆，讓 LINE 與網站共用同一份對話紀錄。"""
        await self.save_message(
            conversation_id, "assistant", content, model_used="human-agent"
        )

    async def create_handoff(
        self, conversation_id: int, reason: str, lang: str, tenant=None,
        send_notification: bool = True,
    ) -> None:
        """建立轉真人工單，並把完整對話脈絡一起帶上——不要讓客戶重講一遍。

        建檔後寄出 Email 通知。寄信失敗不會讓這個函式失敗——
        客戶已經拿到回覆了，通知是我們內部的事。

        `send_notification=False`：只建單、不個別寄信。給背景『被勸轉後放棄』掃描用
        （handoff_abandon）——那類一天可能十幾張，個別寄信會灌爆客服信箱；工作台就是
        客服作業處，放棄單在那裡看得到即可。人工/顧客觸發的正常轉真人仍預設寄信。
        """
        history = await self.get_history(conversation_id, limit=30)
        transcript = "\n".join(
            f"{'客戶' if m['role'] == 'user' else '機器人'}：{m['content']}" for m in history
        )
        question = next(
            (m["content"] for m in reversed(history) if m["role"] == "user"), ""
        )
        async with self._pool.acquire() as conn:
            # 去重（刀 A）：同一顧客（tenant×channel×external_user_id）已有未結單，
            # 就不再開新單——2026-09-03 實查有人一天按出 3 張。
            # 鍵刻意含 tenant_id：團隊 裁示品牌牆絕對，跨品牌永遠是不同客戶。
            #
            # Codex 審查（Critical）修正：SELECT 再 INSERT 之間有併發窗——
            # 同一位顧客連點兩下就可能各插一張。conversations 對身份是 1:1
            # （唯一鍵），所以在交易內對 conversation_id 上 advisory lock，
            # 同一顧客的建單/催促徹底序列化；不同顧客各拿各的鎖不互擋。
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(4207, $1)", conversation_id)
                existing = await conn.fetchrow(
                    """
                    SELECT h.id, h.escalation_count, h.created_at,
                           COALESCE(h.last_escalated_at, h.created_at) AS last_at
                      FROM handoffs h
                      JOIN conversations c ON c.id = h.conversation_id
                      JOIN conversations me ON me.id = $1
                     WHERE h.resolved_at IS NULL
                       AND c.tenant_id = me.tenant_id
                       AND c.channel = me.channel
                       AND c.external_user_id = me.external_user_id
                     ORDER BY h.created_at DESC LIMIT 1
                    """,
                    conversation_id,
                )
                if existing:
                    count = existing["escalation_count"] + 1
                    now = datetime.now(timezone.utc)
                    marker = (f"\n\n【顧客再次要求轉真人（第 {count} 次）】\n"
                              f"{reason}：{question[:200]}")
                    # UPDATE 也重驗一次身份（Codex Minor）：id 雖來自上面的
                    # joined SELECT，但租戶防線不該只活在一條查詢的記憶裡。
                    await conn.execute(
                        """
                        UPDATE handoffs h
                           SET escalation_count = $2, last_escalated_at = NOW(),
                               transcript = h.transcript || $3
                          FROM conversations c, conversations me
                         WHERE h.id = $1 AND c.id = h.conversation_id AND me.id = $4
                           AND c.tenant_id = me.tenant_id AND c.channel = me.channel
                           AND c.external_user_id = me.external_user_id
                        """,
                        existing["id"], count, marker, conversation_id,
                    )
                    await self.add_handoff_event(
                        existing["id"], "customer", "escalate",
                        f"第 {count} 次要求（{reason}）", conn=conn)
                else:
                    new_id = await conn.fetchval(
                        """
                        INSERT INTO handoffs (conversation_id, reason, transcript, lang)
                        VALUES ($1, $2, $3, $4) RETURNING id
                        """,
                        conversation_id, reason, transcript, lang,
                    )
                    await self.add_handoff_event(
                        new_id, "system", "created", reason, conn=conn)
        # 收尾工作（set_status／通知）一律在放掉連線之後做——
        # set_status 會再借一條 pool 連線；在持鎖持連線時借第二條，
        # 十個併發請求就會互相等成一鍋（實測 300 秒掛死）。
        if existing:
            await self.set_status(conversation_id, "handoff")
            minutes = (now - existing["last_at"]).total_seconds() / 60.0
            hours = (now - existing["created_at"]).total_seconds() / 3600.0
            notify, label = should_notify_escalation(
                count=count, minutes_since_last=minutes, hours_since_created=hours)
            logger.info("顧客再催轉真人 handoff=%s count=%s notify=%s(%s)",
                        existing["id"], count, notify, label)
            if notify and send_notification:
                prefix = "【升級】等待逾 4 小時仍被催促" if label == "urgent" else "顧客又催了"
                asyncio.create_task(_notify_safely(
                    tenant, f"{prefix}（第 {count} 次要求，工單 #{existing['id']}）",
                    question, transcript))
            return
        await self.set_status(conversation_id, "handoff")
        logger.info("已建立轉真人工單 conversation=%s reason=%s", conversation_id, reason)

        # 寄信丟背景，不要讓客戶等 SMTP。
        # 【實測 2026-08-14】同步寄信讓每次轉真人多花 4-6 秒——
        # 客戶盯著畫面等的，是我們在寄信給自己人。
        # 通知晚幾秒到對客服沒差，對客戶的體感差很多。
        if send_notification:
            asyncio.create_task(
                _notify_safely(tenant, reason, question, transcript)
            )
