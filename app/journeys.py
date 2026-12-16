"""顧客旅程自動化 v0：時候到了自動說一句話，而且對同一個人只說一次。

前面的零件都已經在了——分眾挑得出人（segments）、訊息組得出來
（line_messages／message_compose）、送得出去（broadcast_sender）、
擋得住打擾（message_personalize.should_skip）。缺的只有**觸發**：
「加了好友三小時後關心一句」這種事，沒有人會記得按送出。

這個模組把那一層補上，但刻意只做三條旅程（sql/031-journeys.sql 開頭有理由）：

    welcome   加了好友 N 小時後，若期間沒有互動過，送一則歡迎／引導
    followup  留過聯絡方式但 N 天沒有下文
    winback   N 天沒有任何互動

------------------------------------------------------------------- 兩個前提

**1. 自動的東西要比手動的更難送出去，不是更容易。**

群發是人按下去的：按錯了當場有人知道。旅程是排程按的，沒有人看著，
所以同樣一個 bug，群發是「這一檔發錯了」，旅程是「每天發錯，發了三週」。
因此 `run_journey` 照抄 `app/broadcast_sender.py` 的三道鎖，一道都沒少：

    1. 帶 apply=True      ——不帶就只印計畫（dry-run），一則都不送
    2. 給明確的 allow_list ——空的就拒絕，不是「那就發給全部」
    3. 旅程狀態要 active   ——草稿與暫停中的旅程送不出去

用詞與資料結構也刻意跟群發那一支對齊（`allow_list`／`apply`／`push`／
report 的 planned／sent／failed／skipped／quota_used）：兩套講法會讓
之後接排程的人得先讀兩份文件，然後在其中一份上做出錯的假設。

**2. 「同一個人只跑一次」是資料庫的保證，不是這個檔案的承諾。**

sql/031 的 UNIQUE (journey_id, member_id) 才是真正擋住連發的那一條。
這裡的 `ON CONFLICT DO NOTHING` 只是讓重複排入變成安靜的無事發生，
而不是拋例外中斷整批。程式會被改，唯一鍵不會。

------------------------------------------------------ 送出當下的第二次確認

三條旅程的前提都是「這個人正在沉默」。從排入到到期中間可能隔幾小時到幾十天，
而顧客隨時可能自己來講話——那一刻前提就不成立了。所以到期要送之前會
**用錨點時間再問一次**「他在這中間有沒有互動」，有的話記成 cancelled 而不是照送。

為什麼是取消而不是照送（這是本刀最主要的取捨，寫在這裡讓之後想改的人看得到）：
    歡迎旅程回答的問題是「他加了好友卻沒有下文」。顧客自己開口的那一刻，
    這個問題已經被回答了——他不需要我們再自我介紹一次，他需要的是有人回他。
    一則罐頭歡迎壓在真人對話後面，看起來就是「沒有人在聽」，而那正是
    會被封鎖的形狀。少發一則的損失是他可能沒看到圖文選單（他自己會問，
    因為他正在講話）；多發一則的損失是被封鎖，而封鎖不可逆、顧客不會自己加回來。
    代價不對稱時就選可逆的那一邊——與 message_personalize.should_skip 同一個理由。
    但取消不是刪除：狀態記成 cancelled、原因留著，所以後台答得出
    「他為什麼沒收到歡迎訊息」；哪天要改成「照送但換一句更輕的話」，
    判斷點也還在同一個地方。
"""
from __future__ import annotations

import dataclasses
import json
import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

from . import members, message_personalize, segments, short_links

logger = logging.getLogger(__name__)

# 三條旅程。名稱同時是 sql/031 的 CHECK 值，兩邊要一致。
WELCOME = "welcome"
FOLLOWUP = "followup"
WINBACK = "winback"
KINDS = (WELCOME, FOLLOWUP, WINBACK)

# 旅程狀態
DRAFT = "draft"
ACTIVE = "active"
PAUSED = "paused"

# 排入紀錄的狀態
PENDING = "pending"
SENT = "sent"
SKIPPED = "skipped"
CANCELLED = "cancelled"
FAILED = "failed"

