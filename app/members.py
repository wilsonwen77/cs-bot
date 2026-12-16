"""會員檔案與事件流的存取層。

這一層刻意只做「記下來」，不做任何業務判斷：
沒有標籤規則、沒有分眾、沒有旅程觸發。理由寫在 sql/022-member-core.sql 的
開頭——事件沒記就永遠沒了，而規則可以事後補算並回溯套用。

兩個動作刻意分開（Codex 2026-09-04 審查 Major 1）：
    ensure_member()  「這個人存在、剛剛有互動」——冪等，可以被呼叫很多次
    record_event()   「這個人做了一件事」——每呼叫一次就多一筆事件

分開的理由：`get_or_create_conversation` 之類的工具函式在一次顧客訊息裡
可能被呼叫兩三次（web 的 quick 路徑先問一次、miss 之後完整流程再問一次），
把「記事件」掛在那裡會一則訊息記成兩筆。會員存在與否是冪等的，事件不是。

姓名、頭像、電話、Email 也在 members（2026-09-04 團隊 採納 Codex 建議後改）。
第一版刻意把它們留在 customer_profiles 以迴避雙寫，但迴避的代價是「一個顧客
被拆成兩張表各存一半」，而分眾正是要同時看身分與生命週期的查詢。
現在 members 是唯一主表；`app/customer_profiles.py` 的函式對外介面不變、
內部改讀寫 members，所以 admin.py 不需要知道這件事。
customer_profiles 資料表保留不動，作為可回滾的歷史紀錄（sql/023）。
"""
from __future__ import annotations

import json
from contextvars import ContextVar
import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# 目前接上的事件型別。刻意不做成 enum（見 migration 註解），
# 但列在這裡讓呼叫端有個對照，也讓測試能檢查沒有打錯字。
FOLLOW = "follow"
UNFOLLOW = "unfollow"
MESSAGE = "message"
# 我們主動去敲門。與 MESSAGE 分開的理由不只是分類整齊：疲勞控制要算的是
# 「我們打擾了他幾次」，顧客自己來講話不算打擾。兩者混在一起會讓愛聊天的
# 顧客反而收不到通知，而那正好是最該通知的一群人。
PUSH = "push"
# 顧客點了圖文選單或卡片按鈕。這是規格 §4 十一條自動貼標條件裡最好用的一條——
# 「點過某個選單」直接就是興趣訊號，而且走 postback 完全不花訊息費。
MENU_CLICK = "menu_click"
# 填了表單（問卷／投票／報名／預約）。
FORM_SUBMIT = "form_submit"
# 點了我們發出去的短網址。成效漏斗的「點擊」那一格。
LINK_CLICK = "link_click"

KNOWN_EVENTS = (FOLLOW, UNFOLLOW, MESSAGE, PUSH, MENU_CLICK, FORM_SUBMIT, LINK_CLICK)

# 這些事件是「我們主動接觸顧客」，疲勞控制只該看這一組。
OUTBOUND_EVENTS = (PUSH,)

_UPSERT_MEMBER = """
    INSERT INTO members (tenant_id, channel, channel_account_id, external_user_id,
                         join_source, last_seen_at)
    VALUES ($1, $2, $5, $3, $4, NOW())
    ON CONFLICT (tenant_id, channel, channel_account_id, external_user_id) DO UPDATE SET
        -- 來源只記第一次：一個人是從哪個入口進來的，那是歷史事實，
        -- 後來他點過什麼別的 QR 都不會改變「他當初怎麼來的」。
        join_source  = COALESCE(members.join_source, EXCLUDED.join_source),
        last_seen_at = NOW(),
        updated_at   = NOW()
    RETURNING id
"""

# E2（2026-09-11）：舊資料裡只有 acct=0 那一列的會員，顧客下次從 LINE 進來時就地接管到事件的帳號，
# 不另開一列。證據就是這一則事件本身——LINE 剛從這個官方帳號送來這個 userId 的事件。
# 所以只在 CURRENT_LINE_EVENT 正好是這個人（驗簽過的 webhook 請求裡）才做；群發、旅程、後台頁面
# 補出來的「啟用帳號」不是證據，不接管（Codex r5 F1）。
# 只在「這個帳號還沒有他的列」時做，id 不變、關聯不動；有真實帳號列時不碰（那是合併腳本的事）。
_ADOPT_LEGACY_ROW = """
    UPDATE members SET channel_account_id = $4, updated_at = NOW()
     WHERE tenant_id = $1 AND channel = $2 AND external_user_id = $3 AND channel_account_id = 0 AND $4 <> 0
       AND NOT EXISTS (SELECT 1 FROM members k WHERE k.tenant_id = $1 AND k.channel = $2
                          AND k.external_user_id = $3 AND k.channel_account_id = $4)
"""

