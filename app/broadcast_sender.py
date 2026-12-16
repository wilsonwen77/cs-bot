"""群發的最後一段：真的把訊息送出去。

這個檔案的重點不是「怎麼送」——送出去只是一次 HTTP POST。
重點是**在送出之前有多少道鎖**，因為：

    訊息送出去收不回來。
    輕用量方案每月 200 則、不可加購。
    一個寫錯的分眾條件可以在三秒內把整個月燒光。

所以預設行為是「什麼都不送」，要送必須逐一解開三道鎖：

    1. 帶 apply=True             ——不帶就只印計畫（dry-run）
    2. 給明確的 allow_list        ——空的就拒絕，不是「那就發給全部」
    3. 活動已經被審核過           ——claim_for_sending 搶得到才算

第 2 道是這一刀真正的設計決定。一般系統的做法是「分眾算出誰就發給誰」，
而我們刻意多加一層允許名單並取交集：分眾算出 100 人、允許名單只有 1 人，
就只發那 1 人。這在正常運作時是多餘的，但在「條件寫錯」那一次會救命——
而條件寫錯那一次，正是唯一會出事的那一次。

團隊 2026-09-05 明確保留了「第一則真實推播的收件人由他指定」，
這個模組就是那句話的機械化：沒有他給的名單，程式送不出去。

重送（2026-09-05 異質審查抓到的洞）走的是同一支函式，因為那三道鎖對重送
一樣要成立，而另寫一支「重送邏輯」等於把鎖複製一份，然後其中一份遲早會鬆掉。
重送多的只有一條規則：**已經收到的人不會再收到一次**。這條規則排在 push 之前，
不是靠資料庫那道 UNIQUE 事後補救——訊息送出去收不回來，而重複打擾會導致封鎖，
封鎖不可逆。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import broadcast, members, message_personalize, segments, short_links

logger = logging.getLogger(__name__)

OK = broadcast.DELIVERY_OK
FAILED = broadcast.DELIVERY_FAILED
SKIPPED = broadcast.DELIVERY_SKIPPED

# 重送時，先前已經送達的人被跳過的理由。寫成看得懂的一句話，
# 因為它會直接出現在後台預演表的「原因」欄，回答「他為什麼這次沒收到」。
ALREADY_DELIVERED = "先前那一次已經送達，重送只補沒收到的人。"


@dataclass
class SendReport:
    """一次送出的結果。dry-run 也回同一種結構——
    這樣「預演看到的」與「真的做的」是同一份資料，不會兩邊各說各話。"""

    campaign_id: int
    applied: bool
    planned: int = 0
    sent: int = 0
    failed: int = 0
    skipped: int = 0
    quota_used: int = 0
    details: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"campaign_id": self.campaign_id, "applied": self.applied,
                "planned": self.planned, "sent": self.sent, "failed": self.failed,
                "skipped": self.skipped, "quota_used": self.quota_used,
                "details": self.details}


async def _recent_pushes(pool, tenant_id: int, member_id: int,
                         since_days: int = 7) -> list[datetime]:
    """這個人最近被我們主動打擾的時間。疲勞控制靠它判斷。

    只算主動推播、不算顧客自己來講話——顧客愛聊天不該害他收不到通知。

    來源是 member_events 的 push 事件而不是 broadcast_deliveries。原本看送達表，
    只數得到群發；旅程送出去的訊息不寫送達表，於是同一個人可以同一天收到
    群發一則加旅程三則，而兩支程式各自都覺得自己守規矩。改看事件表之後
    兩邊數的是同一件事，因為群發送出時本來就會補一筆 push 事件。
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT occurred_at FROM member_events
                WHERE member_id = $1 AND tenant_id = $2 AND event_type = $3
                  AND occurred_at >= NOW() - ($4 * INTERVAL '1 day')
                ORDER BY occurred_at DESC""",
            member_id, tenant_id, members.PUSH, since_days)
    return [r["occurred_at"] for r in rows]


async def _record(pool, campaign_id: int, member_id: int, status: str,
                  reason: str = "") -> None:
    """逐筆留痕，一人一列（UNIQUE campaign_id, member_id）。

    衝突時要「更新」而不是「什麼都不做」：重送時同一個人本來就會有舊的一列，
    而那一列如果永遠停在 failed，就會發生比重複更糟的事——第三次重送時，
    程式從這張表看不出他其實已經收到了，於是又推一次。
    改成更新之後，這張表講的是「他目前的狀態」，而重送的排除名單讀的就是它。

    但 status 已經是 ok 的那一列不准被改回去（DO UPDATE 的 WHERE）：
    訊息送出去收不回來，所以「他收到了」這件事是不可逆的事實。
    程式上游若有 bug 想把它降級成 failed 或 skipped，資料庫這裡會拒絕——
    因為那一改的下一步就是把已經收到的人再打擾一次，而重複打擾會導致封鎖。
    """
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO broadcast_deliveries (campaign_id, member_id, status, reason)
               VALUES ($1, $2, $3, $4)
               ON CONFLICT (campaign_id, member_id) DO UPDATE
                  SET status = EXCLUDED.status, reason = EXCLUDED.reason,
                      delivered_at = NOW()
                WHERE broadcast_deliveries.status <> $5""",
            campaign_id, member_id, status, reason[:500] or None, OK)