# 一次排入／一次送出的人數上限。與 broadcast.MAX_RECIPIENTS_PER_RUN 同樣的用意：
# 不是技術限制，是煞車。旅程沒有人看著，一個寫錯的條件如果沒有上限，
# 排程跑一輪就能把整個月的額度燒光（輕用量方案每月 200 則且不可加購，
# 見 docs/LINE-MESSAGE-QUOTA-RULES-20260904.md）。
MAX_ENROLL_PER_RUN = 500
MAX_DUE_PER_RUN = 500

# 「顧客自己做的事」。判斷「他有沒有來互動」只看這一組：
# follow／unfollow 是關係本身的變化不是互動，push 是我們去敲他的門——
# 把 push 算成互動，會讓「我們發過一則」變成「他有回應」，
# 於是喚回旅程永遠不會觸發。
INBOUND_EVENTS = (members.MESSAGE, members.MENU_CLICK,
                  members.FORM_SUBMIT, members.LINK_CLICK)

_CRITERIA_FIELDS = frozenset(f.name for f in dataclasses.fields(segments.Criteria))


class JourneyError(ValueError):
    """旅程的前置條件不成立。訊息要能讓人直接知道下一步做什麼。"""


@dataclass
class RunReport:
    """跑一次旅程的結果。dry-run 與實際送出回同一種結構——
    這樣「預演看到的」與「真的做的」是同一份資料，不會兩邊各說各話
    （沿用 broadcast_sender.SendReport）。"""

    journey_id: int
    applied: bool
    planned: int = 0
    sent: int = 0
    failed: int = 0
    skipped: int = 0
    cancelled: int = 0
    quota_used: int = 0
    details: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"journey_id": self.journey_id, "applied": self.applied,
                "planned": self.planned, "sent": self.sent, "failed": self.failed,
                "skipped": self.skipped, "cancelled": self.cancelled,
                "quota_used": self.quota_used, "details": self.details}


# --------------------------------------------------------------- 建立與狀態

async def create_journey(pool, *, tenant_id: int, slug: str, name: str, kind: str,
                         messages: list[dict], delay_hours: int = 24,
                         criteria: dict | None = None, channel_account_id: int = 0,
                         created_by: str = "") -> int:
    """建一條旅程。建立階段不碰任何顧客，也不佔額度——狀態是 draft，送不出去。

    `criteria` 是**額外**的分眾條件（segments.Criteria 的欄位子集），只能再限縮，
    不能放寬：品牌、通路、官方帳號、排除封鎖與各 kind 的基本條件由 `_kind_base`
    決定並且蓋不掉。理由見 `_criteria_for`。
    """
    if kind not in KINDS:
        raise JourneyError(
            f"沒有這種旅程：{kind!r}。目前只有 {'、'.join(KINDS)} 三條。")
    if not slug.strip():
        raise JourneyError("旅程要有代號（slug）——排程器與後台是靠它認人的。")
    if not name.strip():
        raise JourneyError("旅程要有名字——之後在清單裡要認得出是哪一條。")
    if not messages:
        raise JourneyError("沒有訊息內容可以送。")
    if delay_hours < 0:
        raise JourneyError(f"延遲時數不能是負數，收到 {delay_hours}。")
    # 先驗一次額外條件，讓打錯的欄位名當場炸掉，而不是等排程跑的時候
    # 安靜地挑到 0 個人——0 個人看起來跟「真的沒人符合」一模一樣。
    _kind_criteria(kind, tenant_id, delay_hours, channel_account_id, criteria or {})

    async with pool.acquire() as conn:
        try:
            return await conn.fetchval(
                """INSERT INTO journeys
                          (tenant_id, slug, name, kind, status, channel_account_id,
                           delay_hours, criteria, messages, created_by)
                   VALUES ($1, $2, $3, $4, 'draft', $5, $6, $7::jsonb, $8::jsonb, $9)
                   RETURNING id""",
                tenant_id, slug.strip(), name.strip(), kind, channel_account_id,
                delay_hours, json.dumps(criteria or {}, ensure_ascii=False),
                json.dumps(messages, ensure_ascii=False), created_by)
        except Exception as exc:
            # UNIQUE (tenant_id, slug) 撞到時要講人話：後台會直接把這句顯示出來。
            if "journeys_tenant_id_slug_key" in str(exc):
                raise JourneyError(
                    f"這個品牌已經有代號 {slug.strip()!r} 的旅程了。") from exc
            raise


