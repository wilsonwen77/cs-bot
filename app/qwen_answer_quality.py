"""Deterministic quality gates for local Qwen answer candidates.

Local Qwen is useful as a fast language helper, but it is not a source of
truth.  This module validates candidate copy before it can be shown to a UT
customer.  Keep it deterministic: failures must be explainable and testable.
"""
from __future__ import annotations

from dataclasses import dataclass
import re


SIMPLIFIED_ONLY = set("这为会发里后与个们来时说对开关问从让还没过给进资讯联络请帮应该数据软视频户")

INTERNAL_SOURCE_RE = re.compile(r"(qa://|chunk:\d+|cited_chunk_ids|source_url|prompt|system prompt)", re.I)
EMOJI_RE = re.compile("[\U0001F1E6-\U0001F1FF\U0001F300-\U0001FAFF\u2600-\u27BF]")
FORBIDDEN_FACT_RE = re.compile(
    r"(銷量第|銷售(?:很好|不錯|熱絡)|市場反應(?:很好|不錯|熱絡)|"
    r"很多(?:顧客|客戶|家庭|機構)都|顧客都|客戶都|根據我們|從我們(?:接觸|服務|觀察|經驗)|"
    r"保證|一定找到|一定可以|療效|治療|診斷|醫療器材|"
    r"NT\$|US\$|\$\s?\d|\d+\s?元|\d+\s?%)"
)
ROLE_REVERSAL_PATTERNS = (
    re.compile(r"您好[，,]\s*我們是(?:日照|長照|醫療|物流|倉儲|代理|通路|電商|機構|中心)"),
    re.compile(r"我們是(?:日照|長照|醫療|物流|倉儲|代理|通路|電商).{0,24}(?:感興趣|想了解|需要提供)"),
)
BRAND_ANCHOR_RE = re.compile(r"(尋易|Ultra\s*Tag|UTTEC|有創|定位鞋墊|鞋墊|照護|App|雲端|日照|長照|物流|倉儲|代理)", re.I)
QUESTION_SERVICE_RE = re.compile(
    r"(商品|產品|鞋墊|定位|Ultra\s*Tag|App|公司|服務|方案|價格|報價|日照|長照|物流|倉儲|代理|尺寸|規格|清潔|防水|安裝|下載)",
    re.I,
)

# 「沒加料」的防線（W6c，2026-09-15）。錨點接地只證明答案沾到了知識裡的詞，
# 證明不了答案沒有多講。2026-09-02 實跑 32 題，通過的 12 則裡有 2 則是編的：
# 把定位鞋墊講成「療養設備」（生出來的品類，還靠近醫療宣稱）、承諾「幫您確認
# 尺寸是否適合阿嬤的腳型」（知識裡沒有代為確認的服務）。這兩條規則各擋一種。
#
# 一、品類複合詞：<限定詞 1～4 字>[的|之]<設備|器材|…>。
#    「的／之」當詞界而不是放棄比對（Codex r1 Major：不然「療養的設備」整條規則失效）。
#    限定詞不含連接字與人稱——「很高興為您服務」裡的「您服務」不是品類主張（Codex r1 Major）。
CATEGORY_SUFFIX = r"(?:設備|器材|產品|服務|方案|裝置|系統|療程|課程)"
_QUALIFIER_CHAR = r"(?:(?![的之與或及和跟等是有為供到您你我們他她並且再又])[一-鿿])"
CATEGORY_CLAIM_RE = re.compile(rf"({_QUALIFIER_CHAR}{{1,4}})(?:的|之)?({CATEGORY_SUFFIX})")
# 語法性限定詞：這些字接在品類前面只是句子結構，不是在宣告一個品類
# （「包括裝置數量」「提供服務」）。限定詞落在這裡就不當主張看。
GRAMMATICAL_QUALIFIERS = frozenset({
    "包括", "包含", "提供", "使用", "透過", "以及", "還有", "各種", "這些", "那些",
    "任何", "所有", "其他", "相關", "我們", "本", "該", "此", "上述", "以上", "整套",
    "所需", "需要", "必要", "適合", "建議", "足夠", "以下", "對應", "這台", "那台",
})
# 二、承諾句型：我／我們（可以）幫您<動詞><受詞>。受詞抓到標點或「並／且／再」為止、最多 14 字
#    （Codex r1 Major：不切分句的話，「確認尺寸並可依鞋型裁剪」會靠後半句借到憑據）。
# 兩種動詞的憑據要求不同：
#   * 服務動詞（安排／協助／處理／轉接）＝「把知識裡已經有的服務安排給您」→ 受詞要有 3 字在知識裡；
#   * 動作動詞（確認／檢查／預留／寄…）＝宣告一個新動作 → 動詞本身也要在知識裡出現
#     （Codex r1 Major：不然「幫您預留定位鞋墊」會靠「定位鞋墊」通過）。
SERVICE_VERBS = frozenset({"安排", "協助", "處理", "轉接"})
ACTION_VERBS = frozenset({"確認", "檢查", "評估", "量", "保留", "預留", "寄", "查詢", "查"})
PROMISE_RE = re.compile(
    r"(?:我們|我|客服)(?:可以|會|能|將|來)?(?:幫|替|為)您"
    r"(確認|安排|協助|處理|轉接|檢查|評估|量|保留|預留|寄|查詢|查)([^，。；！？\s]{0,14})"
)
_CLAUSE_BREAK_RE = re.compile(r"[並且再又或]")


