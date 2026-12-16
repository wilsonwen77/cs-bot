"""抽獎：辦一場、收報名、抽出中獎者，然後把「為什麼是他中」留下來。

這個模組刻意只做到「產生結果」為止。**通知中獎者不在這裡**——
中獎通知是一則主動推播，而主動推播在這個專案裡只有一條路：
`app/broadcast_sender.send_campaign`，帶著人指定的 allow_list。
理由見那個檔案的開頭（每月 200 則不可加購、被打擾到封鎖不可逆、
團隊 保留第一則真實推播的收件人由他指定）。這裡多開一條送出路徑，
等於那三道鎖多一個沒有鎖的後門，而後門會在某次「趕著發中獎通知」時被走。
所以這個模組連 push 函式都沒有——不是靠自律不送，是沒有東西可以送。

--------------------------------------------------------------- 三個決定

**1. 參加走既有的表單引擎（app/forms），不接圖文選單 postback。**

兩種入口都做得到「按一下就參加」，差別在於按完之後留下了什麼。
postback 只是一種傳輸方式：它告訴我們「某個按鈕被按了」，
接下來還是得有一張表存「誰參加了、什麼時候、同不同意活動辦法」，
而那張表就是 `form_responses`。既然終點一樣，就不該多蓋一條路。

form_responses 現成的四件事，正好是抽獎最需要的四件事：

    UNIQUE (form_id, member_id)   一人一張券。手滑點兩次不會變兩張
    opens_at / closes_at          活動期間
    capacity ＋ 候補               報名人數上限，滿了進候補而不是退件
    品牌牆寫在 JOIN 條件裡          跨品牌參加是一條不存在的路徑，不是被擋下的路徑

自己開一張 lottery_entries 的代價不是多寫一張 CREATE TABLE，
是「一人一張券」這條約束之後要在兩個地方各修一次，
而漏掉的那一次會在開獎當天、有人拿著兩張券的時候才發作。

選 forms 也**不等於放棄圖文選單入口**：選單按鈕指向這份表單的短網址就好，
兩種入口不互斥。而且 postback 的路由住在 `app/main.py` 與 `app/line_menu.py`，
那是另一個人的檔案；把抽獎綁在那裡，等於讓抽獎的每一次調整都要動主線。

唯一的代價：想做「零輸入一鍵參加」時，仍然要送出一份表單回覆
（可以只有一題非必填的題目）。這很划算——那筆回覆正是事後證明他有參加的東西。

**2. 隨機用 `secrets`，不用 `random`。**

`random` 是 Mersenne Twister，它是**可預測的**：看過足夠多的輸出就能還原
內部狀態，而知道狀態就算得出下一次抽出誰。這在一般程式裡是理論風險，
在有獎品的抽獎裡不是——只要有人想得到「他們大概是用 random」，
這件事就從理論變成一個可以動手做的事。

同一個理由讓這裡也**不存亂數種子**：種子的用途是「可以重現」，
而可以重現正是加密級亂數要避免的性質。要證明抽選公正靠的不是重現，
是抽選當下那份名單的快照（sql/035 的 `lottery_draws.entrants`）。

**3. 開獎只能一次，而且那道鎖在資料庫。**

開兩次等於有兩批中獎者，而第一批已經被通知了。到那一步撤回哪一批
都會得罪人，所以正確的做法是讓第二次根本發生不了。

兩道鎖，各自擋不同的東西：

    條件式 UPDATE 搶下來（_CLAIM_DRAW）  正常路徑得到一句人話：「這場已經開過了」
    UNIQUE (lottery_id) on lottery_draws  不正常路徑得到一次回滾

第一道沿用 `app/broadcast.claim_for_sending` 的形狀（先讀再寫在兩個程序
同時進來時會兩邊都通過檢查）。第二道是真正的保證——程式會被改，唯一鍵不會。
整個開獎包在同一個交易裡，所以第二道鎖擋下來的時候，中獎者一列都沒寫進去。
"""
from __future__ import annotations