async def activate(pool, journey_id: int) -> None:
    """開始自動送。這是這個模組唯一一個「打開水龍頭」的動作，所以刻意獨立成一步：
    建立與啟用分開，等於讓寫內容的人與按下啟用的人可以是兩次動作
    （與群發的 approve 同一個理由）。"""
    journey = await _load(pool, journey_id)
    if journey["status"] == ACTIVE:
        return                      # 冪等：重複啟用不是錯誤，也不該重設 activated_at
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE journeys SET status=$2, activated_at=COALESCE(activated_at, NOW())"
            " WHERE id=$1 AND tenant_id=$3",
            journey_id, ACTIVE, journey["tenant_id"])


async def pause(pool, journey_id: int) -> None:
    """暫停。既有的排入紀錄留著不動——暫停是「先停下來再想」，
    把 pending 全部清掉的話，重新啟用時所有人會一起到期，那是最糟的一種恢復。"""
    journey = await _load(pool, journey_id)
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE journeys SET status=$2 WHERE id=$1 AND tenant_id=$3",
            journey_id, PAUSED, journey["tenant_id"])


# ------------------------------------------------------------------- 挑人

def _kind_base(kind: str, tenant_id: int, delay_hours: int,
               channel_account_id: int) -> segments.Criteria:
    """每一條旅程的基本分眾條件。這些是 kind 的定義本身，不是可調參數。

    共通的三件事都寫死：
        tenant_id           品牌牆。旅程是自動的，跨品牌一次就是持續跨。
        channel='line'      訊息是 LINE 訊息物件、送出走 LINE push；
                            把 web 訪客排進來只會每天產生一批送不出去的紀錄。
        channel_account_id  同一個人加了同品牌兩個 OA 是兩列（sql/026），
                            不指定帳號會讓他從沒加過的帳號收到訊息。

    「N 天沒互動」為什麼同時出現在 quiet_for_days 與 due_at 兩個地方：
        quiet_for_days 決定「誰要被排進來」，due_at 決定「什麼時候送」。
        少了前者，每一個會員在加入的第一天就會被排進喚回旅程、然後躺在
        表裡三十天；那張表會變成全庫最大的一張，而且裡面九成九是不會發生的事。
    """
    quiet = max(1, delay_hours // 24) if delay_hours >= 24 else None
    common = {"tenant_id": tenant_id, "channel": "line",
              "channel_account_id": channel_account_id}
    if kind == WELCOME:
        # 加過好友的人。歡迎旅程的錨點是 follow 事件，沒有 follow 就沒有錨點。
        return segments.Criteria(**common, did_event=members.FOLLOW)
    if kind == FOLLOWUP:
        # 留過電話或 Email 的人。
        #
        # 「未成交」目前只能用「留了資料之後就沒下文」近似：訂單資料源還沒接
        # （sql/022 開頭寫得很清楚——團隊 尚未確認訂單來源，現在設計等於猜）。
        # 這裡刻意不假裝有一張 orders 表可以 JOIN；等訂單接上，改的是這一行。
        return segments.Criteria(**common, has_contact=True, quiet_for_days=quiet)
    return segments.Criteria(**common, quiet_for_days=quiet)


def _kind_criteria(kind: str, tenant_id: int, delay_hours: int,
                   channel_account_id: int, extra: dict) -> segments.Criteria:
    """基本條件 ＋ 額外條件。額外條件只能限縮，不能放寬。"""
    for key in extra:
        if key == "tenant_id":
            raise JourneyError(
                "額外條件不能指定品牌——品牌不是條件，是牆（見 app/segments 的開頭）。")
        if key not in _CRITERIA_FIELDS:
            raise JourneyError(
                f"沒有這個分眾條件：{key!r}。"
                f"可用的是 {'、'.join(sorted(_CRITERIA_FIELDS - {'tenant_id'}))}。")
    criteria = replace(_kind_base(kind, tenant_id, delay_hours, channel_account_id),
                       **extra)
    # 封鎖的人一律排除，即使額外條件想關掉它。旅程是自動的：把封鎖的人放進來，
    # 只會每天產生一批必然失敗的紀錄，而沒有人會去看那些紀錄。
    criteria = replace(criteria, exclude_blocked=True)
    criteria.validate()
    return criteria


def _criteria_for(journey: dict) -> segments.Criteria:
    raw = journey["criteria"]
    extra = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    return _kind_criteria(journey["kind"], journey["tenant_id"], journey["delay_hours"],
                          journey["channel_account_id"], extra)


# 歡迎旅程的錨點：最後一次 follow 的時間。
#
# 為什麼用 max 而不是 min：一個人可能封鎖後又加回來，那是一段新的關係，
# 該用新的起點算。（同一條旅程對同一個人仍然只跑一次——唯一鍵擋著——
# 但錨點取最新的，至少不會拿三年前的 follow 去算「他沉默了三年」。）
#
# NOT EXISTS 那一段就是「加了之後有沒有自己來講話」：有的話就不排進來。
# 這一段與 run_journey 到期時的第二次確認是同一個判斷，刻意兩邊都做——
# 排入時擋掉的是「早就聊過了」，到期時擋掉的是「排進來之後才開口」。
_WELCOME_ANCHOR = """
    SELECT m.id AS member_id,
           f.anchor_at,
           f.anchor_at + ($3 * INTERVAL '1 hour') AS due_at
      FROM members m
      JOIN LATERAL (
            SELECT max(e.occurred_at) AS anchor_at
              FROM member_events e
             WHERE e.member_id = m.id AND e.tenant_id = m.tenant_id
               AND e.event_type = 'follow'
           ) f ON f.anchor_at IS NOT NULL
     WHERE m.tenant_id = $1 AND m.id = ANY($2::bigint[])
       AND NOT EXISTS (
            SELECT 1 FROM member_events e2
             WHERE e2.member_id = m.id AND e2.tenant_id = m.tenant_id
               AND e2.event_type = ANY($4::text[])
               AND e2.occurred_at > f.anchor_at)
"""

# 跟進與喚回的錨點：最後一次互動的時間。
# 直接讀 members.last_seen_at 而不是自己 max(member_events)：那一欄是
# ensure_member 每次互動都會更新的（sql/022 把它當一等公民），而事件表裡
# 不見得每一種互動都有事件（web 的 quick 路徑就沒有）。用會漏的那一份
# 當錨點，會讓剛講完話的人被判定成沉默。
_SILENCE_ANCHOR = """
    SELECT m.id AS member_id,
           m.last_seen_at AS anchor_at,
           m.last_seen_at + ($3 * INTERVAL '1 hour') AS due_at
      FROM members m
     WHERE m.tenant_id = $1 AND m.id = ANY($2::bigint[])
"""

# 排入。刻意寫成 INSERT ... SELECT FROM journeys JOIN members，而不是
# 直接 VALUES：這樣「這個會員與這條旅程屬於同一個品牌」是**查詢結果的一部分**，
# 而不是呼叫端記得要檢查的事。跨品牌的 member_id 傳進來時，這一句
# 安靜地插 0 列——沒有例外、也沒有髒資料。
_INSERT_ENROLLMENT = """
    INSERT INTO journey_enrollments
           (journey_id, member_id, status, anchor_at, due_at, enrolled_at)
    SELECT j.id, m.id, 'pending', $3, $4, COALESCE($5, NOW())
      FROM journeys j
      JOIN members m ON m.tenant_id = j.tenant_id
     WHERE j.id = $1 AND m.id = $2
    ON CONFLICT (journey_id, member_id) DO NOTHING
"""


async def enroll_eligible(pool, journey_id: int, now: datetime | None = None) -> int:
    """掃出符合條件的人並排進這條旅程。**只排不送**，回傳新排入幾人。

    排入與送出分成兩個動作，是為了讓「誰會收到」在真的送出之前就看得見：
    排程可以先排、後台可以先看、有問題可以先 pause，而不是等訊息出去了才知道。

    已經排過的人不會重複排入——靠 sql/031 的 UNIQUE (journey_id, member_id)，
    不是靠這裡先查一次再寫（先查再寫在兩個排程同時跑時會兩邊都通過檢查）。
    """
    journey = await _load(pool, journey_id)
    criteria = _criteria_for(journey)
    # 挑人一律走 segments：品牌牆、封鎖排除、標籤條件都在那裡，
    # 這個模組不自己組 WHERE（多一份等於多一個會漂移的品牌牆）。
    candidates = await segments.members_in(pool, criteria, limit=MAX_ENROLL_PER_RUN)
    if not candidates:
        return 0

    ids = [c["id"] for c in candidates]
    inserted = 0
    async with pool.acquire() as conn:
        if journey["kind"] == WELCOME:
            rows = await conn.fetch(_WELCOME_ANCHOR, journey["tenant_id"], ids,
                                    journey["delay_hours"], list(INBOUND_EVENTS))
        else:
            rows = await conn.fetch(_SILENCE_ANCHOR, journey["tenant_id"], ids,
                                    journey["delay_hours"])
        for row in rows:
            done = await conn.execute(
                _INSERT_ENROLLMENT, journey_id, row["member_id"],
                row["anchor_at"], row["due_at"], now)
            # asyncpg 回 "INSERT 0 1"／"INSERT 0 0"；0 代表撞到唯一鍵，
            # 也就是這個人早就排過了——那是預期中的常態，不是錯誤。
            if done.endswith(" 1"):
                inserted += 1
    if inserted:
        logger.info("旅程排入 journey=%s 新增 %s 人（候選 %s 人）",
                    journey_id, inserted, len(candidates))
    return inserted


# --------------------------------------------------------------- 誰到期了

_DUE = """
    SELECT e.id, e.journey_id, e.member_id, e.status, e.anchor_at, e.due_at,
           e.enrolled_at, j.tenant_id, j.kind, j.channel_account_id,
           m.external_user_id, m.display_name
      FROM journey_enrollments e
      JOIN journeys j ON j.id = e.journey_id AND j.tenant_id = $1
      JOIN members  m ON m.id = e.member_id  AND m.tenant_id = j.tenant_id
     WHERE e.status = 'pending'
       AND e.due_at <= COALESCE($2, NOW())
       AND ($3::bigint IS NULL OR e.journey_id = $3)
     ORDER BY e.due_at, e.id
     LIMIT $4
"""


async def due_enrollments(pool, journey_id: int | None = None, *,
                          tenant_id: int | None = None,
                          now: datetime | None = None,
                          limit: int = MAX_DUE_PER_RUN) -> list[dict]:
    """哪些排入紀錄到期了（still pending 且 due_at 已過）。

    為什麼一定要有 tenant_id，即使只問一條旅程：
        這句 SQL 是排程器的入口，而排程器沒有人看著。品牌牆在這個專案裡
        是「每一句 SQL 都硬含 tenant_id 等值」而不是「呼叫端記得帶」——
        只給 journey_id 時這裡會先把它的品牌查出來再帶進查詢，
        所以查詢本身永遠有那一條等值。
    """
    if journey_id is None and tenant_id is None:
        raise JourneyError("要問哪一個品牌或哪一條旅程到期了？兩個都沒給。")
    if journey_id is not None:
        journey = await _load(pool, journey_id)
        if tenant_id is not None and journey["tenant_id"] != tenant_id:
            raise JourneyError("這條旅程不屬於指定的品牌。")
        tenant_id = journey["tenant_id"]
    async with pool.acquire() as conn:
        rows = await conn.fetch(_DUE, tenant_id, now, journey_id,
                                min(max(1, limit), MAX_DUE_PER_RUN))
    return [dict(r) for r in rows]


# ----------------------------------------------------------- 一格一格結案

async def mark_sent(pool, enrollment_id: int, *, when: datetime | None = None) -> bool:
    """把這一格從 pending 搶成 sent。搶得到才回 True。

    為什麼是「條件式 UPDATE 搶下來」而不是先讀再寫：兩個排程同時跑、
    或人工重跑與排程撞在一起時，先讀再寫會兩邊都通過檢查然後各送一次。
    這一句只有一個會成功（沿用 broadcast.claim_for_sending 的做法）。

    為什麼在送出**之前**就標 sent：先送再標的話，送成功但寫入失敗（連線斷、
    程序被砍）就會留下一格 pending，下一輪再送一次——顧客收到兩則。
    先標再送則是最壞情況留下一格「標成 sent 但其實沒送到」，而那一格會被
    降級成 failed 並留下原因（見 run_journey）。兩種壞法裡，少發一則的那種是可逆的。
    """
    async with pool.acquire() as conn:
        done = await conn.execute(
            "UPDATE journey_enrollments SET status=$2, sent_at=COALESCE($3, NOW())"
            " WHERE id=$1 AND status=$4", enrollment_id, SENT, when, PENDING)
    return done.endswith(" 1")


async def mark_skipped(pool, enrollment_id: int, reason: str) -> None:
    """疲勞控制／不打擾時段擋下來。原因一定要留——之後「為什麼他沒收到」
    這個問題一定會被問，而這一欄是唯一答得出來的地方。"""
    await _close(pool, enrollment_id, SKIPPED, reason)


async def mark_cancelled(pool, enrollment_id: int, reason: str) -> None:
    """前提不成立了（最常見的是：顧客自己來講話了）。"""
    await _close(pool, enrollment_id, CANCELLED, reason)


async def _close(pool, enrollment_id: int, status: str, reason: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE journey_enrollments SET status=$2, reason=$3"
            " WHERE id=$1 AND status=$4",
            enrollment_id, status, reason[:500] or None, PENDING)


async def _demote_to_failed(pool, enrollment_id: int, reason: str) -> None:
    """已經搶成 sent、但實際上沒送出去。狀態改成 failed 但**不放回 pending**：
    旅程是自動的，放回去等於下一輪再試一次，而「一直失敗的那個人」
    會變成「每小時被試一次的那個人」。要補發是人的決定，不是排程的。"""
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE journey_enrollments SET status=$2, reason=$3"
            " WHERE id=$1 AND status=$4",
            enrollment_id, FAILED, reason[:500] or None, SENT)


