"""Bot 回覆延遲閘：從收到顧客訊息起算、確保首則回覆距收訊 ≥ 1.5 秒。

Wilson 2026-11-12 拍板：
- 起算點：從收到顧客訊息起算（不是從生成開始）
- 多則連發：第 1 則 ≥ 1.5s、第 2 則起立即（連發不限制）
- 真人客服接管後：不延遲
- 已超過 1.5s 的生成：立即發、不加碼

目的：讓 bot 不要秒回、符合 Voice Guide「好朋友不秒回」調性。
"""
from __future__ import annotations

import asyncio
import contextvars
import time

MIN_RESPONSE_SECONDS = 1.5

# webhook 入口 set 收訊 timestamp(wall clock seconds)、下游 reply/send 讀取
WEBHOOK_RECEIVED_AT: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "WEBHOOK_RECEIVED_AT", default=None
)


def seconds_to_wait(received_at: float, now: float | None = None) -> float:
    """計算距收訊還差多久才滿 MIN_RESPONSE_SECONDS。

    received_at: 收到顧客訊息的 unix timestamp（秒）
    now: 目前時間、預設 time.monotonic 不合、要用 time.time（因 received_at 是 wall clock）
    回傳：0 代表可立刻發；>0 代表還要等 N 秒
    """
    current = time.time() if now is None else now
    elapsed = current - received_at
    remain = MIN_RESPONSE_SECONDS - elapsed
    return max(0.0, remain)


async def ensure_min_latency(received_at: float, *, is_handoff: bool = False) -> float:
    """在首則 bot 回覆發送前呼叫、必要時 await sleep 到滿 1.5s。

    is_handoff=True 時直接 return、不延遲（真人客服接管場景）。
    回傳：實際 sleep 的秒數（供測試 / 觀測）。
    """
    if is_handoff:
        return 0.0
    wait = seconds_to_wait(received_at)
    if wait > 0:
        await asyncio.sleep(wait)
    return wait


async def maybe_delay_from_context(*, is_handoff: bool = False) -> float:
    """從 WEBHOOK_RECEIVED_AT ContextVar 讀收訊時間、必要時延遲。

    - 未 set（webhook 未進此流程）→ 立刻 return、不延遲
    - 已 set 一次後、本 context 下重複呼叫仍會延遲 → 呼叫端自行判斷首則
      （一般用法：延遲後 clear 或 set None、避免第 2 則重複等）
    """
    received = WEBHOOK_RECEIVED_AT.get()
    if received is None:
        return 0.0
    waited = await ensure_min_latency(received, is_handoff=is_handoff)
    # 延遲一次後清掉、連發第 2 則起立即（Wilson 2026-11-12）
    WEBHOOK_RECEIVED_AT.set(None)
    return waited
