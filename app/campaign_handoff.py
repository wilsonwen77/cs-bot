"""把中獎名單與生日名單交到發送路徑上。

`lottery.result()` 產得出中獎者，`birthdays.plan_greetings()` 產得出祝福名單，
但沒有任何程式把它們交給 `broadcast_sender`——所以到目前為止，通知中獎者
唯一的辦法是人工把名單抄過去。抄名單這件事，抄錯一個人是不可逆的。

## 為什麼不能直接把名單塞進活動

`broadcast.create_campaign` 存的是**分眾條件**不是名單，理由寫在它的
docstring 裡：名單會過期（有人這期間封鎖了、有人剛加入），條件不會，
所以送出那一刻才重新解析，發給的才是當下真的符合的人。

這個設計對兩份名單造成兩個**不同**的問題，也因此有兩個不同的正解：

    中獎者是隨機抽出來的特定幾個人。沒有任何條件能重現他們——
    「條件」在這裡不存在。所以做法是**給他們貼一個標籤**，讓那份名單
    變成一個條件（has_tag）。標籤本身也是這個系統的分眾語言，
    貼完之後還能做後續：下一檔抽獎排除中過獎的人、只發給中獎者的兌獎提醒。

    生日反而是最適合用條件表達的東西——「今天生日的人」每年都成立。
    用標籤的話一年會長出 365 個垃圾標籤，而且明年全錯。所以生日走條件，
    需要的是 `segments.Criteria` 認得「生日是這一天」。

## 這裡不送任何訊息

兩支函式都只建**草稿**。草稿不佔額度、不碰顧客，而且要走完既有的三道鎖
（審核、明確的 allow_list、狀態正確）才送得出去。團隊 保留了第一則
真實推播的收件人指定權，這個模組沒有、也不會有繞過那件事的路徑。
"""
from __future__ import annotations

import datetime as _dt
import logging

from . import broadcast, lottery, member_tags, segments

logger = logging.getLogger(__name__)

# 中獎者標籤的字首。固定字首讓「所有中過獎的人」查得到（any_tags 前綴掃描
# 目前做不到，但至少人看得懂、而且下一檔抽獎可以用 none_tags 排除特定一場）。
WINNER_TAG_PREFIX = "lottery-winner"


def winner_tag_slug(lottery_slug: str) -> str:
    """一場抽獎一個標籤。

    帶場次而不是共用一個「中獎者」標籤：共用的話，第二場抽獎會把第一場的
    中獎者一起撈進來，而那正是「只發給這次中獎的人」最需要避免的事。
    """
    return f"{WINNER_TAG_PREFIX}-{lottery_slug}"


async def tag_winners(pool, lottery_id: int) -> dict:
    """給中獎者貼上這場抽獎的標籤。回傳 {tag_slug, tagged, skipped}。

    封鎖過我們的人不貼：他們收不到訊息，貼了只會讓「這場有幾個人要通知」
    這個數字每次都偏高，而偏高的數字沒有人查得出原因。他們仍然在
    `lottery_winners` 裡（中獎是事實，不因為封鎖而消失），只是不進通知名單。

    冪等：`member_tags.attach` 重複貼不報錯，所以這一支可以安全地重跑——
    「我剛剛是不是已經按過了」是一定會發生的疑問。
    """
    outcome = await lottery.result(pool, lottery_id)
    if outcome["draw"] is None:
        raise lottery.LotteryError(
            "這一場還沒有開獎，沒有中獎者可以通知。")

    tenant_id = outcome["lottery"]["tenant_id"]
    slug = winner_tag_slug(outcome["lottery"]["slug"])
    await member_tags.create_tag(
        pool, tenant_id=tenant_id, slug=slug,
        name=f"中獎：{outcome['lottery']['name']}", category="campaign")

    tagged, skipped = 0, 0
    for winner in outcome["winners"]:
        if winner.get("is_blocked"):
            skipped += 1
            continue
        await member_tags.attach(
            pool, member_id=winner["member_id"], tag_slug=slug,
            source=f"lottery:{outcome['lottery']['slug']}")
        tagged += 1

    logger.info("中獎者貼標 lottery=%s tag=%s 貼了 %s 人、跳過 %s 人",
                lottery_id, slug, tagged, skipped)
    return {"tag_slug": slug, "tagged": tagged, "skipped": skipped}


async def campaign_for_winners(pool, lottery_id: int, *, messages: list[dict],
                               created_by: str, channel_account_id: int = 0) -> dict:
    """替一場抽獎的中獎者建一份**草稿**活動。回傳 {campaign_id, tag_slug, tagged}。

    先貼標再建活動，順序不能反：活動存的是條件，而那個條件（有這個標籤的人）
    在標籤貼上之前對不到任何人。反過來做的話，會得到一份看起來正常、
    但預覽出來 0 人的活動——而 0 人與「還沒貼標」在畫面上長得一樣。
    """
    result = await tag_winners(pool, lottery_id)
    outcome = await lottery.result(pool, lottery_id)
    tenant_id = outcome["lottery"]["tenant_id"]

    campaign_id = await broadcast.create_campaign(
        pool, tenant_id=tenant_id,
        name=f"中獎通知：{outcome['lottery']['name']}",
        criteria=segments.Criteria(tenant_id=tenant_id,
                                   has_tag=result["tag_slug"],
                                   channel_account_id=channel_account_id),
        messages=messages, created_by=created_by,
        channel_account_id=channel_account_id)
    logger.info("已建中獎通知草稿 lottery=%s campaign=%s", lottery_id, campaign_id)
    return {"campaign_id": campaign_id, **result}


async def campaign_for_birthdays(pool, *, tenant_id: int, on: _dt.date,
                                 messages: list[dict], created_by: str,
                                 channel_account_id: int = 0) -> int:
    """替某一天生日的人建一份**草稿**活動。回傳 campaign_id。

    走條件而不是貼標（見檔頭）。條件存的是月與日，所以這份活動即使隔天才送、
    或明年重複使用，挑到的都是「那一天生日的人」——而不是今天被貼過標的那批。

    `on` 的年份不會被存進條件裡：只存月日是 sql/036 的決定（不持有年齡），
    而生日祝福本來也只關心月日。
    """
    campaign_id = await broadcast.create_campaign(
        pool, tenant_id=tenant_id,
        name=f"生日祝福：{on.month} 月 {on.day} 日",
        criteria=segments.Criteria(tenant_id=tenant_id,
                                   birth_month=on.month, birth_day=on.day,
                                   channel_account_id=channel_account_id),
        messages=messages, created_by=created_by,
        channel_account_id=channel_account_id)
    logger.info("已建生日祝福草稿 tenant=%s 日期=%s-%s campaign=%s",
                tenant_id, on.month, on.day, campaign_id)
    return campaign_id