# 這個人已經有的列（優先精確帳號那列）。非入站路徑（推播、旅程、後台快取）只准用既有的列，
# 不准替只有舊列的人多開一列真實帳號列——多開了，之後顧客本人進來也接管不了（Codex r5 F2）。
_FIND_MEMBER_ROW = """
    SELECT id, channel_account_id FROM members
     WHERE tenant_id = $1 AND channel = $2 AND external_user_id = $3
     ORDER BY (channel_account_id = $4) DESC, id
     LIMIT 1
"""
_TOUCH_MEMBER_ROW = """
    UPDATE members SET join_source = COALESCE(join_source, $2), last_seen_at = NOW(), updated_at = NOW()
     WHERE id = $1 RETURNING id
"""


async def _member_row_for_write(conn, tenant_id: int, channel: str, external_user_id: str,
                                source: str | None, account_id: int, *, inbound: bool, fallback: bool) -> int:
    """回這次要寫的 member id。

    inbound（驗簽過的 webhook 裡）：先接管舊列，再用精確帳號那列。
    fallback（呼叫端沒帶帳號、也不在 webhook 裡，帳號是拿「啟用帳號」補的：推播、旅程、後台）：
        只准用這個人**既有的**列（優先精確帳號那列），一列都沒有才新增——不替只有舊列的人多開一列。
    呼叫端明確帶帳號（多官方帳號的 webhook 路徑）：精確帳號語意，不同帳號各自一列（sql/026）。
    """
    if inbound:
        await conn.execute(_ADOPT_LEGACY_ROW, tenant_id, channel, external_user_id, account_id)
    existing = await conn.fetchrow(_FIND_MEMBER_ROW, tenant_id, channel, external_user_id, account_id)
    if existing is not None and (existing["channel_account_id"] == account_id or fallback):
        return await conn.fetchval(_TOUCH_MEMBER_ROW, existing["id"], source)
    return await conn.fetchval(_UPSERT_MEMBER, tenant_id, channel, external_user_id, source, account_id)


def _is_fallback(channel: str, given: int, tenant_id: int, external_user_id: str) -> bool:
    """帳號座標是「補」出來的（不是呼叫端明講、也不是這個人自己的事件）→ 只能沿用既有列，不能新開一列。

    同一則 webhook 底下對**別的** userId 寫入（Codex r6 F1）也算補出來的：帳號多半沒錯，
    但那不是他本人的證據——既不接管他的舊列，也不該替他再拆一列。"""
    ev = CURRENT_LINE_EVENT.get()
    return channel == "line" and not given and not (ev and ev[0] and ev[1] == tenant_id and ev[2] == external_user_id)


_INSERT_EVENT = """
    INSERT INTO member_events (member_id, tenant_id, channel, channel_account_id,
                               event_type, source, payload, occurred_at)
    VALUES ($1, $2, $3, $8, $4, $5, $6::jsonb, COALESCE($7, NOW()))
"""

# 封鎖旗標只接受比目前狀態更新的事件。背景任務的完成順序不保證等於
# 事件發生順序——遲到的 unfollow 不該把已經回來的人再標成封鎖。
_SET_BLOCKED = """
    UPDATE members
       SET is_blocked = $2, blocked_at = CASE WHEN $2 THEN COALESCE($3, NOW()) ELSE NULL END,
           block_state_at = COALESCE($3, NOW()), updated_at = NOW()
     WHERE id = $1 AND block_state_at <= COALESCE($3, NOW())
"""


# 這一則 LINE 事件驗簽時解析出來的身分：(官方帳號 id, 品牌 id, userId)。
# app/channels/line_channel.py 在派發每一則事件前設定；asyncio 的 Task 會繼承建立當下的 context，
# 所以同一則事件底下所有寫會員的地方（對話建立、留資、頭像、表單放棄）都拿得到，不必改函式簽名。
# 三個都要比對（Codex r6 F1）：帳號補值看 (帳號, 品牌)；接管舊列要 (帳號, 品牌, userId) 全等——
# 同一則請求的背景任務對別的 userId 寫入時，不是那個人的證據。沒設（web、排程、測試）就退回啟用帳號。
CURRENT_LINE_EVENT: ContextVar[tuple[int, int, str | None] | None] = ContextVar("current_line_event", default=None)