import json
import logging
import secrets
from dataclasses import dataclass, field
from datetime import datetime

from . import forms

logger = logging.getLogger(__name__)

# 抽獎狀態。與 sql/035 的 CHECK 一字對應。
DRAFT = "draft"      # 還在寫：收不了報名，也開不了獎
OPEN = "open"        # 報名中
CLOSED = "closed"    # 報名截止，可以開獎
DRAWN = "drawn"      # 已開獎。終點，沒有回頭路
STATUSES = (DRAFT, OPEN, CLOSED, DRAWN)

# 寫進 lottery_draws.method 的字串。存的是「那一次用了什麼」，
# 所以它是資料不是註解——之後有人把亂數換掉，舊紀錄仍然說得出自己是怎麼抽的。
METHOD = "secrets.randbelow"

# 一場抽獎最多處理多少參加者。
#
# 超過就**拒絕開獎**而不是截斷。截斷的後果是「有人報名了卻不在池子裡」，
# 而那個人永遠不會知道自己被截掉了——那正是抽獎最不能出的一種錯。
# 這個數字是保護記憶體與快照大小的煞車，不是業務上限；真的辦到這個量級時，
# 該改的是這一行加上分批抽選的設計，而不是安靜地少抽一些人。
MAX_ENTRANTS = 50000


class LotteryError(ValueError):
    """抽獎的前置條件不成立。訊息要能讓人直接知道下一步做什麼。
    繼承 ValueError，讓呼叫端可以只接 ValueError（沿用 forms.FormError）。"""


class LotteryAlreadyDrawn(LotteryError):
    """這場已經開過獎了。

    獨立成一個型別而不是共用 LotteryError：呼叫端對這一種的處置跟其他錯誤
    完全不同——其他錯誤是「修一修再試」，這一種是「不要再試，去看結果」。
    後台若把它跟「還沒截止」混成同一句話，就會有人一直按開獎鈕。
    """


@dataclass
class DrawReport:
    """一次開獎（或預演）的結果。

    預演與實際回同一種結構，沿用 broadcast_sender.SendReport 的用意：
    「預演看到的」與「真的做的」是同一份資料，不會兩邊各說各話。
    唯一的例外是 winners——預演刻意不預先抽人，理由見 draw()。
    """

    lottery_id: int
    applied: bool
    entrants: int = 0
    winner_count: int = 0
    winners: list[dict] = field(default_factory=list)
    draw_id: int | None = None
    drawn_at: datetime | None = None
    method: str = ""

    def as_dict(self) -> dict:
        return {"lottery_id": self.lottery_id, "applied": self.applied,
                "entrants": self.entrants, "winner_count": self.winner_count,
                "winners": self.winners, "draw_id": self.draw_id,
                "drawn_at": self.drawn_at, "method": self.method}


def _decode_json(value, fallback):
    """asyncpg 沒註冊 JSONB codec 時回字串、有註冊時回 Python 物件，兩種都吃。

    理由與 forms._decode_json 相同：這個模組不該對呼叫端的連線池設定有意見。
    """
    if isinstance(value, (str, bytes)):
        try:
            return json.loads(value)
        except ValueError:
            return fallback
    return fallback if value is None else value


# ------------------------------------------------------------------- SQL

# 建立時把「表單與抽獎同品牌」做成查詢結果的一部分，而不是呼叫端記得檢查的事
# （沿用 journeys._INSERT_ENROLLMENT 的寫法）。拿隔壁品牌的表單當入口時，
# 這一句安靜地插 0 列，於是 fetchval 回 None，我們再翻成一句人話。
_CREATE = """
    INSERT INTO lotteries (tenant_id, slug, name, prize, winner_count,
                           entry_form_id, require_tag_slug, opens_at, closes_at,
                           status, created_by)
    SELECT $1, $2, $3, $4, $5, f.id, $7, $8, $9, 'draft', $10
      FROM forms f
     WHERE f.id = $6 AND f.tenant_id = $1
    RETURNING id
"""