# ------------------------------------------------------------------- 送出

async def _interacted_since(pool, tenant_id: int, member_id: int,
                            since: datetime) -> bool:
    """這個人在錨點之後有沒有自己來互動過。理由見本檔開頭的「第二次確認」。"""
    async with pool.acquire() as conn:
        return await conn.fetchval(
            """SELECT EXISTS (SELECT 1 FROM member_events e
                               WHERE e.member_id = $1 AND e.tenant_id = $2
                                 AND e.event_type = ANY($3::text[])
                                 AND e.occurred_at > $4)""",
            member_id, tenant_id, list(INBOUND_EVENTS), since)


async def _recent_pushes(pool, tenant_id: int, member_id: int,
                         since_days: int = 7) -> list[datetime]:
    """這個人最近被主動推播的時間。疲勞控制要靠它判斷。

    來源刻意選 member_events 的 push 事件，而不是 broadcast_deliveries：
    群發送出後兩邊都會寫（broadcast_sender 會補一筆 PUSH 事件），
    但旅程只寫事件表。只看送達表的話，旅程發出去的訊息不算進疲勞額度——
    於是一個人可以同一天收到群發一則、旅程三則，而每一支程式都覺得自己守規矩。
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT occurred_at FROM member_events
                WHERE member_id = $1 AND tenant_id = $2 AND event_type = $3
                  AND occurred_at >= NOW() - ($4 * INTERVAL '1 day')
                ORDER BY occurred_at DESC""",
            member_id, tenant_id, members.PUSH, since_days)
    return [r["occurred_at"] for r in rows]


