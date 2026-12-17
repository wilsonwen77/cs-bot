"""Runtime LLM 潤稿：把公告體罐頭改寫成客服口吻，事實鎖，失敗 fallback 原罐頭。

Wilson 2026-11-06 A2 拍板公告體 intent 經 DeepSeek 潤稿；2026-11-09
Bot-first 再加入產品介紹。事實守衛鎖金額/連結/數字/
型號/字數/新增禁令、超時或失敗回原罐頭。

紅線：本模組只潤「既有罐頭文字」、不潤「顧客原文」；customer_card 千問
走本機 Ollama 的紅線（顧客原文不出網）不受影響。
"""
from __future__ import annotations

import asyncio
import logging
import re

from collections import OrderedDict
from uuid import uuid4

from . import llm
from .usage_ledger import UsageContext, UsageContextRequired

logger = logging.getLogger(__name__)


# Wilson 2026-11-12 Wave 8.2：reply_rewriter 內建 LRU cache。
# HUMANIZE_INTENTS 的 canned 罐頭文字由 line_menu 寫死、潤色結果穩定、同 (intent, raw)
# 第二次起直接回傳、warranty 線上實測可從 2.58s → <0.01s。
# 紅線（對齊 app/cache.py 兩紅線精神）：
#   1. 只快取「fact_guard 通過」的潤色，超時/LLM 例外/空字串/事實守衛未過一律
#      fallback 原罐頭、永不寫入 cache（避免把幻覺或失敗結果永久保存）。
#   2. Key 用 (intent_key, raw)、不綁 tenant：因為 raw 已含 tenant-specific 罐頭
#      內容（line_menu 依 tenant 載不同罐頭）、分開 tenant 的罐頭自然 key 不同。
_REWRITE_CACHE: "OrderedDict[tuple[str, str], str]" = OrderedDict()
_REWRITE_CACHE_MAXSIZE = 256


# 潤稿白名單：公告體或產品介紹會走 LLM 潤稿；其他題目直接用原罐頭。
#
# Wave 0（A2、2026-11-06）：5 條公告體 intent。
# Wave 1（2026-11-07）：擴 7 條（Wilson 命令「所有新 intent 100% 像人話」）——
#   - warranty / privacy_data_safety / battery_lifespan / cleaning / monthly_fee（B 類 5 大黑洞）
#   - trust_proof / trial_refund（D 類 2 條信任話術、同業有 UT 沒的空白）
HUMANIZE_INTENTS = frozenset({
    # Bot-first：產品介紹先保留完整事實，再由 DS 改成自然客服口吻。
    "product",
    # Wave 0 (A2)
    "quote_family",
    "app_download",
    "spec",
    "purchase_location",
    "app",
    # Wave 1 (B 類 5 大黑洞)
    "warranty",
    "privacy_data_safety",
    "battery_lifespan",
    "cleaning",
    "monthly_fee",
    # Wave 1 (D 類 2 條信任話術)
    "trust_proof",
    "trial_refund",
})


# 事實守衛的正則
_PRICE_RE = re.compile(r"NT\$[\d,]+")
_URL_RE = re.compile(r"https?://[^\s）)]+")
# 阿拉伯數字 + 單位：22 cm、3.5 kg、1.5 年 等
_NUMBER_UNIT_RE = re.compile(
    r"\d+(?:[.,]\d+)?(?:\s*[-～~至到]\s*\d+(?:[.,]\d+)?)?\s*"
    r"(?:cm|kg|mm|公分|公斤|毫米|年半|年|個月|月|小時|分鐘|元)"
)
# 中文數字 + 單位：一年半、兩個月、半年 等（規格體常用）
_CHINESE_NUMBER_UNIT_RE = re.compile(
    r"[一二三四五六七八九十兩半]+(?:年半|年|個月|月|週|小時|分鐘|天)"
)
# 品牌字串：只檢查 raw 裡有的才要求 rewritten 保留
_BRAND_TERMS = (
    "Ultra Tag",
    "尋易",
    "康澄國際",
    "UTTEC",
    "AI 智慧定位鞋墊",
    "AI智慧定位鞋墊",
    "kcwear.co",
    "ultra-tag.com",
)


_SYSTEM_PROMPT = """你是 UT 尋易的客服潤稿員。使用者會給你一段「原罐頭回覆」，請改寫成口語、友善、像真人客服在打字的版本。

嚴格規則（違反任一條就是失敗）：
1. 所有 NT$ 金額必須原樣保留（例如 NT$3,960 不能寫成 3960 或 NT$3960）
2. 所有 https:// 或 http:// 的網址必須原樣保留、不能縮短、不能改網域
3. 所有尺寸/公分/公斤/年份數字必須原樣保留（例如 22～24 cm 不能寫成 22-24 cm）
4. 不能新增原罐頭沒有的金額或網址
5. 不能新增原罐頭沒有的產品宣稱（療效、保證、促銷、折扣）
6. 字數在原文的 ±50% 內

寫作方向：
- 口吻像客服小幫手、不像公告或資訊板
- 可以加「嗨～」「可以直接點這個連結」「有問題再跟我說」這類口語
- 原文有 emoji 的保留、原文沒 emoji 的可加 1-2 個適合的
- 保留原文的選項提示（例如「您還想看 APP 功能或使用步驟嗎？」）
- 只回潤稿結果、不要加前言、不要加後記、不要解釋你做了什麼

原罐頭回覆："""