async def account_id_for(conn, tenant_id: int, channel: str, given: int = 0, *,
                         external_user_id: str | None = None) -> int:
    """呼叫端沒帶帳號座標時，補上這一則事件的帳號（CURRENT_LINE_EVENT 且品牌相符；
    帶了 external_user_id 就還要是這個人自己的事件——A 的事件不替 B 決定歸屬，Codex r7），
    再退回這個品牌這個通道啟用中的帳號 id（tenant_channels.id）。

    2026-09-11 E2：members 的唯一鍵含 channel_account_id（sql/026）。LINE webhook 寫真實的
    通道 id，其他路徑（對話建立、留資、頭像快取、表單放棄事件）曾寫死 0，於是同一個人兩列。
    webhook 只會經由啟用中的官方帳號進來，而 sql/040 保證一個品牌最多一個啟用中的 LINE 帳號，
    所以「啟用中的那個」就是事件所屬的那個；多帳號開放時（拆掉 040）呼叫端要明確帶事件的帳號。
    只有 line 有帳號座標；web 等其他通道沒有 tenant_channels 列，維持 0。
    """
    if given or channel != "line":
        return int(given or 0)
    ev = CURRENT_LINE_EVENT.get()
    if ev and ev[0] and ev[1] == tenant_id and (external_user_id is None or ev[2] == external_user_id):
        return int(ev[0])
    found = await conn.fetchval(
        "SELECT id FROM tenant_channels WHERE tenant_id=$1 AND kind='line' AND is_active"
        " ORDER BY id LIMIT 1", tenant_id)
    return int(found or 0)


async def ensure_member(pool, *, tenant_id: int, channel: str, external_user_id: str,
                        source: str | None = None, channel_account_id: int = 0) -> int | None:
    """確保會員存在並更新「最近互動」。冪等，可以在同一次請求裡呼叫多次。"""
    if not external_user_id or not tenant_id:
        return None
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                fallback = _is_fallback(channel, channel_account_id, tenant_id, external_user_id)
                channel_account_id = await account_id_for(conn, tenant_id, channel, channel_account_id,
                                                          external_user_id=external_user_id)
                return await _member_row_for_write(
                    conn, tenant_id, channel, external_user_id, source, channel_account_id,
                    inbound=_inbound_evidence(channel, channel_account_id, tenant_id, external_user_id), fallback=fallback)
    except Exception:
        # 這是掛在顧客訊息流程上的旁路：記不起來是我們的損失，
        # 但不該讓顧客收不到回覆。地基是否健在由日檢負責喊（見
        # scripts/daily_health_check.py 的 member_core 檢查），不靠這裡拋例外。
        logger.warning("會員 upsert 失敗 tenant=%s channel=%s", tenant_id, channel,
                       exc_info=True)
        return None


async def record_event(pool, *, tenant_id: int, channel: str, external_user_id: str,
                       event_type: str, source: str | None = None,
                       payload: dict | None = None,
                       occurred_at: datetime | None = None,
                       channel_account_id: int = 0) -> int | None:
    """記一件事，順手確保會員存在。回傳 member_id；失敗回 None。

    occurred_at 由呼叫端傳入事件的真實發生時間（LINE webhook 有 timestamp），
    而不是寫入時間——背景任務誰先寫完不代表誰先發生。
    """
    if not external_user_id or not tenant_id:
        return None
    for attempt in (1, 2):
        try:
            return await _record_event_once(pool, tenant_id=tenant_id, channel=channel, external_user_id=external_user_id,
                                            event_type=event_type, source=source, payload=payload,
                                            occurred_at=occurred_at, channel_account_id=channel_account_id)
        except _UniqueRace:
            # 接管與別條路徑的 INSERT 撞唯一鍵（Codex r5 F2）：重讀一次再寫，不把事件吞掉。
            if attempt == 2:
                logger.warning("會員事件兩次撞唯一鍵 tenant=%s channel=%s", tenant_id, channel, exc_info=True)
                return None
    return None


class _UniqueRace(Exception):
    pass