async def _fatigue_verdict(pool, tenant_id: int, member_id: int,
                           now: datetime | None, max_per_day: int,
                           max_per_week: int) -> tuple[bool, str]:
    contacts = await _recent_pushes(pool, tenant_id, member_id)
    return message_personalize.should_skip(
        contacts, now or datetime.now(timezone.utc),
        max_per_day=max_per_day, max_per_week=max_per_week)


async def run_journey(pool, journey_id: int, *, allow_list: list[str],
                      apply: bool = False, push=None, access_token: str = "",
                      now: datetime | None = None,
                      max_per_day: int = 1, max_per_week: int = 3) -> RunReport:
    """把這條旅程到期的人處理掉。三道鎖的說明見本檔開頭。

    allow_list：明確准許收到訊息的 LINE userId。**不可為空**——空的時候
        不是「發給全部」而是拒絕，因為「忘記填」與「故意要發給全部」
        在程式裡長得一模一樣，而猜錯的代價是不可逆的。
        旅程比群發更需要這一層：群發的名單是人挑的，旅程的名單是排程挑的。
    apply：False（預設）只回計畫，一則都不送、一列都不改。
    push：注入的送出函式 async (user_id, messages, token) -> bool。
        注入而不是直接呼叫，是為了讓測試能證明「dry-run 真的沒送」——
        餵一個會記錄呼叫次數的假函式，然後斷言那個次數是 0。
        直接呼叫的話，我們只能相信註解。
    """
    if not allow_list:
        raise JourneyError(
            "沒有指定收件人。這不是「發給全部」的意思——"
            "旅程是自動送的，所以必須明確列出誰可以收到。")

    journey = await _load(pool, journey_id)
    tenant_id = journey["tenant_id"]
    raw = journey["messages"]
    messages = json.loads(raw) if isinstance(raw, str) else raw

    due = await due_enrollments(pool, journey_id, now=now)
    allowed = set(allow_list)
    targets = [row for row in due if row["external_user_id"] in allowed]
    report = RunReport(journey_id=journey_id, applied=apply, planned=len(targets))

    if not apply:
        # dry-run：把每個人會怎麼被處理算一遍，但不送、不改任何一列。
        # 算得跟真的一樣重要——與實際不一致的預演，比沒有預演更危險。
        for row in targets:
            verdict, reason = await _verdict(pool, tenant_id, row, now,
                                             max_per_day, max_per_week)
            report.details.append({"external_user_id": row["external_user_id"],
                                   "status": "would_send" if verdict is None else verdict,
                                   "reason": reason})
            if verdict == SKIPPED:
                report.skipped += 1
            elif verdict == CANCELLED:
                report.cancelled += 1
        report.quota_used = 0
        logger.info("旅程預演 journey=%s 到期 %s 人、跳過 %s、取消 %s",
                    journey_id, report.planned, report.skipped, report.cancelled)
        return report

    # 真的要送了。第三道鎖：只有 active 的旅程送得出去。
    # 放在這裡而不是函式開頭，是為了讓草稿與暫停中的旅程仍然可以預演——
    # 「先看看它會發給誰」正是決定要不要啟用時最需要的那一眼。
    if journey["status"] != ACTIVE:
        raise JourneyError(
            f"這條旅程目前是「{journey['status']}」，只有啟用中的旅程送得出去。")

    if push is None:
        from .channels.line_channel import _post as line_post

        async def push(user_id: str, msgs: list[dict], token: str) -> bool:
            return await line_post("/message/push", {"to": user_id, "messages": msgs}, token)

    # 品牌名稱一條旅程問一次。與 broadcast_sender 同一個做法，因為兩邊
    # 送的是同一種東西，作法分岔的話遲早只有一邊會被修。
    async with pool.acquire() as conn:
        brand_name = await conn.fetchval(
            "SELECT name FROM tenants WHERE id = $1", tenant_id)

    for row in targets:
        verdict, reason = await _verdict(pool, tenant_id, row, now,
                                         max_per_day, max_per_week)
        if verdict == CANCELLED:
            await mark_cancelled(pool, row["id"], reason)
            report.cancelled += 1
            report.details.append({"external_user_id": row["external_user_id"],
                                   "status": CANCELLED, "reason": reason})
            continue
        if verdict == SKIPPED:
            await mark_skipped(pool, row["id"], reason)
            report.skipped += 1
            report.details.append({"external_user_id": row["external_user_id"],
                                   "status": SKIPPED, "reason": reason})
            continue
        if not await mark_sent(pool, row["id"], when=now):
            # 搶不到代表別人正在送或已經送過。什麼都不做才是對的。
            logger.info("旅程這一格已被別人處理 journey=%s enrollment=%s",
                        journey_id, row["id"])
            continue
        # 每個人各自代入一次；失敗就送原稿。旅程比群發更需要這一步——
        # 群發是人按下去的，稿子裡漏掉的 {{會員姓名}} 還有機會被看見；
        # 旅程是排程自動送的，沒有人在旁邊看。
        try:
            personal = message_personalize.render(messages, {
                "display_name": row.get("display_name"),
                "brand_name": brand_name,
                "join_source": row.get("join_source"),
            })
        except Exception:
            logger.warning("個人化失敗，改送原稿 journey=%s", journey_id, exc_info=True)
            personal = messages

        # 連結也要換成他的專屬版本，理由與群發那一側相同，做法也刻意相同：
        # 兩支送出程式的行為只要分岔，遲早只有一支會被修。
        try:
            personal = await short_links.personalise(pool, personal, row["member_id"])
        except Exception:
            logger.warning("連結個人化失敗，改送原連結 journey=%s", journey_id,
                           exc_info=True)

        try:
            ok = await push(row["external_user_id"], personal, access_token)
        except Exception as exc:
            # 一個人送失敗不該讓其他人也收不到——這是旅程，不是交易。
            logger.warning("旅程單筆送出失敗 journey=%s", journey_id, exc_info=True)
            ok, exc_text = False, f"{type(exc).__name__}: {exc}"
        else:
            exc_text = ""
        if ok:
            # 記進會員事件流：疲勞控制讀的就是這裡（見 _recent_pushes），
            # 一人一頁的時間軸也讀這裡。少了這一筆，這條旅程發出去的訊息
            # 對所有「他最近被打擾幾次」的判斷都是隱形的。
            await members.record_event(
                pool, tenant_id=tenant_id, channel="line",
                external_user_id=row["external_user_id"],
                event_type=members.PUSH, source=f"journey:{journey_id}",
                channel_account_id=journey["channel_account_id"])
            report.sent += 1
            report.quota_used += 1
            report.details.append({"external_user_id": row["external_user_id"],
                                   "status": SENT})
        else:
            await _demote_to_failed(pool, row["id"], exc_text or "LINE API 回報失敗")
            report.failed += 1
            report.details.append({"external_user_id": row["external_user_id"],
                                   "status": FAILED, "reason": exc_text})

    logger.info("旅程跑完 journey=%s 送出 %s、失敗 %s、跳過 %s、取消 %s",
                journey_id, report.sent, report.failed, report.skipped, report.cancelled)
    return report