def _longest_run_in(text: str, knowledge: str) -> int:
    """`text` 裡最長的、逐字出現在知識裡的連續片段有幾個字。"""
    best = 0
    n = len(text)
    for start in range(n):
        for end in range(n, start + best, -1):
            if text[start:end] in knowledge:
                best = max(best, end - start)
                break
    return best


def _category_backed(qualifier: str, suffix: str, knowledge: str) -> bool:
    """限定詞與後綴**兩邊都要有憑據**，不是碰到一邊就算。

    2026-09-15 Codex r1 兩條 Major：舊寫法只要「沾到後綴」就放行，於是知識裡的
    「設備狀態」能替答案裡的「療養設備」背書，「照服務」三個字還能讓「日照服務」
    借「長照服務」的憑據。現在要兩件事都成立：
      1. 品類名詞（後綴）本身在知識裡出現過——「設備」在知識裡連一次都沒有，就沒得談；
      2. 限定詞有憑據——**緊貼品類名詞的那兩個字**自己在知識裡出現過。
         只看「緊貼的兩個字」是刻意的：限定詞可能一路吃到前面的動詞
         （「協助掌握療養設備」會抓成「掌握療養」），拿整段去比對等於讓「掌握」替
         「療養」背書。「掌握療養設備」要的是「療養」有出處，不是「掌握」有出處。

    r2 Major：原本還留了一圈「限定詞任意長度的尾段＋後綴」的比對，那等於允許
    單字尾段——`"照服務" in "長照服務"` 為真，「日照服務」就借到了「長照服務」的憑據。
    那圈整個拿掉：限定詞與品類名詞各自要有出處，沒有半個字的折扣。
    """
    if suffix not in knowledge:
        return False
    return qualifier[-2:] in knowledge


def _promise_backed(verb: str, obj: str, knowledge: str) -> bool:
    """服務動詞看受詞（3 字連著）；動作動詞要證明**這個動作對這個受詞**成立。

    「安排機構導入評估」對「提供機構導入評估」→ 受詞六個字全在 → 有憑據。
    「預留定位鞋墊」→ 知識裡既沒有「預留定」也沒有「定位預留」→ 沒有。
    「確認尺寸」對「可確認訂單」＋「定位鞋墊尺寸」→ 動詞在、受詞也在，但兩者從來沒有
    連在一起 → 沒有（Codex r2 Major：分開驗證等於沒證明這個動作可以對這個受詞做）。
    """
    if verb in SERVICE_VERBS:
        return _longest_run_in(obj, knowledge) >= 3
    head = obj[:2] if len(obj) >= 2 else obj
    if not head:
        return False
    return (verb + head) in knowledge or (head + verb) in knowledge


