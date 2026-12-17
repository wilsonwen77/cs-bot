"""Wave 6 Tier 3c (Wilson 2026-11-08 批「DS保守回答」)：資料真沒時、DS 保守答。

Wave 3 的 no_data_fallback 把顧客推客服、不圓滿。本 module 加一層：
- 紅線題（錢/醫療/訂單/效能）→ 直接回 None、讓 caller 走 no_data_fallback
- 非紅線題 → DS 用「安全客服守則」prompt 答、再過 fact_guard
- fact_guard 不過 → 回 None

業界依據：AeroChat 2026 tiered fallbacks、Intercom Fin LLM 保守兜底。
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Optional

from . import llm
from .config import settings
from .usage_ledger import UsageContext

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# 紅線關鍵字（命中 → 回 None、不給 DS 編造）
# ─────────────────────────────────────────────
_RED_LINE_PATTERNS = {
    "money": re.compile(
        r"(保固期|保固多久|保固幾年|月費|訂閱費|租金|退款|折扣|優惠|"
        r"多少錢|費用|免運門檻|滿額|滿多少|價格|售價)"
    ),
    "medical": re.compile(
        r"(孕婦|懷孕|妊娠|糖尿病|心臟病|高血壓|過敏|副作用|"
        r"失智診斷|失智資格|長照資格|低收入戶|精神疾病|"
        r"吃藥|用藥|抗凝血|開刀|手術|復健)"
    ),
    "order": re.compile(
        r"(訂單號|訂單編號|我的訂單|包裹位置|包裹在哪|追蹤訂單|"
        r"到貨時間|預計送達|物流位置|幾號到|什麼時候到)"
    ),
    "claim": re.compile(
        r"(能治|可以治|治癒|根治|保證.{0,8}(有效|找到|找得到|不走失)|"
        r"一定.{0,8}(有效|找到|不走失)|生髮|活化毛囊)"
    ),
}


def hits_red_line(message: str) -> Optional[str]:
    """回紅線類別（money/medical/order/claim）、沒命中回 None。"""
    if not message:
        return None
    for category, pattern in _RED_LINE_PATTERNS.items():
        if pattern.search(message):
            return category
    return None


# ─────────────────────────────────────────────
# 保守 system prompt（DS 要遵守的守則）
# ─────────────────────────────────────────────
_SYSTEM_PROMPT = """你是 UTTEC 尋易客服小幫手。顧客問的題目我們沒有現成資料、
請用「安全客服守則」答：

嚴格規則（違反就錯）：
1. 禁止編造具體數字：保固期、月費、價格、折扣、庫存、物流日期、電話（只允許公司市話 02-2788-8022）、網址（除 ultra-tag.com / kcwear.co / uttec.com.tw）
2. 禁止醫療宣稱：不說「適合」「可用於」特定疾病/族群（孕婦、糖尿、失智、心臟等）
3. 禁止效能保證：不說「一定」「保證」「能治」「根治」
4. 禁止訂單事實：不告知具體訂單狀態、物流位置、到貨日期
5. 不確定時請說「您可以繼續在這裡留言，或寄 Email：service@uttec.com.tw」，不要自行加入電話
6. 可以答的：通用使用建議、搭配建議、一般常識、產品類別介紹、安全使用提醒
7. 字數 50-200、口吻像客服小幫手、不像教科書
8. 問題明顯非 UTTEC 相關（政治、娛樂、股票）→ 禮貌推辭

輸出：純文字答案（不是 JSON）、繁中。
"""

# ─────────────────────────────────────────────
# fact_guard：延用 Wave 2 的 pattern + 加新規則
# ─────────────────────────────────────────────
_WARRANTY_PERIOD_RE = re.compile(r"保固\s*\d+\s*(年|個月|月|天)")
_MONTHLY_FEE_RE = re.compile(r"(月費\s*\d+|每月\s*\d+\s*元)")
_PRICE_RE = re.compile(r"NT\$\s*\d|USD?\$?\s*\d")
_PHONE_RE = re.compile(r"\b0\d[\d\-\s]{7,}\d\b")
_URL_RE = re.compile(r"https?://[^\s]+")
_GUARANTEE_RE = re.compile(r"(保證|一定能|一定會|絕對|100%|百分之百)")
_ORDER_NUMBER_RE = re.compile(r"(訂單\s*#?\s*[A-Z0-9]{6,}|包裹在.{0,10}(新竹|台北|台中))")

_ALLOWED_PHONES = frozenset({"0227888022"})
_ALLOWED_URL_HOSTS = ("ultra-tag.com", "kcwear.co", "uttec.com.tw")


def fact_guard(text: str) -> tuple[bool, str]:
    """回 (ok, reason)。不過 (ok=False) 則 caller 落 no_data_fallback。"""
    if not text or len(text.strip()) < 20:
        return False, "too_short"
    if len(text) > 350:
        return False, "too_long"
    if _WARRANTY_PERIOD_RE.search(text):
        return False, "invented_warranty_period"
    if _MONTHLY_FEE_RE.search(text):
        return False, "invented_monthly_fee"
    if _PRICE_RE.search(text):
        return False, "contains_price"
    if _GUARANTEE_RE.search(text):
        return False, "contains_guarantee"
    if _ORDER_NUMBER_RE.search(text):
        return False, "contains_order_specifics"
    for m in _PHONE_RE.finditer(text):
        digits = re.sub(r"\D", "", m.group())
        if digits not in _ALLOWED_PHONES:
            return False, f"invented_phone:{m.group()}"
    for m in _URL_RE.finditer(text):
        url = m.group()
        if not any(host in url for host in _ALLOWED_URL_HOSTS):
            return False, f"invented_url:{url[:50]}"
    return True, "ok"


# ─────────────────────────────────────────────
# 主入口
# ─────────────────────────────────────────────
async def open_safe_answer(user_message: str, *,
                            usage_context: UsageContext | None = None,
                            timeout: float = 3.0) -> Optional[str]:
    """Tier 3c 保守兜底：資料真沒時、DS 用通用知識保守答。

    紅線題（錢/醫療/訂單/效能）→ 回 None、讓 caller 走 no_data_fallback。
    非紅線 → DS 答、過 fact_guard、不過回 None。
    """
    if not user_message or not user_message.strip():
        return None
    if usage_context is None:
        return None

    red = hits_red_line(user_message)
    if red:
        logger.info("tier3c skipped (red line: %s): %s", red, user_message[:40])
        return None

    try:
        text = await asyncio.wait_for(
            llm.complete(
                _SYSTEM_PROMPT,
                [{"role": "user", "content": user_message[:500]}],
                model=settings.model_flash,
                max_tokens=300,
                usage_context=usage_context,
                operation="llm_chitchat",
            ),
            timeout=timeout,
        )
    except Exception:
        logger.exception("tier3c DS 失敗")
        return None

    if not text:
        return None

    ok, reason = fact_guard(text)
    if not ok:
        logger.info("tier3c fact_guard 擋: %s | text=%s", reason, text[:80])
        return None

    return text.strip()
