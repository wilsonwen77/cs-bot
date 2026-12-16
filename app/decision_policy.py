# -*- coding: utf-8 -*-
"""這一輪要不要照著「上一輪走到哪」調整回答方式（D3 步驟 2b）。

D3 步驟 1、2a 把決策狀態記了下來：顧客的目標、連續停在服務路線第幾輪、
下一步最好做什麼、現在是誰在服務。但沒有人讀它——狀態寫進資料庫，
回答方式一如既往。這一支就是那個讀的人。

**它只決定，不回答。** 兩個通道（LINE、網頁）在自己的流程都判斷完、
準備呼叫 `core.handle` 之前呼叫 `resolve()`，把結果當參數傳進去；
`chat_core` 不自己讀狀態（Codex D3 2b 設計審 #3：讓核心自己去查，
等於多一條看不見的資料庫路徑，測試也沒辦法在不起資料庫的情況下講清楚）。

三件事刻意不做：
  * 不覆寫本輪明確的選單、取消、風險、真人流程——那些分支在通道層就 return 了，
    根本不會走到這裡；`chat_core` 裡的安全規則也排在 policy 判斷之前。
  * 不信任狀態裡的 `service_mode`：那是**上一輪**寫的。真人可能在這兩句話之間
    接手，所以這裡當場再查一次工單（Codex D3 2b 設計審 #4）。
  * `policy=None` 時 `chat_core` 的行為與 2b 之前完全一樣：後台試問、快取暖機、
    沒有 pool 的呼叫端都走這條路。
"""
from __future__ import annotations

from dataclasses import dataclass
import logging

from . import decision_state

logger = logging.getLogger(__name__)

@dataclass(frozen=True)
class Policy:
    """這一輪的調整。全部預設關閉＝行為跟 2b 之前一樣。"""

    skip_menu_fallback: bool = False
    """已經在服務路線上，就不要因為連續閒聊把顧客丟回總選單。"""

    reason: str = "no-state"
    """記 log 用的一句話，說明為什麼是這個結果。"""


# 設計草稿裡還有一條「高意圖捷徑」（狀態說下一步是報價／留資 → 直接走整理文案）。
# 本刀**不做**：Codex r1 Major 實查發現，核心回的那段文案根本不會原樣送到顧客——
# 網頁會覆寫成 offer()、LINE 會在存下核心文案之後另外送一段 offer()。要做就得先定
# 「高意圖要送哪一段文案、走哪一條流程」的契約，那是規格決定不是實作細節，升 團隊。
# 沒有契約就先不做，好過做一個顧客看不到的分支。


def decide(state: decision_state.DecisionState, service_mode: str) -> Policy:
    """純函式：狀態＋現在誰在服務 → 這一輪的調整。

    真人在服務或排隊中就整個讓路：機器人這時候不該有任何「更聰明」的舉動。
    """
    if service_mode != "bot":
        return Policy(reason=f"service_mode={service_mode}")
    # 目標認得出來、而且已經連續停在服務路線上，才算「在服務路線中」。
    # 只有深度沒有目標（顧客一直問不相干的東西）不算——那正是該回總選單的情況。
    # 目標與成熟度會跨越離題保留下來（2a 的規則），所以只看目標會在顧客離題之後
    # 還以為他在服務路線上（Codex r1 Major 的同一族問題）：深度歸零就是離開了。
    on_route = state.route_depth > 0 and state.current_goal not in ("", "unknown")
    return Policy(
        skip_menu_fallback=on_route,
        reason=f"depth={state.route_depth} goal={state.current_goal or '-'} action={state.next_best_action}",
    )


async def resolve(pool, conversation_id: int | None) -> Policy | None:
    """讀狀態、當場查工單、決定這一輪怎麼調整。

    回 `None` 代表「沒有可用的狀態」（沒有 pool、沒有對話 id、或讀取失敗），
    呼叫端把 `None` 原樣傳給 `core.handle`，核心就走 2b 之前的行為。
    讀取失敗只記 log 不往上拋：決策狀態是加分項，壞掉不可以讓顧客收不到回覆。
    """
    if pool is None or conversation_id is None:
        return None
    try:
        async with pool.acquire() as conn:
            state = await decision_state._load(conn, conversation_id)
            # strict：查不到工單就讓這裡整個失敗、回 None＝這一輪照舊。
            # 記狀態時「查不到」可以先當 bot（只是少記一輪），但拿來改變回答不行。
            mode = await decision_state._service_mode(conn, conversation_id, strict=True)
    except Exception:
        logger.exception("決策政策讀取失敗，這一輪照舊 conversation_id=%s", conversation_id)
        return None
    policy = decide(state, mode)
    logger.debug("決策政策 conversation_id=%s %s", conversation_id, policy.reason)
    return policy