# 順便取 NOW()：活動期間要拿資料庫的時間比，不是應用程式的時間。
# 兩台機器差三十秒，在截止的那一分鐘就會出現「有人報得進去、有人報不進去」，
# 而那三十秒正是報名最擠的三十秒（沿用 forms._LOAD_FORM_FOR_MEMBER 的理由）。
_LOAD = """
    SELECT id, tenant_id, slug, name, prize, winner_count, entry_form_id,
           require_tag_slug, opens_at, closes_at, status, drawn_at, created_by,
           NOW() AS db_now
      FROM lotteries WHERE id = $1
"""

# 誰算參加者。四個條件缺一不可，而且刻意全部寫在同一句 SQL 裡：
#
#   同品牌         JOIN members ON m.tenant_id = lo.tenant_id（牆，不是檢查）
#   正取才算       候補不佔名額也不算抽獎券（與 forms 的名額語義一致）
#   在活動期間內   期間外送出的表單回覆不是抽獎券
#   資格標籤       require_tag_slug 為 NULL 時整段條件消失
#
# 排序用 (submitted_at, r.id) 而不是資料庫的自然順序：抽選的池子必須是
# 一個確定的序列，否則同一份快照在不同機器上會長得不一樣，
# 而快照的全部價值就在於「這就是當時那一份」。
_ENTRANTS = """
    SELECT m.id AS member_id, m.external_user_id, m.display_name,
           m.is_blocked, r.submitted_at AS entered_at
      FROM lotteries lo
      JOIN form_responses r ON r.form_id = lo.entry_form_id
      JOIN members m ON m.id = r.member_id AND m.tenant_id = lo.tenant_id
     WHERE lo.id = $1
       AND r.status = 'submitted'
       AND (lo.opens_at  IS NULL OR r.submitted_at >= lo.opens_at)
       AND (lo.closes_at IS NULL OR r.submitted_at <  lo.closes_at)
       AND (lo.require_tag_slug IS NULL OR EXISTS (
              SELECT 1 FROM member_tag_links l
                JOIN member_tags t ON t.id = l.tag_id
               WHERE l.member_id = m.id
                 AND t.tenant_id = lo.tenant_id
                 AND t.slug = lo.require_tag_slug))
     ORDER BY r.submitted_at, r.id
"""

# 第一道鎖。條件式 UPDATE 搶下來，搶得到才有資格繼續（沿用
# broadcast.claim_for_sending）。`status = 'closed'` 與 `drawn_at IS NULL`
# 兩個條件都要：前者擋「還在收報名就開獎」，後者擋「第二次開獎」。
_CLAIM_DRAW = """
    UPDATE lotteries
       SET status = 'drawn', drawn_at = COALESCE($2, NOW())
     WHERE id = $1 AND status = 'closed' AND drawn_at IS NULL
 RETURNING id, tenant_id, winner_count, require_tag_slug, drawn_at
"""

_INSERT_DRAW = """
    INSERT INTO lottery_draws (lottery_id, drawn_at, drawn_by, method,
                               entrants, entrant_count, winner_count, conditions)
    VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, $8::jsonb)
    RETURNING id
"""

_INSERT_WINNER = """
    INSERT INTO lottery_winners (draw_id, lottery_id, member_id, rank)
    VALUES ($1, $2, $3, $4)
"""

_LOAD_DRAW = """
    SELECT id, lottery_id, drawn_at, drawn_by, method, entrants,
           entrant_count, winner_count, conditions
      FROM lottery_draws WHERE lottery_id = $1
"""

