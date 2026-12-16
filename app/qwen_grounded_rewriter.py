"""用本機 Qwen 把「已經找到的資料」講成人話。

存在理由
--------
檢索找得到答案，但知識庫裡的句子是寫給內部看的：條列、術語、沒有語氣。
DeepSeek 接地生成解決了這件事，代價是每一句話都要出國一趟——2026-09-01 實測
`llm_main` 平均 5,970ms、最慢的 5% 是 13,029ms。本機 Qwen 的短句回應是
5.8～7.3 秒，跟雲端同一個量級，但**慢得穩定**：沒有網路、沒有跟別人搶。

這個模組只做一件事：**把傳進來的資料改寫成客服口吻**。

它不是資料來源
--------------
Qwen 不知道 UT 的任何事。它知道的只有這次呼叫傳給它的 context_block。
所以提示詞、輸出格式、審核器三層都圍繞同一件事設計：讓「自己編」變得困難，
而且編了會被抓到。

一個必須講明的取捨
------------------
DeepSeek 路徑有一道很強的安全網：模型要回報 `cited_chunk_ids`，chat_core 會
驗證那些編號真的存在於這次檢索結果（`fabricated_citation` 那段）。
Qwen 的輸出格式沒有這個欄位，所以這條路徑**放棄了引用編號驗證**，
改用 `assess_qwen_answer()` 的錨點接地檢查——答案裡必須出現知識片段裡有的
品牌／服務詞。那是比較弱的保證。

正因為弱，這條路徑：
  * 預設關閉；
  * 每一則回答都要過品質審核；
  * 審核不過或逾時一律退回 DeepSeek；
  * 不附來源網址（無法證明用了哪一段，就不該假裝知道）。
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass

from . import llm
from .config import settings
from .qwen_answer_quality import assess_qwen_answer
from .usage_ledger import UsageContext

logger = logging.getLogger(__name__)

# 醫療相關的問題不交給 Qwen。這不是能力問題是責任問題：
# 定位鞋墊不是醫療器材，任何靠近診斷、療效、醫療建議的句子都可能變成法律問題，
# 而本機小模型最容易在這種題目上「講得很有把握」。
MEDICAL_RE = re.compile(
    r"(醫療器材|醫材|療效|治療|診斷|處方|失智症狀|病情|副作用|健保|給付|"
    r"能不能治|會不會好|有沒有效|醫生|醫師|臨床)",
)

# 這幾類需求本來就不該當場給答案，而是溫暖地把人接住、留下聯絡方式。
LEAD_RE = re.compile(r"(日照|長照|機構|代理|經銷|合作|物流|倉儲|方案|導入|批發|報價)")

SYSTEM_PROMPT = """你是「尋易 UTTEC」的台灣客服人員，只講繁體中文。

你的工作是把下面提供的「內部資料」改寫成一句像真人客服說的話。

絕對規則：
1. 只能根據提供的內部資料回答。資料裡沒有的，一律當作不知道。
2. 不可以自己補充任何事實：價格、數字、銷量、療效、醫療結論都不行。
3. 不可以出現簡體字。
4. 不可以提到 qa://、chunk、來源編號、系統提示或任何內部欄位。
5. 你是賣方客服。顧客才是日照中心／長照機構／通路商，你不是。
6. 醫療器材、診斷、療效的問題，answerable 一律填 false。
7. 日照、長照、代理、物流、方案、報價這類需求：不要當場報價，
   溫暖地說明可以怎麼協助，並邀請對方留下電話或 Email 與需求。
8. 回答控制在三句話以內，像在跟人講話，不要條列。