def _inbound_evidence(channel: str, channel_account_id: int, tenant_id: int, external_user_id: str) -> bool:
    """只有「驗簽過的 LINE webhook 裡、這一則事件就是這個品牌這個帳號這個 userId」才算顧客本人來了。"""
    return (channel == "line" and bool(channel_account_id)
            and CURRENT_LINE_EVENT.get() == (channel_account_id, tenant_id, external_user_id))


async def _record_event_once(pool, *, tenant_id, channel, external_user_id, event_type, source, payload,
                             occurred_at, channel_account_id) -> int | None:
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                fallback = _is_fallback(channel, channel_account_id, tenant_id, external_user_id)
                channel_account_id = await account_id_for(conn, tenant_id, channel, channel_account_id,
                                                          external_user_id=external_user_id)
                member_id = await _member_row_for_write(
                    conn, tenant_id, channel, external_user_id, source, channel_account_id,
                    inbound=_inbound_evidence(channel, channel_account_id, tenant_id, external_user_id), fallback=fallback)
                await conn.execute(
                    _INSERT_EVENT, member_id, tenant_id, channel, event_type,
                    source, json.dumps(payload or {}, ensure_ascii=False), occurred_at,
                    channel_account_id)
                if event_type == UNFOLLOW:
                    # 封鎖是瞬間事件，且是疲勞控制唯一的真實訊號——
                    # 事件留著當歷史，旗標留著給分眾用，兩個都要。
                    await conn.execute(_SET_BLOCKED, member_id, True, occurred_at)
                elif event_type == FOLLOW:
                    # 重新加回來的人要把封鎖旗標解掉，否則他會被永遠排除在分眾外。
                    await conn.execute(_SET_BLOCKED, member_id, False, occurred_at)
        return member_id
    except Exception as exc:
        if type(exc).__name__ == "UniqueViolationError":
            # 接管的 NOT EXISTS 沒看到別條路徑尚未提交的 INSERT，UPDATE 撞唯一鍵：交給 record_event 重試一次。
            raise _UniqueRace() from exc
        logger.warning("會員事件寫入失敗 tenant=%s channel=%s event=%s",
                       tenant_id, channel, event_type, exc_info=True)
        return None


# web 的使用者訊息落庫時記一筆 message 事件。
#
# 為什麼用 conversation_id 反查而不是傳三個鍵：save_message 的呼叫端只有
# conversation_id，硬要它們去湊 tenant/channel/external_user_id 等於把
# 四個呼叫點都改一遍——而漏掉一個要幾週後看報表才會發現。
#
# 為什麼排除 line：LINE 在 webhook 層就記了，而且那一層涵蓋貼圖、影片等
# 不會走到 save_message 的訊息型別。兩邊都記會變成一則訊息兩筆事件。
_MESSAGE_EVENT_FROM_CONVERSATION = """
    INSERT INTO member_events (member_id, tenant_id, channel, event_type)
    SELECT m.id, m.tenant_id, m.channel, 'message'
      FROM conversations c
      JOIN members m ON m.tenant_id = c.tenant_id
                    AND m.channel = c.channel
                    AND m.external_user_id = c.external_user_id
     WHERE c.id = $1 AND c.channel <> 'line'
"""


async def record_message_from_conversation(pool, conversation_id: int) -> None:
    """顧客在非 LINE 通路說了一句話。找不到會員就什麼都不做（不是錯誤）。"""
    try:
        async with pool.acquire() as conn:
            await conn.execute(_MESSAGE_EVENT_FROM_CONVERSATION, conversation_id)
    except Exception:
        logger.warning("會員訊息事件寫入失敗 conversation=%s", conversation_id, exc_info=True)


async def get_member(pool, *, tenant_id: int, channel: str, external_user_id: str,
                     channel_account_id: int = 0) -> dict | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM members WHERE tenant_id=$1 AND channel=$2"
            " AND channel_account_id=$4 AND external_user_id=$3",
            tenant_id, channel, external_user_id, channel_account_id)
    return dict(row) if row else None


async def count_events(pool, *, member_id: int, event_type: str | None = None) -> int:
    """給測試與日檢用：這個人身上有幾筆（某型別的）事件。"""
    async with pool.acquire() as conn:
        if event_type:
            return await conn.fetchval(
                "SELECT count(*) FROM member_events WHERE member_id=$1 AND event_type=$2",
                member_id, event_type)
        return await conn.fetchval(
            "SELECT count(*) FROM member_events WHERE member_id=$1", member_id)