# 讀中獎名單時也硬帶一次「中獎者與抽獎同品牌」。防的不是本模組的寫入
# （那條路徑已經封死在 _ENTRANTS 的 JOIN 裡），而是手動補資料，
# 以及未來某個新寫入點忘了牆（沿用 forms._RESPONSES_OF_FORM 的理由）。
_LOAD_WINNERS = """
    SELECT w.rank, w.member_id, m.external_user_id, m.display_name, m.is_blocked
      FROM lottery_winners w
      JOIN lotteries lo ON lo.id = w.lottery_id
      JOIN members   m  ON m.id = w.member_id AND m.tenant_id = lo.tenant_id
     WHERE w.lottery_id = $1
     ORDER BY w.rank
"""


async def _load(pool, lottery_id: int) -> dict:
    if not lottery_id:
        raise LotteryError("要指定是哪一場抽獎。")
    async with pool.acquire() as conn:
        row = await conn.fetchrow(_LOAD, lottery_id)
    if row is None:
        raise LotteryError(f"找不到抽獎 {lottery_id}。")
    return dict(row)


# --------------------------------------------------------------- 辦一場抽獎

async def create_lottery(pool, *, tenant_id: int, slug: str, name: str, prize: str,
                         winner_count: int, entry_form_id: int,
                         require_tag_slug: str | None = None,
                         opens_at: datetime | None = None,
                         closes_at: datetime | None = None,
                         created_by: str = "") -> int:
    """建一場抽獎。狀態是 draft——建好的當下收不了報名，也開不了獎。

    為什麼預設 draft（與 forms、journeys 同一個理由）：建立的當下獎品說明
    還沒寫完、期間還沒填對，這時若已經能收報名，先看到連結的人會用一份
    半套設定參加，而事後分不出他是「不符資格」還是「當時就沒這個限制」。

    不吞例外：這是後台按下去的動作，建不起來要當場讓人知道，
    否則後台顯示「已建立」而海報上的 QR code 指向一場不存在的抽獎。
    """
    if not tenant_id:
        # 沒有品牌的抽獎是一場誰都抽得到的抽獎，那就是牆破了。
        raise LotteryError("抽獎一定要屬於某個品牌——沒有 tenant_id 的抽獎會跨品牌開出去。")
    clean = (slug or "").strip().lower()
    if not clean:
        raise LotteryError("抽獎要有代號（slug）——短網址與後台是靠它認人的。")
    if not (name or "").strip():
        raise LotteryError("抽獎要有名字——之後在清單裡要認得出是哪一場。")
    if not (prize or "").strip():
        # 沒有獎品的抽獎不是抽獎。這一欄是公告與對帳時唯一看得懂的東西。
        raise LotteryError("抽獎要寫清楚獎品是什麼。")
    if winner_count <= 0:
        # 0 名中獎者看起來像「這場先不抽」，實際上是一場永遠開不出結果的抽獎。
        raise LotteryError(f"中獎名額要是正整數，收到的是 {winner_count}。")
    if not entry_form_id:
        raise LotteryError("抽獎要指定報名用的表單（entry_form_id）——"
                           "沒有報名入口就沒有參加者。")
    if opens_at and closes_at and closes_at <= opens_at:
        raise LotteryError("活動截止時間必須晚於開始時間，否則這場抽獎永遠沒有參加者。")
    tag = require_tag_slug.strip().lower() if require_tag_slug else None
    if require_tag_slug is not None and not tag:
        # 空字串的資格標籤看起來像「不限」，但它是一個打錯的設定；
        # 安靜當成不限的話，一場本來只給 VIP 的抽獎會開放給所有人。
        raise LotteryError("參加資格標籤不能是空字串；不限資格請留空（None）。")

    async with pool.acquire() as conn:
        try:
            new_id = await conn.fetchval(
                _CREATE, tenant_id, clean, name.strip(), prize.strip(), winner_count,
                entry_form_id, tag, opens_at, closes_at, created_by)
        except Exception as exc:
            # UNIQUE (tenant_id, slug) 撞到時要講人話：後台會直接顯示這一句。
            if "lotteries_tenant_id_slug_key" in str(exc):
                raise LotteryError(f"這個品牌已經有代號 {clean!r} 的抽獎了。") from exc
            raise
    if new_id is None:
        # _CREATE 的 SELECT 挑不到表單就會是這裡。三種情況共用這句話：
        # 表單不存在、表單屬於別的品牌——對呼叫端而言是同一件事。
        raise LotteryError(
            f"找不到表單 {entry_form_id}（品牌 {tenant_id}）；"
            "報名表單必須與抽獎屬於同一個品牌。")
    return new_id