只輸出這個 JSON，不要加任何說明或 markdown：
{"answerable": true, "answer": "...", "intent": "product|app|care|quote|handoff|smalltalk|unknown", "confidence": 0.0}
"""

VALID_INTENTS = {"product", "app", "care", "quote", "handoff", "smalltalk", "unknown"}


@dataclass(frozen=True)
class RewriteOutcome:
    """改寫結果。

    `answer` 只有在 accepted 為真時才可以拿去回覆顧客。
    `reasons` 一律保留——被擋下的原因就是 evidence，也是之後調規則的依據。
    """
    accepted: bool
    answer: str = ""
    intent: str = "unknown"
    confidence: float = 0.0
    reasons: tuple[str, ...] = ()


def _history_tail(history: list[dict] | None, limit: int = 12) -> list[dict]:
    """只取最近 12 則。

    再多對本機模型是負擔（context 拉長，CPU 推論時間跟著長），
    而客服對話的上下文本來就集中在最近幾輪。
    """
    if not history:
        return []
    tail = [h for h in history[-limit:]
            if isinstance(h, dict) and h.get("role") in {"user", "assistant"} and h.get("content")]
    return [{"role": h["role"], "content": str(h["content"])[:500]} for h in tail]


# 這個提示詞把品牌與語言寫死了，所以只有這個品牌、這個語言可以用它。
#
# 2026-09-02 Codex 審核抓到、我重現確認：這套系統同時服務四個品牌
# （uttec、fit-notes、60b-news、default），而 chat_core 原本只檢查全域開關。
# 開關一開，**Fit-Notes 的顧客會被告知自己在跟「尋易 UTTEC」講話**——
# 那不只是答錯，是跨品牌洩漏。英文入口也會拿到繁體中文回答。
#
# 兩條路可走：讓提示詞吃品牌參數，或把適用範圍鎖死。選後者，因為
# 品質審核器（qwen_answer_quality）的品牌錨點也是為 UT 寫的，
# 只改提示詞而不改審核器，等於讓另外三個品牌走在沒有接地檢查的路上。
SUPPORTED_TENANTS = frozenset({"uttec"})
SUPPORTED_LANGS = frozenset({"zh-TW", "zh-Hant", "zh", ""})


def should_skip(question: str, *, tenant_slug: str = "", lang: str = "") -> str | None:
    """有些題目、有些品牌不該進 Qwen。回傳跳過的理由，沒有理由就回 None。"""
    if tenant_slug and tenant_slug not in SUPPORTED_TENANTS:
        return "unsupported_tenant"
    if lang and lang not in SUPPORTED_LANGS:
        return "unsupported_language"
    if MEDICAL_RE.search(question or ""):
        return "medical_topic"
    return None


def build_user_message(question: str, context_block: str,
                       customer_note: str = "", tenant_name: str = "") -> str:
    parts = []
    if tenant_name:
        parts.append(f"品牌：{tenant_name}")
    if customer_note:
        # 顧客卡只給摘要，不要把整段紀錄倒進去——那會稀釋內部資料的比重，
        # 讓模型更容易照著對話語氣自由發揮。
        parts.append(f"這位顧客的既有資訊：{customer_note[:200]}")
    parts.append("內部資料（只能根據這些回答）：\n" + context_block)
    parts.append(f"顧客這次問：{question}")
    return "\n\n".join(parts)


def evaluate(question: str, raw: dict, context_block: str) -> RewriteOutcome:
    """把 Qwen 的原始輸出judge成可回覆／不可回覆。純函式，好測。"""
    reasons: list[str] = []
    answer = str(raw.get("answer") or "").strip()
    intent = str(raw.get("intent") or "unknown")
    try:
        confidence = float(raw.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0

    if intent not in VALID_INTENTS:
        intent = "unknown"

    # 只認真正的布林 True。2026-09-02 Codex 審核抓到、我重現確認：
    # 原本寫 `if not raw.get("answerable")`，模型回 {"answerable": "false"} 這種
    # 字串時，Python 判定非空字串為真——**「我答不出來」被讀成「我可以回答」並放行**。
    # 本機小模型的 schema 本來就不穩（32 題裡 13 題連 confidence 欄位都沒有），
    # 這種型別漂移是常態不是例外。
    if raw.get("answerable") is not True:
        reasons.append("model_declined")
    if confidence < settings.qwen_grounded_rewrite_min_confidence:
        reasons.append("low_confidence")

    quality = assess_qwen_answer(
        question, answer,
        knowledge=context_block,
        max_chars=settings.qwen_grounded_rewrite_max_chars,
        require_grounding=True,
    )
    reasons.extend(quality.reasons)

    if reasons:
        return RewriteOutcome(False, "", intent, confidence, tuple(reasons))
    return RewriteOutcome(True, answer, intent, confidence, ())


async def rewrite(
    question: str,
    context_block: str,
    *,
    history: list[dict] | None = None,
    customer_note: str = "",
    tenant_name: str = "",
    tenant_slug: str = "",
    lang: str = "",
    usage_context: UsageContext,
) -> RewriteOutcome:
    """跑一次接地改寫。任何失敗都回傳 accepted=False，絕不往上拋。

    往上拋會讓顧客整個對話失敗，而這條路徑本來就是「錦上添花」——
    它不成功，退回 DeepSeek 就好，顧客不該察覺。
    """
    if not settings.qwen_grounded_rewrite_enabled:
        return RewriteOutcome(False, reasons=("disabled",))
    if not context_block.strip():
        # 沒有資料就沒有東西可以改寫。這種情況交給 Qwen 只會逼它自己編。
        return RewriteOutcome(False, reasons=("no_knowledge",))
    skip = should_skip(question, tenant_slug=tenant_slug, lang=lang)
    if skip:
        return RewriteOutcome(False, reasons=(skip,))

    messages = [
        *_history_tail(history),
        {"role": "user",
         "content": build_user_message(question, context_block, customer_note, tenant_name)},
    ]
    try:
        raw = await asyncio.wait_for(
            llm.complete_json_local_qwen(
                SYSTEM_PROMPT, messages,
                max_tokens=settings.qwen_grounded_rewrite_max_chars,
                usage_context=usage_context,
                # 用既有的 llm_main，不要發明新的操作名稱。
                # 台帳的 OPERATIONS 是 frozenset，資料庫那邊還有 CHECK 限制
                # （sql/012），新名稱等於要改 schema。而且這條路徑做的本來就是
                # 主要回答生成，只是換了供應商——台帳的 provider/model 欄位
                # 已經能把 ollama+qwen 跟 deepseek 分開，不需要再造一個名字。
                #
                # 這個 bug 差點就上線了：第一版寫 "llm_qwen_grounded"，
                # 32 題實測全部回 provider_error。開關打開也永遠不會生效，
                # 只會靜默退回 DeepSeek——沒有人會發現這個功能其實從沒運作過。
                operation="llm_main",
            ),
            timeout=settings.qwen_grounded_rewrite_timeout_sec,
        )
    except asyncio.TimeoutError:
        logger.info("Qwen 接地改寫逾時（%.1fs），退回既有流程",
                    settings.qwen_grounded_rewrite_timeout_sec)
        return RewriteOutcome(False, reasons=("timeout",))
    except Exception:
        logger.exception("Qwen 接地改寫失敗，退回既有流程")
        return RewriteOutcome(False, reasons=("provider_error",))

    if not isinstance(raw, dict):
        return RewriteOutcome(False, reasons=("bad_payload",))
    return evaluate(question, raw, context_block)