async def _already_delivered(pool, campaign_id: int) -> set[int]:
    """這一檔已經真的收到訊息的人。

    重送必須讀它——UNIQUE (campaign_id, member_id) 擋得住「同一列被寫兩次」，
    但擋不住「同一個人被推兩次」：push 發生在寫入之前，而衝突時資料庫是
    安靜地處理掉那一列，訊息早就出去了。所以那道約束幫的是帳面一致，
    真正的防重複要在送出之前、在這裡做掉。
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT member_id FROM broadcast_deliveries"
            " WHERE campaign_id = $1 AND status = $2", campaign_id, OK)
    return {r["member_id"] for r in rows}


async def send_campaign(pool, campaign_id: int, *, allow_list: list[str],
                        apply: bool = False, push=None,
                        access_token: str = "", now: datetime | None = None,
                        max_per_day: int = 1, max_per_week: int = 3) -> SendReport:
    """送出一檔群發。

    allow_list：明確准許收到這則訊息的 LINE userId。**不可為空**——
        空的時候不是「發給全部」而是拒絕，因為「忘記填」與「故意要發給全部」
        在程式裡長得一模一樣，而猜錯的代價是不可逆的。
    apply：False（預設）只回計畫，一則都不送、一列都不寫。
    push：注入的送出函式 async (user_id, messages, token) -> bool。
        注入而不是直接呼叫 line_channel.push，是為了讓測試能證明
        「dry-run 真的沒送」——測試餵一個會記錄呼叫次數的假函式，
        然後斷言那個次數是 0。直接呼叫的話，我們只能相信註解。

    對同一檔活動再呼叫一次就是重送（活動要處在 failed，也就是上一輪還有人沒收到）。
    重送與第一次走同一段程式，差別只有一個：已經收到的人不會再收到。
    """
    if not allow_list:
        raise broadcast.BroadcastError(
            "沒有指定收件人。這不是「發給全部」的意思——"
            "群發送出去收不回來，所以必須明確列出誰可以收到。")

    plan = await broadcast.preview_campaign(pool, campaign_id)
    row = await broadcast._load(pool, campaign_id)
    messages = plan["messages"]

    # 分眾結果與允許名單取交集。順序是「先分眾、再過濾」而不是反過來：
    # 允許名單裡可能有已經封鎖我們的人，而分眾已經把他們排除了。
    recipients = await broadcast.recipients_for(pool, campaign_id)
    allowed = set(allow_list)
    targets = [r for r in recipients if r["external_user_id"] in allowed]

    report = SendReport(campaign_id=campaign_id, applied=apply, planned=len(targets))

    # 這一檔先前已經送達的人，一律排除在這一輪之外。
    #
    # 這一段只在重送時才有作用，而重送是這個檔案裡最危險的一條路：
    # 訊息送出去收不回來，重複打擾會導致封鎖，而封鎖是不可逆的——
    # 為了補送一個沒收到的人，把已經收到的兩個人再敲一次，是穩賠的交易。
    # 所以排除發生在 push 之前，而不是靠資料庫那道 UNIQUE 事後補救。
    #
    # 排除的人仍然進 details 並算進 skipped：後台預演表要答得出
    # 「他這次為什麼沒有在名單裡」，而 planned 保持「這一輪處理到的人數」，
    # 讓「planned − skipped ＝ 真的會送幾則」這個算式在重送時仍然成立。
    delivered = await _already_delivered(pool, campaign_id)
    pending = []
    for target in targets:
        if target["id"] in delivered:
            report.skipped += 1
            report.details.append({"external_user_id": target["external_user_id"],
                                   "status": SKIPPED, "reason": ALREADY_DELIVERED})
        else:
            pending.append(target)

    if not apply:
        # dry-run：把每個人會怎麼被處理算一遍，但不送、不寫。
        # 算得跟真的一樣重要——預演與實際不一致的預演，比沒有預演更危險。
        for target in pending:
            skip, reason = await _fatigue_verdict(
                pool, row["tenant_id"], target["id"], now, max_per_day, max_per_week)
            report.details.append({
                "external_user_id": target["external_user_id"],
                "status": SKIPPED if skip else "would_send",
                "reason": reason})
            if skip:
                report.skipped += 1
        report.quota_used = 0
        logger.info("群發預演 campaign=%s 計畫 %s 人、其中 %s 人會被跳過",
                    campaign_id, report.planned, report.skipped)
        return report

    # 真的要送了。搶鎖——搶不到代表別人正在送或已經送完，這時候什麼都不做。
    if not await broadcast.claim_for_sending(pool, campaign_id):
        raise broadcast.BroadcastError(
            f"這一檔目前是「{row['status']}」，只有已審核或上一次沒送完的才送得出去；"
            "若是別人正在送，請等它結束。")

    # 品牌名稱一檔問一次就好，不必每個收件人問一遍。
    async with pool.acquire() as conn:
        brand_name = await conn.fetchval(
            "SELECT name FROM tenants WHERE id = $1", row["tenant_id"])

    if push is None:
        from .channels.line_channel import _post as line_post

        async def push(user_id: str, msgs: list[dict], token: str) -> bool:
            return await line_post("/message/push", {"to": user_id, "messages": msgs}, token)

    for target in pending:
        member_id = target["id"]
        skip, reason = await _fatigue_verdict(
            pool, row["tenant_id"], member_id, now, max_per_day, max_per_week)
        if skip:
            await _record(pool, campaign_id, member_id, SKIPPED, reason)
            report.skipped += 1
            report.details.append({"external_user_id": target["external_user_id"],
                                   "status": SKIPPED, "reason": reason})
            continue
        # 每個人各自代入一次。沒有這一步，寫了 {{會員姓名}} 的稿子會原樣送出去，
        # 顧客看到的是「您好，{{會員姓名}}」——比沒有個人化更糟，而且在測試
        # 環境不容易發現，因為預覽看的是稿子本身。
        # render 失敗就送原稿：少一個名字是小事，整檔發不出去是大事。
        try:
            personal = message_personalize.render(messages, {
                "display_name": target.get("display_name"),
                "brand_name": brand_name,
                "join_source": target.get("join_source"),
            })
        except Exception:
            logger.warning("個人化失敗，改送原稿 campaign=%s", campaign_id, exc_info=True)
            personal = messages

        # 自家短網址換成他的專屬版本，這樣點下去才知道是誰點的——
        # 而「誰點過這檔活動」正是下一檔分眾要用的條件。
        # 同樣失敗就送原稿：認不出點擊是統計問題，發不出訊息是顧客問題。
        try:
            personal = await short_links.personalise(pool, personal, member_id)
        except Exception:
            logger.warning("連結個人化失敗，改送原連結 campaign=%s", campaign_id,
                           exc_info=True)

        try:
            ok = await push(target["external_user_id"], personal, access_token)
        except Exception as exc:
            # 一個人送失敗不該讓其他人也收不到——這是群發，不是交易。
            logger.warning("群發單筆送出失敗 campaign=%s", campaign_id, exc_info=True)
            ok, exc_text = False, f"{type(exc).__name__}: {exc}"
        else:
            exc_text = ""
        if ok:
            await _record(pool, campaign_id, member_id, OK)
            # 也記進會員事件流。送達表回答「這一檔發給誰」，事件流回答
            # 「這個人身上發生過什麼」——後者是一人一頁的時間軸與貼標規則
            # 讀的地方，而「他上個月收過三則推播」正是判斷該不該再發的依據。
            await members.record_event(
                pool, tenant_id=row["tenant_id"], channel="line",
                external_user_id=target["external_user_id"],
                event_type=members.PUSH, source=f"campaign:{campaign_id}",
                channel_account_id=row["channel_account_id"])
            report.sent += 1
            report.quota_used += 1
            report.details.append({"external_user_id": target["external_user_id"],
                                   "status": OK})
        else:
            await _record(pool, campaign_id, member_id, FAILED, exc_text or "LINE API 回報失敗")
            report.failed += 1
            report.details.append({"external_user_id": target["external_user_id"],
                                   "status": FAILED, "reason": exc_text})

    # 結案由 broadcast.finish 依 broadcast_deliveries 的現況判定，這裡不傳這一輪的
    # 計數：重送時「這一輪送了幾筆」與「這一檔有幾人收到」不是同一個數字，
    # 而後台看的是後者。狀態也一樣——還有人卡在 failed 就不是「完成」。
    await broadcast.finish(pool, campaign_id)
    logger.info("群發這一輪結束 campaign=%s 送出 %s、失敗 %s、跳過 %s",
                campaign_id, report.sent, report.failed, report.skipped)
    return report


async def _fatigue_verdict(pool, tenant_id: int, member_id: int, now: datetime | None,
                           max_per_day: int, max_per_week: int) -> tuple[bool, str]:
    """要不要跳過這個人，以及人看得懂的理由。

    理由一定要留下來：之後「為什麼他沒收到」這個問題一定會被問，
    而 broadcast_deliveries 的 reason 欄是唯一答得出來的地方。
    """
    contacts = await _recent_pushes(pool, tenant_id, member_id)
    return message_personalize.should_skip(
        contacts, now or datetime.now(timezone.utc),
        max_per_day=max_per_day, max_per_week=max_per_week)