async def _set_status(pool, lottery_id: int, *, to: str, allowed_from: tuple[str, ...]) -> None:
    """狀態機的唯一出口。條件式 UPDATE，改不到就把現況講清楚。

    為什麼不寫成「讀出來→比對→寫回去」：那是 broadcast 那邊已經踩過的坑，
    兩個人同時操作時兩邊都會通過比對。這裡狀態轉換的代價比群發小，
    但形狀一致才不會有人以為某些地方可以先讀再寫。
    """
    async with pool.acquire() as conn:
        done = await conn.execute(
            "UPDATE lotteries SET status=$2 WHERE id=$1 AND status = ANY($3::text[])",
            lottery_id, to, list(allowed_from))
    if not done.endswith(" 1"):
        current = (await _load(pool, lottery_id))["status"]
        if current == to:
            return          # 冪等：重複按同一個按鈕不是錯誤
        raise LotteryError(
            f"這場抽獎目前是「{current}」，不能轉成「{to}」"
            f"（只有 {'、'.join(allowed_from)} 可以）。")


async def open_entries(pool, lottery_id: int) -> None:
    """開始收報名。獨立成一步，理由同 journeys.activate：
    寫內容的人與按下開放的人可以是兩次動作。"""
    await _set_status(pool, lottery_id, to=OPEN, allowed_from=(DRAFT,))


async def close_entries(pool, lottery_id: int) -> None:
    """報名截止。開獎前一定要先走這一步——理由見 sql/035 的 status 欄：
    開獎與報名若能同時進行，「抽選當下的名單」就不是一個確定的東西。"""
    await _set_status(pool, lottery_id, to=CLOSED, allowed_from=(OPEN,))


# --------------------------------------------------------------- 顧客參加

async def enter(pool, *, lottery_id: int, member_id: int,
                answers: dict | None = None) -> dict:
    """參加抽獎＝在報名表單上留下一筆正取回覆。回傳 forms.submit 的結果。

    這裡幾乎沒有自己的邏輯，那是刻意的：驗證、一人一筆、名額與候補、
    品牌牆全部由 `app/forms.submit` 負責（見本檔開頭的決定一）。
    這個函式只多做一件 forms 不知道的事——**檢查抽獎本身開著沒有**。

    為什麼抽獎的期間要獨立於表單的期間再檢查一次：
        一份報名表可以同時是兩場抽獎的來源（早鳥抽一次、全期抽一次），
        那時表單是開著的，但早鳥那一場已經截止了。只看表單的話，
        顧客會收到「報名成功」，然後在開獎名單裡找不到自己——
        而他做的每一件事都是對的。當場說清楚比事後解釋好。
    """
    lottery = await _load(pool, lottery_id)
    if lottery["status"] != OPEN:
        raise LotteryError(
            f"這場抽獎目前是「{lottery['status']}」，現在不收報名。")
    now = lottery["db_now"]
    if lottery["opens_at"] and now < lottery["opens_at"]:
        raise LotteryError(f"這場抽獎要到 {lottery['opens_at']} 才開始。")
    if lottery["closes_at"] and now >= lottery["closes_at"]:
        raise LotteryError(f"這場抽獎已於 {lottery['closes_at']} 截止報名。")
    return await forms.submit(pool, form_id=lottery["entry_form_id"],
                              member_id=member_id, answers=answers or {},
                              tag_source=f"lottery:{lottery['slug']}")


