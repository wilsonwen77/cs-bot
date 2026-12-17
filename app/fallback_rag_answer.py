"""Tier 3b：沒命中題庫的題、用 DS 根據檢索 chunks 口語答一次。

Wilson 2026-11-07 Wave 2 B3 拍板：Wave 1 擴題庫 + 潤稿後、題庫外的問題仍走
branded_service_redirect 套話（「請直接說您的需求」）。本模組攔截
chat_core line 802（檢索低分單輪）+ line 897（LLM 答不出單輪）兩處、
先叫 DS 用檢索 chunks 口語答一次、過 fact_guard 才回、否則回 None 讓
chat_core 落原套話。

紅線：
- 只用傳進來的 context_block、不自己發查詢
- fact_guard 嚴格：禁編保固期、價格、連結、未授權電話
- 超時 3s、失敗一律回 None（顧客仍拿得到套話答案）
- 連續閒聊線（chat_core 611/751/781/883）不攔
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Optional

from . import llm
from .usage_ledger import UsageContext

logger = logging.getLogger(__name__)


# 事實鎖：禁止 DS 新增這些東西（因為是現生、不比對原罐頭）
_PRICE_RE = re.compile(r"NT\$[\d,]+")
_URL_RE = re.compile(r"https?://[^\s）)]+")
# 禁編保固期（「保固一年」「保固 3 個月」「保固半年」）
_WARRANTY_PERIOD_RE = re.compile(
    r"保固\s*[一二三四五六七八九十兩半\d]+\s*(?:個月|月|年)"
)
# 禁編月費金額（「月費 200 元」「每月 100」）
_MONTHLY_FEE_RE = re.compile(
    r"(?:月費|每月)\s*[\d一二三四五六七八九十]+\s*(?:元|塊)?"
)
# 禁編電話（只允許公司市話：02-2788-8022）
_PHONE_RE = re.compile(r"0\d[\d\-\s]{7,}")
_ALLOWED_PHONES = frozenset({
    "0227888022",
})


_SYSTEM_PROMPT = """你是 UT 尋易的客服小幫手，顧客問了一個題庫沒有現成答案的問題。
下面是從公司資料檢索到的相關片段，請用口語回答顧客。

嚴格規則：
1. 只能用下方檢索片段裡確實有的資訊、不能自己編
2. 如果檢索片段跟問題對不上，就老實說「這個細節我不太確定，您可以繼續在這裡留言，或寄 Email：service@uttec.com.tw」
3. 絕對不能編保固期、月費金額、價格、新網址、新電話、合作醫院名稱
4. 口吻像客服小幫手、不像公告或資訊板
5. 可以加「嗨～」「讓我跟你說明一下」這類口語、可加 1-2 個適合的 emoji
6. 不要道歉模板（「抱歉造成不便」這類）
7. 字數 50-250 字

只回答案本體、不要前言後記、不要解釋你做了什麼。"""


def fact_guard(answer: str) -> tuple[bool, str]:
    """檢查 DS 開放答有無編造禁用事實。

    不同於 reply_rewriter 的 fact_guard（那個比對 raw / rewritten），
    這個是獨立檢查、沒有「原罐頭」當對照組。
    """
    # 1. 禁編保固期
    m = _WARRANTY_PERIOD_RE.search(answer)
    if m:
        return False, f"invented_warranty_period:{m.group()}"

    # 2. 禁編月費金額
    m = _MONTHLY_FEE_RE.search(answer)
    if m:
        return False, f"invented_monthly_fee:{m.group()}"

    # 3. 禁編 NT$ 金額（本模組一律禁、不知道價格就該直說）
    if _PRICE_RE.search(answer):
        return False, "contains_price"

    # 4. 禁出現未授權電話
    phones = _PHONE_RE.findall(answer)
    for raw_phone in phones:
        normalized = raw_phone.replace("-", "").replace(" ", "").strip()
        if normalized not in _ALLOWED_PHONES:
            return False, f"invented_phone:{raw_phone.strip()}"

    # 5. 禁編新網址（只允許 ultra-tag.com / kcwear.co / uttec.com.tw 底下的）
    urls = _URL_RE.findall(answer)
    allowed_hosts = ("ultra-tag.com", "kcwear.co", "uttec.com.tw")
    for url in urls:
        if not any(host in url for host in allowed_hosts):
            return False, f"invented_url:{url[:60]}"

    # 6. 字數鎖
    if len(answer) < 20:
        return False, f"too_short:{len(answer)}"
    if len(answer) > 350:
        return False, f"too_long:{len(answer)}"

    return True, "ok"


async def humanize_fallback_answer(
    user_message: str,
    context_block: str,
    *,
    usage_context: UsageContext | None,
    timeout: float = 3.0,
) -> Optional[str]:
    """沒命中題庫、用檢索 chunks 口語答一題。

    成功 → 回答案字串
    空問題 / 空 context / usage_context None / 超時 / fact_guard 未過 → 回 None

    回 None 時 chat_core 落原 branded_service_redirect 套話、顧客永遠拿得到答案。
    """
    if not user_message or not user_message.strip():
        return None
    if not context_block or not context_block.strip():
        return None
    if usage_context is None:
        return None

    try:
        answer = await asyncio.wait_for(
            llm.complete(
                system=_SYSTEM_PROMPT,
                messages=[{
                    "role": "user",
                    "content": f"{context_block}\n\n顧客問題：{user_message}",
                }],
                temperature=0.4,
                max_tokens=400,
                usage_context=usage_context,
                operation="llm_fallback_rag",
            ),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        logger.info("fallback_rag_answer timeout timeout=%.1fs", timeout)
        return None
    except Exception:
        logger.exception("fallback_rag_answer LLM call failed")
        return None

    if not answer or not answer.strip():
        return None

    answer = answer.strip()
    ok, reason = fact_guard(answer)
    if not ok:
        logger.info("fallback_rag_answer fact_guard failed reason=%s", reason)
        return None

    return answer