def unbacked_claims(answer: str, knowledge: str) -> tuple[str, ...]:
    """答案裡知識撐不起來的品類與承諾，各自一條理由；沒有就是空。"""
    found: list[str] = []
    for match in CATEGORY_CLAIM_RE.finditer(answer):
        qualifier, suffix = match.group(1), match.group(2)
        # 「包括裝置」「提供服務」是句子結構，不是在宣告品類。限定詞是貪婪抓 1～4 字，
        # 可能把動詞一起吞進來（「我們將提供本服務」→「將提供本」），所以整段裡任何
        # 一個兩字視窗命中就算語法性（Codex r2 Minor）。
        if (qualifier in GRAMMATICAL_QUALIFIERS
                or any(qualifier[i:i + 2] in GRAMMATICAL_QUALIFIERS for i in range(len(qualifier)))):
            continue
        if not _category_backed(qualifier, suffix, knowledge):
            # 理由只點名被判定的品類詞（緊貼的兩個字＋品類名詞），不要把前面的動詞
            # 一起寫進去：「掌握療養設備」判的是「療養設備」，寫成前者會讓人以為
            # 規則在管動詞。
            found.append(f"unbacked_claim:category:{qualifier[-2:]}{suffix}")
    for match in PROMISE_RE.finditer(answer):
        verb, obj = match.group(1), _CLAUSE_BREAK_RE.split(match.group(2))[0]
        if not _promise_backed(verb, obj, knowledge):
            found.append(f"unbacked_claim:promise:{verb}{obj}")
    return tuple(dict.fromkeys(found))


@dataclass(frozen=True)
class QualityResult:
    accepted: bool
    reasons: tuple[str, ...] = ()


def _has_simplified(text: str) -> bool:
    return any(ch in SIMPLIFIED_ONLY for ch in text)


def _emoji_count(text: str) -> int:
    return len(EMOJI_RE.findall(text))


def _looks_role_reversed(question: str, answer: str) -> bool:
    return any(pattern.search(answer) for pattern in ROLE_REVERSAL_PATTERNS)


def _grounded_enough(question: str, answer: str, knowledge: str | None) -> bool:
    if not QUESTION_SERVICE_RE.search(question):
        return True
    if not knowledge:
        return False
    # For service facts, the answer must mention a recognizable brand/service
    # anchor that is present in the supplied knowledge. This catches generic
    # copy and role-reversal fluff without requiring expensive semantic checks.
    anchors = {m.group(0).lower() for m in BRAND_ANCHOR_RE.finditer(knowledge)}
    answer_anchors = {m.group(0).lower() for m in BRAND_ANCHOR_RE.finditer(answer)}
    return bool(anchors & answer_anchors)


def assess_qwen_answer(
    question: str,
    answer: str,
    *,
    knowledge: str | None = None,
    max_chars: int = 180,
    require_grounding: bool = True,
) -> QualityResult:
    """Return deterministic accept/reject reasons for a Qwen answer candidate."""
    text = (answer or "").strip()
    reasons: list[str] = []

    if not text:
        reasons.append("empty")
    if len(text) > max_chars:
        reasons.append("too_long")
    if _has_simplified(text):
        reasons.append("simplified_chinese")
    if INTERNAL_SOURCE_RE.search(text):
        reasons.append("internal_source_leak")
    if _emoji_count(text) > 1:
        reasons.append("too_many_emojis")
    if FORBIDDEN_FACT_RE.search(text):
        reasons.append("forbidden_fact_claim")
    if _looks_role_reversed(question, text):
        reasons.append("role_reversal")
    if require_grounding and not _grounded_enough(question, text, knowledge):
        reasons.append("ungrounded")
    if require_grounding and knowledge:
        # 同一道門（要接地、且有知識可比）；沒有知識時 ungrounded 已經擋了，這裡不重複。
        reasons.extend(unbacked_claims(text, knowledge))

    return QualityResult(not reasons, tuple(reasons))


def accept_qwen_answer(
    question: str,
    answer: str,
    *,
    knowledge: str | None = None,
    max_chars: int = 180,
    require_grounding: bool = True,
) -> str | None:
    result = assess_qwen_answer(
        question,
        answer,
        knowledge=knowledge,
        max_chars=max_chars,
        require_grounding=require_grounding,
    )
    return answer.strip() if result.accepted else None