async def record_consent(pool, *, member_id: int, version: str,
                         when: datetime | None = None, tenant_id: int | None = None) -> bool:
    """記錄同意條款版本。回 True 表示真的寫到一列。

    獨立成一個函式而不是塞進 record_event 的參數，是因為它是合規證據：
    誰、在什麼時候、同意了哪一版——這三件事要能單獨查得出來，
    而不是埋在某個事件的 payload 裡等人去挖。

    tenant_id（2026-09-14，規格 v3 R-3／Codex 對照）：member_id 是全域流水號、猜得到；
    品牌牆要長在最靠近資料的這一句上——帶了 tenant_id 就只改「這個品牌的這一列」，
    別的品牌的 id 寫不進去（回 False）。呼叫端從資料列反查的 IDOR 牆仍是第一道；這是第二道。
    沒帶維持舊行為（既有呼叫端逐步補上）。
    """
    async with pool.acquire() as conn:
        if tenant_id is None:
            tag = await conn.execute(
                "UPDATE members SET consent_version=$2, consent_at=$3, updated_at=NOW() WHERE id=$1",
                member_id, version, when or datetime.now(timezone.utc))
        else:
            tag = await conn.execute(
                "UPDATE members SET consent_version=$2, consent_at=$3, updated_at=NOW()"
                " WHERE id=$1 AND tenant_id=$4",
                member_id, version, when or datetime.now(timezone.utc), tenant_id)
    return tag == "UPDATE 1"


# ---------------------------------------------------------------- 內部人員標記
# members.kind 的第三個值（前兩個是 NULL 與 org_partner）。零流量健檢
# （scripts/daily_health_check.py 的 CUSTOMER_STAFF_KIND）認的就是這個字，改名要兩邊一起改。
STAFF_KIND = "staff"

# 標成 staff 之前的 kind 存在 custom_fields 的這個鍵。常數而不是散落的字串：
# app/customer_profiles.save_contact 也要寫它，兩邊拼錯一個字，取消時就還原不回來。
# 鍵存在且值是 JSON null＝「原本是 NULL」；鍵不存在＝「不知道原本是什麼」——兩件事。
KIND_BEFORE_STAFF = "kind_before_staff"

STAFF_AUDIT = "MEMBER_STAFF"

# admin_audit_logs.action 的上限（app/admin_auth.audit 的 action[:80]）。
# 超過就被截斷，而截掉的正好是句尾的 rows=——所以在寫之前自己檢查。
AUDIT_ACTION_MAX = 80


def staff_audit_action(on: bool, before: list, after: list) -> str:
    """稽核那一格的文法，只有一種（設計 §3，Grok 第 2 輪定死）：

        MEMBER_STAFF:{on|off}:before=<逐列操作前>:after=<逐列操作後>:rows=N

    逐列依 member id 由小到大、逗號分隔；NULL 寫 null。`unknown` 只會出現在 OFF 的 after=
    （那一列沒有存前值，只好還原成 NULL）。太長就改寫短版，逐列明細由呼叫端寫進伺服器日誌。
    """
    word = "on" if on else "off"

    def render(values):
        return ",".join("null" if v is None else str(v) for v in values)

    action = f"{STAFF_AUDIT}:{word}:before={render(before)}:after={render(after)}:rows={len(before)}"
    if len(action) <= AUDIT_ACTION_MAX:
        return action
    return f"{STAFF_AUDIT}:{word}:rows={len(before)}:detail=log"


class StaffResult:
    """set_staff 的結果。status 只有三種：changed（真的改了）、unchanged（已經是目標狀態）、
    refused（不是這個品牌的 LINE 會員）。refused 與「查不到」同一種，理由同 _member_tenant。"""

    def __init__(self, status: str, rows: int = 0, action: str = ""):
        self.status, self.rows, self.action = status, rows, action