def fact_guard(raw: str, rewritten: str) -> tuple[bool, str]:
    """檢查潤稿 rewritten 是否保留 raw 的所有事實。

    回傳 (ok, reason)。ok=True 代表通過；ok=False 代表失敗，reason 指出哪條違反。
    任何一條不過都要 fallback 原罐頭（寧願公告體、不要幻覺）。
    """
    # 1. 金額鎖：raw 的每個 NT$xxx 都要原字串出現在 rewritten
    raw_prices = _PRICE_RE.findall(raw)
    for price in raw_prices:
        if price not in rewritten:
            return False, f"missing_price:{price}"

    # 2. 連結鎖：raw 的每個 URL 都要原字串出現在 rewritten
    raw_urls = _URL_RE.findall(raw)
    for url in raw_urls:
        if url not in rewritten:
            return False, f"missing_url:{url[:60]}"

    # 3. 數字+單位鎖（阿拉伯數字）
    raw_numbers = _NUMBER_UNIT_RE.findall(raw)
    for number in raw_numbers:
        if number not in rewritten:
            return False, f"missing_number:{number}"

    # 3b. 中文數字+單位鎖（一年半、半年、兩個月 等）
    raw_chinese_numbers = _CHINESE_NUMBER_UNIT_RE.findall(raw)
    for number in raw_chinese_numbers:
        if number not in rewritten:
            return False, f"missing_number:{number}"

    # 4. 品牌字串鎖
    for brand in _BRAND_TERMS:
        if brand in raw and brand not in rewritten:
            return False, f"missing_brand:{brand}"

    # 5. 字數鎖（±50%）
    raw_len = len(raw)
    rewritten_len = len(rewritten)
    if raw_len > 0:
        ratio = rewritten_len / raw_len
        if ratio < 0.5 or ratio > 1.5:
            return False, f"length_out_of_range:{rewritten_len}/{raw_len}"

    # 6. 新增金額/連結禁令
    rewritten_prices = _PRICE_RE.findall(rewritten)
    for price in rewritten_prices:
        if price not in raw:
            return False, f"extra_price:{price}"
    rewritten_urls = _URL_RE.findall(rewritten)
    for url in rewritten_urls:
        if url not in raw:
            return False, f"extra_url:{url[:60]}"

    return True, "ok"


async def rewrite(
    raw: str,
    intent_key: str,
    *,
    usage_context: UsageContext | None,
    timeout: float = 5.0,
) -> str:
    """把公告體罐頭 raw 潤成客服口吻。

    失敗 / 超時 / 事實守衛未過 → 回 raw 原罐頭。顧客永遠拿得到答案。

    - intent_key 不在白名單 → 回 raw、不潤
    - usage_context 為 None（暖機、後台試問）→ 回 raw、不計費
    - LLM 超時或拋例外 → log 後回 raw
    - LLM 回空字串 → 回 raw
    - 事實守衛未過 → log 後回 raw
    """
    if intent_key not in HUMANIZE_INTENTS:
        return raw
    if usage_context is None:
        return raw
    if not raw or not raw.strip():
        return raw

    # Wave 8.2 LRU cache 查命中：同 (intent, raw) 第二次起直接回、省 LLM 呼叫。
    cache_key = (intent_key, raw)
    cached = _REWRITE_CACHE.get(cache_key)
    if cached is not None:
        _REWRITE_CACHE.move_to_end(cache_key)
        return cached

    try:
        rewritten = await asyncio.wait_for(
            llm.complete(
                system=_SYSTEM_PROMPT,
                messages=[{"role": "user", "content": raw}],
                temperature=0.4,
                max_tokens=400,
                usage_context=usage_context,
                operation="llm_rewrite",
            ),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        logger.info(
            "reply_rewriter timeout intent=%s timeout=%.1fs", intent_key, timeout
        )
        return raw
    except Exception:
        logger.exception("reply_rewriter LLM call failed intent=%s", intent_key)
        return raw

    if not rewritten or not rewritten.strip():
        logger.info("reply_rewriter empty rewrite intent=%s", intent_key)
        return raw

    ok, reason = fact_guard(raw, rewritten)
    if not ok:
        logger.info(
            "reply_rewriter fact_guard failed intent=%s reason=%s", intent_key, reason
        )
        return raw

    # Wave 8.2 LRU cache 寫入：只有 fact_guard 通過才存（對齊 app/cache.py 紅線一）。
    _REWRITE_CACHE[cache_key] = rewritten
    if len(_REWRITE_CACHE) > _REWRITE_CACHE_MAXSIZE:
        _REWRITE_CACHE.popitem(last=False)
    return rewritten


def _rewrite_cache_clear() -> None:
    """測試用：清空 LRU cache。production code 不呼叫。"""
    _REWRITE_CACHE.clear()


def _rewrite_cache_size() -> int:
    """測試用：回傳 LRU cache 當前 entry 數。production code 不呼叫。"""
    return len(_REWRITE_CACHE)


async def humanize_if_whitelisted(
    text: str,
    intent_key: str,
    *,
    pool,
    tenant_id: int,
    conversation_id: int,
    timeout: float = 5.0,
) -> str:
    """Channel-facing helper：自建 UsageContext 後呼叫 rewrite()。

    捷徑入口（web_channel.py / line_channel.py 的 line_menu 快速回覆）繞過
    ChatCore.handle，自己也要能叫 rewrite。這 helper 封裝 UsageContext 建立
    + 例外處理。pool 為 None 或 UsageContext 建立失敗 → 直接 fallback 原罐頭。
    """
    if intent_key not in HUMANIZE_INTENTS:
        return text
    if pool is None:
        return text
    try:
        uc = UsageContext(
            pool, tenant_id, uuid4(), conversation_id,
            subject_kind="customer_chat",
        )
    except UsageContextRequired:
        return text
    except Exception:
        logger.exception("humanize_if_whitelisted UsageContext build failed")
        return text
    return await rewrite(text, intent_key, usage_context=uc, timeout=timeout)