async def _verdict(pool, tenant_id: int, row: dict, now: datetime | None,
                   max_per_day: int, max_per_week: int) -> tuple[str | None, str]:
    """這一格該怎麼處理：None＝可以送，或 CANCELLED／SKIPPED 加一句人話。

    抽成一支函式的唯一理由是「預演與實際要走同一段判斷」。兩邊各寫一次的話，
    有一天會有人只改其中一邊，而預演與實際不一致的預演比沒有預演更危險。

    順序：先問前提還在不在，再問打不打擾得起。
    前提不成立是「這則訊息不該存在」，疲勞只是「現在不是時候」——
    先講前者，後台才不會以為等幾小時就會補送。
    """
    if await _interacted_since(pool, tenant_id, row["member_id"], row["anchor_at"]):
        return CANCELLED, ("顧客在排入之後自己來互動了，"
                           "這條旅程的前提（他還在沉默）已經不成立。")
    skip, reason = await _fatigue_verdict(pool, tenant_id, row["member_id"], now,
                                          max_per_day, max_per_week)
    return (SKIPPED, reason) if skip else (None, reason)


async def _load(pool, journey_id: int) -> dict:
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM journeys WHERE id=$1", journey_id)
    if row is None:
        raise JourneyError(f"找不到編號 {journey_id} 的旅程。")
    return dict(row)