async def entrants(pool, lottery_id: int) -> list[dict]:
    """現在有資格參加的人，順序就是抽選時會用的順序。

    開獎前用它看「這場會從誰裡面抽」，開獎後要看的是
    `result()` 裡的快照——那一份才是當時的池子。
    """
    await _load(pool, lottery_id)          # 不存在的抽獎要紅在這裡，不是回空清單
    async with pool.acquire() as conn:
        rows = await conn.fetch(_ENTRANTS, lottery_id)
    if len(rows) > MAX_ENTRANTS:
        # 截斷會讓「有人報名了卻不在池子裡」，而他永遠不會知道。見 MAX_ENTRANTS。
        raise LotteryError(
            f"參加人數 {len(rows)} 超過這一版的處理上限 {MAX_ENTRANTS}，"
            "為避免安靜截斷名單，開獎在這裡停下來。")
    return [dict(r) for r in rows]


# ----------------------------------------------------------------- 抽選

def _pick(pool_of_entrants: list[dict], winner_count: int) -> list[dict]:
    """從參加者裡抽出 winner_count 位，不放回。

    每一步都用 `secrets.randbelow` 在「還沒被抽走的人」裡均勻取一個，
    也就是部分的 Fisher-Yates。為什麼不是 `random.sample`：
    見本檔開頭的決定二——`random` 是可預測的偽隨機，而這是有獎品的抽獎。

    參加者比名額少時就全部抽出，而不是報錯：獎品發不完是主辦方的問題，
    不是顧客的問題，而在這裡報錯只會讓一場已經截止的抽獎卡住開不了。
    """
    remaining = list(pool_of_entrants)
    winners: list[dict] = []
    for _ in range(min(winner_count, len(remaining))):
        winners.append(remaining.pop(secrets.randbelow(len(remaining))))
    return winners


