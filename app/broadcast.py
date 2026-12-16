"""群發：把「挑好的一群人」與「組好的一則訊息」接起來，並在送出前踩煞車。

這個模組是整條鏈路的收尾，前面每一段都已經各自完成：
    segments.py            挑人
    line_messages.py       組訊息（圖文、按鈕、輪播）
    message_compose.py     人寫的簡版標記 → 訊息
    message_personalize.py 代入姓名、加快速回覆、疲勞判定

所以這裡刻意不重做那些事，只做別人做不了的三件：
    1. **算清楚這一次要花多少額度**，在按下送出之前講。
    2. **踩得住煞車**：草稿要先被人看過才能送；已送出的不能再送第二次。
    3. **留下憑證**：誰在什麼時候、對哪一群、送了什麼、成功幾筆失敗幾筆。

為什麼「先預估再送」不是可有可無：輕用量方案每月 200 則且不可加購
（docs/LINE-MESSAGE-QUOTA-RULES-20260904.md）。一次對 200 人的群發就是整個月，
而群發送出去收不回來——這裡的每一道閘都是為了讓「手滑」不會變成當月不能再發訊息。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from . import segments

logger = logging.getLogger(__name__)

# 草稿 → 已審核 → 送出中 → 完成／失敗。
# 為什麼要有 approved 這一步：規格 §7 列了「發送前審核」，而它真正的價值不是流程儀式，
# 是讓「組訊息的人」與「按下送出的人」可以是不同的兩次動作——
# 同一個人隔十分鐘再看一次自己寫的東西，就是最便宜的品管。
#
# sent 與 failed 的分界不是「程式有沒有丟例外」，是「還有沒有人沒收到」：
#   sent   ＝ 該收到的都收到了，這一檔結案，不能再送（claim_for_sending 不收它）。
#   failed ＝ 還有人卡在失敗，可以重新送出，而重送只補沒收到的那些人。
# 之所以要把這條線畫在這裡，是因為畫錯的那一版真的發生過：三個人全部推播失敗，
# 活動仍被寫成 sent，後台顯示「完成」，而 sent 又搶不到送出權——
# 看起來已送出、實際 0 人收到、還不能重送，只能整檔重建。
DRAFT = "draft"
APPROVED = "approved"
SENDING = "sending"
SENT = "sent"
FAILED = "failed"
CANCELLED = "cancelled"

# 可以重新搶下送出權的狀態。failed 在列表裡是刻意的：一檔送壞的活動，
# 內容與審核都還算數，缺的只是「把沒送到的人補送」，而重建一檔會讓
# approved_by／approved_at 這兩個出事時第一個要問的欄位跟著重來一次。
CLAIMABLE = (APPROVED, FAILED)

# 逐筆送達的狀態。定義在這裡而不是 broadcast_sender，是因為 finish() 要靠
# 這些值現算 campaign 的結果，而 broadcast_sender 反過來 import 這個模組——
# 同一個字串在兩邊各寫一次，遲早會有一邊被改掉。
DELIVERY_OK = "ok"
DELIVERY_FAILED = "failed"
DELIVERY_SKIPPED = "skipped"

# 單次群發的人數上限。超過這個數就要求拆批——不是技術限制，是煞車：
# 沒有上限時，一個寫錯的分眾條件可以在三秒內把整個月的額度燒光。
MAX_RECIPIENTS_PER_RUN = 500


class BroadcastError(ValueError):
    """群發的前置條件不成立。訊息要能讓人直接知道下一步做什麼。"""


@dataclass(frozen=True)
class Estimate:
    """送出前給人看的帳。"""

    recipients: int
    message_objects: int
    quota_cost: int          # 實際會扣掉的則數
    narrowcast_ready: bool
    warnings: tuple[str, ...]

    def as_dict(self) -> dict:
        return {"recipients": self.recipients, "message_objects": self.message_objects,
                "quota_cost": self.quota_cost, "narrowcast_ready": self.narrowcast_ready,
                "warnings": list(self.warnings)}


def estimate_cost(recipients: int, message_objects: int) -> Estimate:
    """算這一次要花幾則。

    官方計費公式是「發送次數 × 目標好友數」，而**同一次 request 裡的多個
    message object 不加價**——所以圖片＋文字＋按鈕卡一次送出，成本與只送一則相同。
    這個事實值得寫在這裡，因為直覺會以為三個 object 要三倍錢，
    然後有人就會為了省錢把訊息拆散發三次，那才是真的三倍。
    """
    warnings: list[str] = []
    if message_objects > 5:
        # line_messages.as_request 會先擋掉，這裡是第二層——
        # 群發的呼叫端不一定經過那支函式。
        warnings.append(f"一次最多 5 則訊息物件，這組有 {message_objects} 則。")
    if recipients > MAX_RECIPIENTS_PER_RUN:
        warnings.append(
            f"這一批有 {recipients} 人，超過單次上限 {MAX_RECIPIENTS_PER_RUN}——"
            "請縮小分眾或分批送出。")
    if recipients < segments.NARROWCAST_MIN_RECIPIENTS:
        warnings.append(
            f"只有 {recipients} 人，未達 LINE 分眾推播的 "
            f"{segments.NARROWCAST_MIN_RECIPIENTS} 人下限；"
            "系統會改用逐一推播（Push），成本相同但發送較慢。")
    return Estimate(
        recipients=recipients,
        message_objects=message_objects,
        # 一次 request 不論塞幾個 object 都算一則，所以成本 = 人數。
        quota_cost=recipients,
        narrowcast_ready=recipients >= segments.NARROWCAST_MIN_RECIPIENTS,
        warnings=tuple(warnings),
    )


async def create_campaign(pool, *, tenant_id: int, name: str, criteria: segments.Criteria,
                          messages: list[dict], created_by: str,
                          channel_account_id: int = 0) -> int:
    """建一份草稿。草稿階段不碰任何顧客，也不佔額度。

    分眾條件以 JSON 存下來而不是存當下的名單：名單會過期（有人這期間封鎖了、
    有人剛加入），而條件不會。送出的那一刻才重新解析成名單，發給的才是當下真的符合的人。
    """
    if not name.strip():
        raise BroadcastError("群發要有名字——之後在活動清單裡要認得出是哪一檔。")
    if not messages:
        raise BroadcastError("沒有訊息內容可以送。")
    criteria.validate()
    if criteria.tenant_id != tenant_id:
        # 這不是防呆，是防越權：分眾條件裡的 tenant 才是真正決定發給誰的那個。
        raise BroadcastError("分眾條件的品牌與這次群發的品牌不一致。")

    async with pool.acquire() as conn:
        return await conn.fetchval(
            """INSERT INTO broadcast_campaigns
                      (tenant_id, channel_account_id, name, status, criteria, messages, created_by)
               VALUES ($1, $2, $3, 'draft', $4::jsonb, $5::jsonb, $6)
               RETURNING id""",
            tenant_id, channel_account_id, name.strip(),
            json.dumps(_criteria_as_dict(criteria), ensure_ascii=False),
            json.dumps(messages, ensure_ascii=False), created_by)


def _criteria_as_dict(criteria: segments.Criteria) -> dict:
    """只存有設定的欄位——存一堆 null 會讓之後看紀錄的人分不出
    「當時沒設這個條件」與「當時這個條件是空的」。"""
    return {k: v for k, v in vars(criteria).items() if v is not None}


async def preview_campaign(pool, campaign_id: int) -> dict:
    """送出前的最後一眼：發給誰、幾個人、花幾則、有什麼要注意的。"""
    row = await _load(pool, campaign_id)
    criteria = segments.Criteria(**json.loads(row["criteria"])
                                 if isinstance(row["criteria"], str) else row["criteria"])
    preview = await segments.preview(pool, criteria)
    messages = json.loads(row["messages"]) if isinstance(row["messages"], str) else row["messages"]
    estimate = estimate_cost(preview["total"], len(messages))
    return {
        "campaign_id": campaign_id,
        "name": row["name"],
        "status": row["status"],
        "estimate": estimate.as_dict(),
        "sample": preview["sample"],
        "messages": messages,
    }


async def approve(pool, campaign_id: int, approved_by: str) -> None:
    """審核通過。刻意記下是誰按的——群發出事時第一個要問的就是這個。"""
    row = await _load(pool, campaign_id)
    if row["status"] != DRAFT:
        raise BroadcastError(f"只有草稿可以審核，這一檔目前是「{row['status']}」。")
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE broadcast_campaigns SET status=$2, approved_by=$3, approved_at=NOW()"
            " WHERE id=$1", campaign_id, APPROVED, approved_by)


async def claim_for_sending(pool, campaign_id: int) -> bool:
    """把一檔可送出的群發搶下來送。搶得到才回 True。

    為什麼要用「條件式 UPDATE 搶鎖」而不是先讀再寫：兩個人同時按送出、
    或排程與人工同時觸發時，先讀再寫會兩邊都通過檢查然後各送一次——
    顧客收到兩則一樣的訊息，而額度扣兩次。
    這一句 UPDATE 只有一個會成功。

    收 failed 而不只收 approved：送壞的活動必須有路可以重送，否則
    「LINE 那五分鐘剛好在抽風」就等於整檔作廢。重送不會變成重複打擾，
    因為誰已經收到是記在 broadcast_deliveries 裡的，由 send_campaign 把
    那些人排除在這一輪之外；這一句只負責「同一時間只有一個人在送」。
    """
    async with pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE broadcast_campaigns SET status=$2, started_at=NOW()"
            " WHERE id=$1 AND status = ANY($3::text[])",
            campaign_id, SENDING, list(CLAIMABLE))
    return result.endswith(" 1")


async def finish(pool, campaign_id: int, *, error: str = "") -> None:
    """一輪送出結束，結案。

    為什麼數字是從 broadcast_deliveries 現算，而不是由呼叫端把那一輪的
    report.sent／report.failed 傳進來：重送時呼叫端只知道「這一輪送了幾筆」，
    而 campaign 這一列要回答的是「這一檔到底有幾個人收到了」。
    第一輪兩者相同，重送之後就不同了——採用單輪數字的話，一檔
    「先失敗兩人、重送補回來」的活動會顯示成只送出兩人，後台就對不上帳。

    狀態同理，看的是結果不是例外：只要還有人卡在 failed，這一檔就是 failed
    （可重送）；一個都沒卡住才是 sent（結案）。
    被疲勞控制跳過的人不算失敗——那是我們主動決定不打擾他，不是送不出去。
    把 skipped 算成失敗會讓整檔活動變成可重送，然後在下一輪把他再敲一次，
    正好是疲勞控制想避免的事。
    """
    async with pool.acquire() as conn:
        counts = await conn.fetchrow(
            """SELECT count(*) FILTER (WHERE status = $2) AS sent,
                      count(*) FILTER (WHERE status = $3) AS failed
                 FROM broadcast_deliveries WHERE campaign_id = $1""",
            campaign_id, DELIVERY_OK, DELIVERY_FAILED)
        sent, failed = counts["sent"], counts["failed"]
        # 沒有新的例外訊息時，仍然要讓後台那一行看得出「這一檔沒送完」。
        note = error or (
            f"{failed} 人沒有送達，這一檔可以重新送出（只會補沒收到的人）。"
            if failed else "")
        await conn.execute(
            """UPDATE broadcast_campaigns
                  SET status=$2, sent_count=$3, failed_count=$4,
                      -- 欄名就叫 last_error：重送成功不代表上一次的失敗沒發生過，
                      -- 所以只覆寫、不清空。後台那一行是失敗痕跡唯一還看得到的地方，
                      -- 清掉就變成「假裝沒發生過」。
                      last_error=COALESCE($5::text, last_error), finished_at=NOW()
                WHERE id=$1""",
            campaign_id, FAILED if (error or failed) else SENT, sent, failed,
            note[:1000] or None)


async def cancel(pool, campaign_id: int, reason: str) -> None:
    """取消。

    還沒開始送的可以取消——已經送出去的收不回來，這時候假裝可以取消
    比不能取消更糟。

    `FAILED` 也收：那個狀態的意思是「還有人沒收到、可以重送」，而人有權
    決定不補送了。少了這一條，一檔上次沒送完的活動會永遠停在待辦清單上，
    既送不完也關不掉——而清單上關不掉的東西最後會被整批忽略，
    連帶讓真的需要處理的那幾檔也沒人看。
    """
    row = await _load(pool, campaign_id)
    if row["status"] not in (DRAFT, APPROVED, FAILED):
        raise BroadcastError(
            f"這一檔已經是「{row['status']}」，送出去的訊息收不回來。")
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE broadcast_campaigns SET status=$2, last_error=$3, finished_at=NOW()"
            " WHERE id=$1", campaign_id, CANCELLED, reason[:1000])


async def recipients_for(pool, campaign_id: int) -> list[dict]:
    """送出當下才解析名單——條件存的是條件，不是當時的人。"""
    row = await _load(pool, campaign_id)
    raw = row["criteria"]
    criteria = segments.Criteria(**(json.loads(raw) if isinstance(raw, str) else raw))
    return await segments.members_in(pool, criteria, limit=MAX_RECIPIENTS_PER_RUN)


async def _load(pool, campaign_id: int) -> dict:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM broadcast_campaigns WHERE id=$1", campaign_id)
    if row is None:
        raise BroadcastError(f"找不到編號 {campaign_id} 的群發。")
    return dict(row)