async def set_staff(pool, *, member_id: int, tenant_id: int, on: bool,
                    actor, path: str, ip: str) -> StaffResult:
    """把這位會員所屬的 LINE 帳號標成／取消內部人員。稽核與資料在**同一條連線、同一個交易**。

    ## 作用範圍：同品牌、同 LINE userId 的所有列

    同一個人可能在不同帳號座標下各有一列（sql/026）。健檢是「任一列 staff 就整人排除」，
    所以只標一列的話另一張卡顯示「否」；只取消一列的話畫面說已取消、健檢仍然排除。
    標與取消用同一個 WHERE，並且 FOR UPDATE 鎖住這組列——留資（save_contact）同時寫進來會排隊。

    ## 只有 LINE

    健檢只對 LINE 看 kind，網頁那一側只看 session 格式。網頁會員被標成 staff 不會有任何效果，
    而且畫面上沒有取消鈕——成了死資料。所以這裡拒絕，而不是靠畫面藏按鈕（按鈕只是畫面，
    POST 誰都能自己發）。

    ## 逐列前值

    每一列各存各的前值（KIND_BEFORE_STAFF）：原本 org_partner 的那列取消後還是 org_partner，
    原本 NULL 的那列還原成 NULL。已經是 staff 的列不重存，重複按不會把前值蓋成 staff。

    ## 稽核為什麼不呼叫 admin_auth.audit

    audit() 會自己從連線池拿另一條連線；在握著 FOR UPDATE 的連線上再拿第二條，
    連線池小的時候會卡住，而且兩條連線就不是同一個交易。這裡用同一條連線寫同一張表、同一組欄位，
    稽核寫不進去（例如帳號外鍵不存在）或資料那一句失敗，整個交易 rollback——兩者皆無。
    沒有任何一列需要改時不寫稽核，不留一筆看起來像有改過的紀錄。
    """
    async with pool.acquire() as conn:
        async with conn.transaction():
            anchor = await conn.fetchrow(
                "SELECT channel, external_user_id FROM members WHERE id = $1 AND tenant_id = $2",
                member_id, tenant_id)
            if anchor is None or anchor["channel"] != "line" or not anchor["external_user_id"]:
                return StaffResult("refused")
            rows = await conn.fetch(
                f"""SELECT id, kind, custom_fields ? '{KIND_BEFORE_STAFF}' AS has_prev,
                           custom_fields ->> '{KIND_BEFORE_STAFF}' AS prev
                      FROM members
                     WHERE tenant_id = $1 AND channel = 'line' AND external_user_id = $2
                     ORDER BY id FOR UPDATE""",
                tenant_id, anchor["external_user_id"])
            if on:
                targets = [r for r in rows if r["kind"] != STAFF_KIND]
                before = [r["kind"] for r in targets]
                after = [STAFF_KIND] * len(targets)
            else:
                targets = [r for r in rows if r["kind"] == STAFF_KIND]
                before = [r["kind"] for r in targets]
                after = [r["prev"] if r["has_prev"] else "unknown" for r in targets]
            if not targets:
                return StaffResult("unchanged")

            action = staff_audit_action(on, before, after)
            if action.endswith(":detail=log"):
                logger.info("內部人員標記明細 member_id=%s on=%s ids=%s before=%s after=%s",
                            member_id, on, [r["id"] for r in targets], before, after)
            await conn.execute(
                """INSERT INTO admin_audit_logs(user_id,username,role,action,path,status_code,ip_address)
                   VALUES($1,$2,$3,$4,$5,$6,$7)""",
                actor.user_id, actor.username, actor.role, action, path[:300], 200, ip[:80])

            ids = [r["id"] for r in targets]
            if on:
                tag = await conn.execute(
                    f"""UPDATE members
                           SET custom_fields = custom_fields
                                   || jsonb_build_object('{KIND_BEFORE_STAFF}', kind),
                               kind = '{STAFF_KIND}', updated_at = NOW()
                         WHERE id = ANY($1::bigint[]) AND tenant_id = $2""",
                    ids, tenant_id)
            else:
                tag = await conn.execute(
                    f"""UPDATE members
                           SET kind = CASE WHEN custom_fields ? '{KIND_BEFORE_STAFF}'
                                           THEN custom_fields ->> '{KIND_BEFORE_STAFF}' END,
                               custom_fields = custom_fields - '{KIND_BEFORE_STAFF}',
                               updated_at = NOW()
                         WHERE id = ANY($1::bigint[]) AND tenant_id = $2 AND kind = '{STAFF_KIND}'""",
                    ids, tenant_id)
            if tag != f"UPDATE {len(ids)}":
                # 鎖住之後列數還對不上＝有東西不在預期裡；不留半套，整個交易退回。
                raise RuntimeError(f"內部人員標記只改到 {tag}，預期 {len(ids)} 列")
    return StaffResult("changed", rows=len(ids), action=action)