async def draw(pool, lottery_id: int, *, drawn_by: str = "", apply: bool = False,
               now: datetime | None = None) -> DrawReport:
    """開獎。**預設只預演**（apply=False），一列都不寫。

    預演與實際回同一種結構，但預演刻意**不預先抽出中獎者**：
        預演抽出來的人跟正式抽出來的人一定不同（真的相同才是出事了），
        而兩份名單只要都存在過，就會有人問「為什麼預演的時候是他」。
        所以預演回答的是另外兩個問題——「會從幾個人裡面抽」與「會抽幾位」，
        那兩個正是按下開獎之前真正需要確認的事。

    實際開獎的三件事全部包在同一個交易裡：搶鎖、寫快照、寫中獎者。
    任何一步失敗都整個回滾，所以不會出現「狀態說開過了但沒有中獎者」。

    參加者是 0 人時拒絕開獎並回滾：這場抽獎維持在 closed，
    修好資格條件或期間之後還開得了。記一次「抽了 0 個人」的開獎，
    等於把唯一那一次機會用在一個誰都沒中的結果上。
    """
    lottery = await _load(pool, lottery_id)

    if not apply:
        pool_now = await entrants(pool, lottery_id)
        return DrawReport(lottery_id=lottery_id, applied=False,
                          entrants=len(pool_now),
                          winner_count=min(lottery["winner_count"], len(pool_now)),
                          method=METHOD)

    async with pool.acquire() as conn:
        async with conn.transaction():
            claimed = await conn.fetchrow(_CLAIM_DRAW, lottery_id, now)
            if claimed is None:
                # 搶不到有兩種原因，而它們的下一步完全不同，所以要分開講。
                current = await conn.fetchval(
                    "SELECT status FROM lotteries WHERE id = $1", lottery_id)
                if current == DRAWN:
                    raise LotteryAlreadyDrawn(
                        f"抽獎 {lottery_id} 已經開過獎了。開獎只能一次——"
                        "中獎者可能已經被通知，再抽一次會有兩批中獎者。"
                        "要看結果請用 result()。")
                raise LotteryError(
                    f"這場抽獎目前是「{current}」，只有報名截止（closed）之後才能開獎。")

            rows = await conn.fetch(_ENTRANTS, lottery_id)
            if len(rows) > MAX_ENTRANTS:
                raise LotteryError(
                    f"參加人數 {len(rows)} 超過這一版的處理上限 {MAX_ENTRANTS}，"
                    "為避免安靜截斷名單，開獎在這裡停下來。")
            pool_of_entrants = [
                {"member_id": r["member_id"],
                 "external_user_id": r["external_user_id"],
                 "display_name": r["display_name"],
                 # 封鎖過我們的人仍然是參加者：他報名的當下是有效的，
                 # 事後把他排除等於開獎後才改規則。但快照要記下這件事，
                 # 因為主辦方需要知道「這位中獎者聯絡不到」。
                 "is_blocked": r["is_blocked"],
                 "entered_at": r["entered_at"].isoformat() if r["entered_at"] else None}
                for r in rows]
            if not pool_of_entrants:
                raise LotteryError(
                    f"抽獎 {lottery_id} 沒有任何符合資格的參加者，不開獎。"
                    "（這場仍然是報名截止狀態，修好資格條件或活動期間之後可以再開。）")

            winners = _pick(pool_of_entrants, claimed["winner_count"])
            conditions = {"require_tag_slug": claimed["require_tag_slug"],
                          "opens_at": lottery["opens_at"].isoformat()
                                      if lottery["opens_at"] else None,
                          "closes_at": lottery["closes_at"].isoformat()
                                       if lottery["closes_at"] else None,
                          "winner_count": claimed["winner_count"]}
            draw_id = await conn.fetchval(
                _INSERT_DRAW, lottery_id, claimed["drawn_at"], drawn_by or None, METHOD,
                json.dumps(pool_of_entrants, ensure_ascii=False),
                len(pool_of_entrants), len(winners),
                json.dumps(conditions, ensure_ascii=False))
            for rank, winner in enumerate(winners, start=1):
                await conn.execute(_INSERT_WINNER, draw_id, lottery_id,
                                   winner["member_id"], rank)

    logger.info("抽獎開獎 lottery=%s 參加 %s 人、中獎 %s 人、draw=%s",
                lottery_id, len(pool_of_entrants), len(winners), draw_id)
    return DrawReport(lottery_id=lottery_id, applied=True,
                      entrants=len(pool_of_entrants), winner_count=len(winners),
                      winners=[{"rank": i, **w} for i, w in enumerate(winners, start=1)],
                      draw_id=draw_id, drawn_at=claimed["drawn_at"], method=METHOD)


async def result(pool, lottery_id: int) -> dict:
    """開獎結果：誰參加、誰中獎、什麼時候抽的、怎麼抽的、當時的資格條件。

    這個函式存在的唯一理由是「為什麼是他中」這個問題。
    沒開過獎回 None 的 draw 而不是拋例外——「還沒開」是一個正常的答案。
    """
    lottery = await _load(pool, lottery_id)
    async with pool.acquire() as conn:
        draw_row = await conn.fetchrow(_LOAD_DRAW, lottery_id)
        winner_rows = await conn.fetch(_LOAD_WINNERS, lottery_id)
    drawn = None
    if draw_row is not None:
        drawn = dict(draw_row)
        drawn["entrants"] = _decode_json(drawn["entrants"], [])
        drawn["conditions"] = _decode_json(drawn["conditions"], {})
    return {
        "lottery": {k: lottery[k] for k in
                    ("id", "tenant_id", "slug", "name", "prize", "winner_count",
                     "entry_form_id", "require_tag_slug", "opens_at", "closes_at",
                     "status", "drawn_at")},
        "draw": drawn,
        "winners": [dict(r) for r in winner_rows],
    }
