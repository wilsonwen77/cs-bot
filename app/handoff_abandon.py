"""背景掃描：把『被勸轉真人後放棄』的對話補成工單，讓客服在工作台看得到、
可主動用 LINE 再接觸。

背景（實測）：轉真人被 offer 後，顧客若不點確認、也不留聯絡方式就人間蒸發——正式庫
近 14 天 183 人停在 confirm、100% 之後再無下文（見 handoff_flow.offer 註解）。這些狀態
有 24h TTL，但清理靠『顧客下一則訊息』觸發，而放棄者不會回來，所以永遠不被清、也永遠
不被看見：客服端可能從頭到尾不知道這個人來過。

這支迴圈補上那一段：過期即建單（reason=abandoned_offer），但**不個別寄信**——一天可能
十幾張，個別寄信會灌爆客服信箱；工作台就是客服作業處，放棄單在那裡看得到即可（團隊
2026-10-01 裁示：全建單）。建單後把 flow 終結成 idle，避免下一輪重複建單（create_handoff
本身也對『同顧客未結單』去重，兩層保險）。

只處理『剛過期』的近窗（now−TTL−grace ~ now−TTL），不回溯遠古歷史，避免首跑一次灌爆。
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import logging

from .handoff_flow import FLOW_TTL_SECONDS, is_expired
from .service_hours import TAIPEI

logger = logging.getLogger(__name__)

# 工單 reason：對應 admin.HANDOFF_REASON_LABELS 的中文標籤。
# 兩種放棄分開標，別把最該優先的人降級（2026-10-01 非作者審查 Major #2）：
# - 主動要真人（reason=user_request/contact_start，含已進 line_waiting_agent 等待——
#   該步在 line_channel 設 reason=user_request，故以 reason 判即可涵蓋，不需脆弱地比對 step 字串）
#   ＝「要過真人卻沒接通」，最該優先。
# - 被勸轉的軟原因（confirm 等：low_confidence/high_risk…）＝「被勸轉後未回覆」。
ABANDON_OFFER_REASON = "abandoned_offer"          # 被勸轉後未回覆
ABANDON_REQUESTED_REASON = "abandoned_requested"  # 主動要真人卻未接通
_REQUESTED_REASONS = ("user_request", "contact_start")
# 掃描間隔。放棄是隔夜等級的事，不需要秒級即時；30 分鐘一輪足夠。
DEFAULT_INTERVAL_SEC = 30 * 60
# 首跑最多回溯多久內『剛過期』的（不含更早的歷史）。2 天＝容許掃描曾停擺一陣子後補上，
# 又不至於把幾週前的 183 筆歷史一次全補單。
DEFAULT_GRACE_SEC = 2 * 24 * 3600
CODE_ABANDON_TICKETED = "HANDOFF_ABANDON_TICKETED"


async def sweep_once(store, *, now: _dt.datetime | None = None,
                     ttl_s: int = FLOW_TTL_SECONDS, grace_s: int = DEFAULT_GRACE_SEC) -> int:
    """掃一輪：把近窗內『過期未完成』的 offered 流程補成工單並終結。回傳補了幾張。"""
    now = now or _dt.datetime.now(TAIPEI)
    not_after = now - _dt.timedelta(seconds=ttl_s)            # 只抓已過期
    not_before = now - _dt.timedelta(seconds=ttl_s + grace_s)  # 不回溯遠古
    candidates = await store.find_abandoned_offer_flows(not_before, not_after)
    count = 0
    for c in candidates:
        state = c["state"]
        # 權威複判：SQL 的窗只是縮小掃描範圍，過不過期以 started_at 為準。
        if not is_expired(state, now):
            continue
        orig_reason = state.get("reason", "unknown")
        # 依原始原因分標籤：主動要真人的人不可被標成「只是沒回應勸轉」而遭降級。
        ticket_reason = (ABANDON_REQUESTED_REASON
                         if orig_reason in _REQUESTED_REASONS
                         else ABANDON_OFFER_REASON)
        await store.create_handoff(
            c["conversation_id"], ticket_reason, c.get("lang") or "zh-TW",
            tenant=None, send_notification=False,
        )
        # 終結該 flow，避免下一輪重複建單（get_handoff_flow 見 step=idle 即回 None）。
        # 保留原始 reason 供事後追查，abandoned 旗標標明它是被掃描補的、非顧客走完。
        await store.set_handoff_flow(
            c["conversation_id"],
            {"step": "idle", "reason": orig_reason, "abandoned": True},
        )
        count += 1
    if count:
        logger.info("%s 補了 %d 張『被勸轉真人後放棄』工單（未個別寄信，見工作台）",
                    CODE_ABANDON_TICKETED, count)
    return count


async def abandon_sweep_loop(app, *, interval_seconds: int | None = None) -> None:
    """由 app/main.py 的 lifespan 起。每 interval 秒掃一次。"""
    interval = DEFAULT_INTERVAL_SEC if interval_seconds is None else interval_seconds
    if interval <= 0:
        logger.warning("轉真人放棄掃描未啟動（間隔設為 %s）：放棄的顧客不會被補單", interval)
        return
    logger.info("轉真人放棄掃描啟動：每 %d 秒掃一次近窗過期未完成的 offered 流程", interval)
    while True:
        try:
            await sweep_once(app.state.store)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("轉真人放棄掃描這一輪失敗，下一輪自動重試")
        await asyncio.sleep(interval)
