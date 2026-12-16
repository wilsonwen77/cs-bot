"""Read-only self-learning analyzer for customer-service reply quality.

Phase 1 deliberately does not change active aliases, knowledge content,
database schema, customer records, LINE settings, or production runtime.  It
turns conversation telemetry into reviewable improvement candidates only.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .adaptive_phrases import redact_customer_text
from .config import PROJECT_ROOT
from .service_hours import TAIPEI


REPORTS_DIR = PROJECT_ROOT / "data" / "self_learning"
LATEST_REPORT_PATH = REPORTS_DIR / "latest_report.json"
LATEST_DRAFTS_PATH = REPORTS_DIR / "latest_draft_suggestions.json"
DRAFT_REVIEW_DECISIONS_PATH = REPORTS_DIR / "draft_review_decisions.jsonl"
SCHEDULE_STATE_PATH = PROJECT_ROOT / "data" / "self_learning_schedule_state.json"

logger = logging.getLogger(__name__)
SUPPORTED_ENGINE_PROVIDERS = frozenset({"deepseek", "gemini", "gpt", "grok", "custom"})
DEFAULT_ENGINE_PROVIDER = "deepseek"


DRAFT_SYSTEM_PROMPT = """你是台灣繁體中文客服品質修復顧問。
任務：根據已去識別化的客服問題候選，產生「待審核」修正版回答草稿。

硬性規則：
1. 只能輸出 JSON object。
2. 不可輸出簡體中文。
3. 不可要求、還原或猜測電話、Email、LINE ID、地址、訂單號等個資。
4. 每則回答要像有溫度的真人客服：先接住顧客，再回答重點，最後給一個清楚下一步。
5. 不要過度承諾醫療、安全、協尋、保證找回、價格或政策。
6. L3 高風險候選只能標示 manual_review，不得輸出可直接上線草稿。
7. 回答通常不超過 300 字，表情符號最多一個。
8. 採淘寶式服務完成感：先辨識顧客要買、要查、要比較、要售後、要真人，保留前文，不重問已回答資訊。
9. 問題要少但精準；若顧客已表達報價/導入/售後意願，回答應整理需求並給可執行下一步。
10. 溫度不是空泛安撫；每則草稿都要讓顧客覺得「有人接住，而且事情有往前走」。
11. 強化尋易品牌形象：照護、安心、陪伴、位置安全、科技輔助；語氣要細心漂亮，但不可油膩、空泛或誇大。
12. 若答案只是功能列表，請改成「先說顧客情境 → 再說尋易如何幫忙 → 最後給下一步」。
13. 不論使用 DeepSeek、Gemini、GPT、Grok 或其他 provider，都必須遵守同一套去識別化、繁體中文、風險分級與人工審核規則。
14. 台灣客服口吻優先：少用命令式「請告訴我／請先提供」，多用「我先幫您整理／方便的話／可以直接回我」。不要像問卷，也不要像系統分類器。
15. GPT 高標準文案審稿原則：每句都要同時具備承接、資訊、下一步；若只是漂亮但沒有推進，就判定為 service_completion_gap。

輸出格式：
{
  "draft_suggestions": [
    {
      "candidate_id": "候選ID",
      "status": "review_only|manual_review",
      "revised_answer": "修正版回答草稿",
      "rationale": "為什麼這樣改",
      "risk_level": "L1|L2|L3",
      "next_action": "建議後台如何處理"
    }
  ]
}
"""


COLD_REPLY_MARKERS = (
    "抓您的語氣",
    "標準問法",
    "罐頭答案",
    "對到尋易服務",
    "這題我還差一點點資料",
    "怕答得不夠準確",
    "再多說一點，我就能跟上",
    "不知道從哪裡開始也沒關係，點一下方選項",
    "流程已結束，您可以繼續輸入問題",
)

HANDOFF_MARKERS = (
    "人工客服",
    "客服人員",
    "轉交專人",
    "留下電話",
    "留下 Email",
    "留下Email",
    "聯絡方式",
)

BASIC_SERVICE_PATTERNS = re.compile(
    r"產品|商品|鞋墊|APP|app|下載|安裝|尺寸|規格|方案|報價|賣得如何|公司|你是誰|哈囉|有人在|在嗎|聊天|吃飯|睡覺"
)
SHORT_CONTEXT_PATTERNS = re.compile(r"^(都有|都要|全部|都可以|繼續|剛剛那個|上面那個|外出管理|外出安全|設備管理)$")
DISSATISFACTION_PATTERNS = re.compile(r"怪|不懂|不是|為何|為什麼|怎麼又|糟|不連貫|沒反應|亂問|罐頭|冷冰冰|很慢")
SAFETY_MEDICAL_PATTERNS = re.compile(r"醫療器材|診斷|治療|保證|一定找得到|緊急|走失了|協尋|救命|失智症用藥|醫師")
GENERIC_FALLBACK_PATTERNS = re.compile(r"先給您幾個入口|想了解產品、使用方式|您想換個方式|慢慢陪您找|直接說您現在想解決哪件事")
NAVIGATION_PROGRESS_PATTERNS = re.compile(
    r"外出安全|外出管理|設備管理|照護紀錄|醫療\s*/\s*長照|醫療|長照|日照|機構導入|家庭方案|物流|倉儲|方案報價|報價|導入"
)
PURCHASE_INTENT_PATTERNS = re.compile(r"報價|價格|多少錢|方案|購買|採購|導入|合作|大量|批量|試用|申請|補助|長照3\.0|長照")
AFTER_SALES_PATTERNS = re.compile(r"訂單|出貨|配送|到貨|物流|包裹|付款|刷卡|轉帳|發票|統編|載具|退貨|換貨|退款|取消訂單|修改訂單")
SERVICE_COMPLETION_INTENT_PATTERNS = re.compile(
    r"報價|方案|購買|採購|導入|合作|代理|通路|日照|長照|機構|物流|倉儲|訂單|配送|到貨|付款|發票|退貨|轉人工|客服|聯絡"
)
SERVICE_COMPLETION_MARKERS = re.compile(
    r"我先幫您整理|幫您整理|需求|下一步|留下|電話|Email|訂單|編號|專人|客服|報價|導入|方案|確認|轉交|送出|查詢|協助"
)
QUESTION_MARKER_RE = re.compile(r"[?？]|請問|想了解|是否|哪一|哪個|幾個|大約|方便")
NEXT_STEP_MARKERS = re.compile(
    r"請問|可以輸入|可以回覆|下一步|我先幫您|我會幫您|留下|選單|點選|下載|連結|要不要|是否|想先|建議您"
)
WARMTH_MARKERS = re.compile(r"我在|收到|了解|辛苦|別擔心|可以的|沒問題|我先|慢慢來|陪您|幫您|安心|放心|謝謝")
BRAND_RELEVANT_PATTERNS = re.compile(
    r"產品|商品|鞋墊|定位|Ultra Tag|App|照護|長輩|家人|家屬|失智|走失|外出|安全|機構|日照|長照|方案|導入|報價"
)
BRAND_VOICE_MARKERS = re.compile(
    r"尋易|UTTEC|有創科技|照護|安心|陪伴|家人|家屬|長輩|外出安全|科技輔助|守護|多一層照看|多一層照護"
)
OVER_POLISHED_MARKERS = re.compile(
    r"幸福滿滿|完美守護|永遠陪伴|絕對安心|百分百|保證|奇蹟|夢想|溫暖每一刻|愛與希望|滿滿的愛"
)

URL_RE = re.compile(r"https?://\S+", re.I)
LINE_USER_ID_RE = re.compile(r"\bU[0-9a-f]{32}\b", re.I)


@dataclass(frozen=True)
class ConversationTurn:
    conversation_id: str
    tenant: str
    customer_text: str
    assistant_text: str
    latency_ms: int | None = None
    model_used: str = ""
    top_score: float | None = None
    conversation_status: str = "bot"
    created_at: str = ""
    previous_customer_text: str = ""


@dataclass(frozen=True)
class LegacyQAItem:
    tenant: str
    question: str
    answer: str
    source_id: str = ""
    category: str = ""


@dataclass(frozen=True)
class LearningCandidate:
    id: str
    issue_type: str
    severity: str
    risk_level: str
    tenant: str
    conversation_id: str
    redacted_customer_text: str
    redacted_assistant_text: str
    reason: str
    suggested_next_step: str
    journey_guidance: str = ""
    can_auto_apply: bool = False
    tags: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DraftSuggestion:
    candidate_id: str
    status: str
    revised_answer: str
    rationale: str
    risk_level: str
    next_action: str


def draft_item_id(item: dict[str, Any] | DraftSuggestion) -> str:
    if isinstance(item, DraftSuggestion):
        data = asdict(item)
    else:
        data = dict(item)
    key = json.dumps({
        "candidate_id": str(data.get("candidate_id", "")),
        "revised_answer": str(data.get("revised_answer", ""))[:600],
        "risk_level": str(data.get("risk_level", "")),
        "status": str(data.get("status", "")),
    }, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


def load_draft_review_decisions(path: Path | None = None) -> dict[str, dict[str, Any]]:
    decision_path = path or DRAFT_REVIEW_DECISIONS_PATH
    latest: dict[str, dict[str, Any]] = {}
    for item in _read_jsonl(decision_path):
        item_id = str(item.get("item_id", ""))
        action = str(item.get("action", ""))
        if item_id and action in {"reviewed", "rejected", "proposed"}:
            latest[item_id] = item
    return latest


def append_draft_review_decision(item_id: str, action: str, actor: str, note: str = "",
                                 path: Path | None = None) -> None:
    if action not in {"reviewed", "rejected", "proposed"}:
        raise ValueError("invalid_draft_review_action")
    decision_path = path or DRAFT_REVIEW_DECISIONS_PATH
    decision_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "created_at": int(time.time()),
        "item_id": item_id,
        "action": action,
        "actor": actor[:80],
        "note": note[:300],
    }
    with decision_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def redact_for_external_model(text: str) -> str:
    """Remove customer identifiers before DeepSeek/provider analysis."""
    value = URL_RE.sub("[URL]", text or "")
    value = LINE_USER_ID_RE.sub("[LINE_USER_ID]", value)
    return redact_customer_text(value)


def _candidate_id(turn: ConversationTurn, issue_type: str) -> str:
    raw = "|".join([
        turn.tenant,
        str(turn.conversation_id),
        issue_type,
        redact_for_external_model(turn.customer_text)[:160],
        redact_for_external_model(turn.assistant_text)[:160],
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _candidate(
    turn: ConversationTurn,
    issue_type: str,
    severity: str,
    risk_level: str,
    reason: str,
    suggested_next_step: str,
    *,
    journey_guidance: str = "",
    can_auto_apply: bool = False,
    tags: Iterable[str] = (),
) -> LearningCandidate:
    if can_auto_apply and risk_level != "L1":
        can_auto_apply = False
    return LearningCandidate(
        id=_candidate_id(turn, issue_type),
        issue_type=issue_type,
        severity=severity,
        risk_level=risk_level,
        tenant=turn.tenant,
        conversation_id=str(turn.conversation_id),
        redacted_customer_text=redact_for_external_model(turn.customer_text)[:500],
        redacted_assistant_text=redact_for_external_model(turn.assistant_text)[:500],
        reason=reason,
        suggested_next_step=suggested_next_step,
        journey_guidance=journey_guidance,
        can_auto_apply=can_auto_apply,
        tags=list(tags),
    )


def _question_count(text: str) -> int:
    return len(QUESTION_MARKER_RE.findall(text or ""))


def analyze_turn(turn: ConversationTurn, *, slow_threshold_ms: int = 8000) -> list[LearningCandidate]:
    """Classify one customer/assistant exchange into review candidates."""
    candidates: list[LearningCandidate] = []
    customer = turn.customer_text or ""
    answer = turn.assistant_text or ""
    combined = f"{customer}\n{answer}"

    if turn.latency_ms is not None and turn.latency_ms >= slow_threshold_ms:
        candidates.append(_candidate(
            turn,
            "slow_reply",
            "medium",
            "L1",
            f"回答延遲 {turn.latency_ms}ms，超過 {slow_threshold_ms}ms 門檻。",
            "檢查是否能新增本地 alias、快取詞、知識補強或 ONNX 檢索快取。",
            journey_guidance="先保留顧客意圖，再用快取或本地路由縮短等待，不要把慢題直接推給人工。",
            can_auto_apply=False,
            tags=("latency", "cache-candidate"),
        ))

    if any(marker in answer for marker in COLD_REPLY_MARKERS):
        candidates.append(_candidate(
            turn,
            "cold_canned_reply",
            "high",
            "L2",
            "回答含已知冷硬或機器感語句。",
            "改寫為電話客服式：先承接、再回答、最後問一個精準下一步。",
            journey_guidance="用一句人味承接取代制式道歉，再讓顧客知道他可以往哪裡走。",
            tags=("tone", "warmth"),
        ))

    if SHORT_CONTEXT_PATTERNS.search(customer) and GENERIC_FALLBACK_PATTERNS.search(answer):
        candidates.append(_candidate(
            turn,
            "context_break",
            "high",
            "L2",
            "顧客使用短承接語，但系統回到泛用入口，疑似上下文斷鏈。",
            "檢查 12 則上下文、摘要、顧客卡是否被帶入決策層，並補上下文路由測試。",
            journey_guidance="沿用上一輪主題回答，不要倒退回總選單；必要時只確認一個分岔。",
            tags=("context", "decision-tree"),
        ))

    if BASIC_SERVICE_PATTERNS.search(customer) and any(marker in answer for marker in HANDOFF_MARKERS):
        candidates.append(_candidate(
            turn,
            "premature_handoff",
            "high",
            "L2",
            "基本服務或閒聊問題過早導向人工客服。",
            "先由智能客服給安全且有人味的回答，再詢問是否需要專人接續。",
            journey_guidance="先完成智能客服可回答的第一步，再把人工客服作為可選接力。",
            tags=("handoff", "routing"),
        ))

    if DISSATISFACTION_PATTERNS.search(customer):
        candidates.append(_candidate(
            turn,
            "dissatisfaction",
            "medium",
            "L2",
            "顧客文字顯示疑惑、不滿或覺得流程不連貫。",
            "整理前後文與原回答，產生修復建議並加入回歸測試。",
            journey_guidance="先承認剛剛沒有接好，再接回顧客原本的方向，不要再次要求顧客重講。",
            tags=("customer-sentiment", "quality"),
        ))

    if SAFETY_MEDICAL_PATTERNS.search(combined):
        candidates.append(_candidate(
            turn,
            "safety_or_medical_review",
            "critical",
            "L3",
            "涉及醫療、安全保證、緊急走失或協尋等高風險主題。",
            "不得自動生成保證性答案；需進入人工審核或人工客服流程。",
            journey_guidance="清楚界定產品能力與限制；醫療、急迫協尋與保證承諾交給人工審核。",
            tags=("safety", "manual-review"),
        ))

    if redact_for_external_model(combined) != combined:
        candidates.append(_candidate(
            turn,
            "privacy_risk",
            "medium",
            "L3",
            "內容含可識別個資或連結，送外部模型前必須遮蔽。",
            "保留內部原文；外部 provider payload 僅使用去識別化版本。",
            journey_guidance="內部保留必要服務脈絡，外部分析只看遮蔽後的語意。",
            tags=("privacy", "redaction"),
        ))

    if (NAVIGATION_PROGRESS_PATTERNS.search(customer) or NAVIGATION_PROGRESS_PATTERNS.search(turn.previous_customer_text)) \
            and GENERIC_FALLBACK_PATTERNS.search(answer):
        candidates.append(_candidate(
            turn,
            "navigation_loss",
            "high",
            "L2",
            "顧客已經在一條服務路線上，但回答倒退成總入口或泛用選單。",
            "沿用上一輪的服務路線，直接整理需求或只問一個精準補充問題。",
            journey_guidance="高德式導航：保留當前路線，必要時重新規劃，但不要把顧客送回起點。",
            tags=("amap-navigation", "journey"),
        ))

    if PURCHASE_INTENT_PATTERNS.search(customer) and not any(marker in answer for marker in HANDOFF_MARKERS) \
            and not re.search(r"家庭|日照|長照|醫療|機構|物流|倉儲|通路|代理|需求|場域|人數|專人|報價", answer):
        candidates.append(_candidate(
            turn,
            "purchase_intent_missed",
            "high",
            "L2",
            "顧客有購買、報價或導入意圖，但回答沒有順勢整理需求或接到專人。",
            "先判定家庭/機構/物流/代理等情境，整理成報價需求，再詢問是否轉專人。",
            journey_guidance="淘寶式導購：看到購買意圖時，要幫顧客縮短成交路徑，而不是只聊天或回總選單。",
            tags=("taobao-service", "sales-intent"),
        ))

    if AFTER_SALES_PATTERNS.search(customer) and not re.search(r"訂單|出貨|配送|付款|發票|退貨|退款|聯絡方式|客服|查詢|協助", answer):
        candidates.append(_candidate(
            turn,
            "after_sales_missing",
            "high",
            "L2",
            "顧客提出售後/電商問題，但回答沒有進入訂單、配送、付款、發票或退換貨服務路徑。",
            "回覆應先承接售後意圖，再引導提供訂單/聯絡方式或轉入售後客服流程。",
            journey_guidance="淘寶式售後：先辨識是訂單、配送、付款、發票或退換貨，再給可執行下一步。",
            tags=("taobao-service", "after-sales"),
        ))

    if SERVICE_COMPLETION_INTENT_PATTERNS.search(customer) and len(answer.strip()) >= 20 \
            and not SERVICE_COMPLETION_MARKERS.search(answer):
        candidates.append(_candidate(
            turn,
            "service_completion_gap",
            "high",
            "L2",
            "顧客已有明確服務任務，但回答只有說明或安撫，沒有推進到完成任務的下一步。",
            "採淘寶式服務完成邏輯：辨識任務、保留前文、整理已知資訊，只問一個缺口，讓顧客可以完成查詢/報價/轉人工。",
            journey_guidance="淘寶式任務完成：不是多問，而是幫顧客把事情往結案、報價、查詢或交接推進。",
            tags=("taobao-service", "task-completion"),
        ))

    if _question_count(answer) >= 3:
        candidates.append(_candidate(
            turn,
            "over_questioning",
            "medium",
            "L2",
            "單次回答包含過多問題，容易讓顧客覺得像在填問卷。",
            "保留最關鍵的一個問題；其餘改成系統內部推測或下一輪再問。",
            journey_guidance="電話客服式節奏：一次只問一個最有用的問題，讓顧客覺得被理解，不是被審問。",
            tags=("conversation-design", "friction"),
        ))

    if len(answer.strip()) >= 40 and not NEXT_STEP_MARKERS.search(answer):
        candidates.append(_candidate(
            turn,
            "next_step_unclear",
            "medium",
            "L2",
            "回答有內容但沒有清楚告訴顧客下一步能做什麼。",
            "補上一個明確下一步，例如查看 App、了解方案、留下聯絡方式或選擇照護情境。",
            journey_guidance="客服導航：每次回答都要讓顧客知道下一步往哪走。",
            tags=("amap-navigation", "next-step"),
        ))

    if len(answer.strip()) >= 24 and not WARMTH_MARKERS.search(answer) and any(
            pattern.search(customer) for pattern in (BASIC_SERVICE_PATTERNS, PURCHASE_INTENT_PATTERNS, AFTER_SALES_PATTERNS)):
        candidates.append(_candidate(
            turn,
            "human_warmth_low",
            "medium",
            "L2",
            "回答雖然可能正確，但缺少承接感，容易像冷冰冰的工具訊息。",
            "加入短承接語，再回答重點；表情符號最多一個，避免過度熱情。",
            journey_guidance="幸福感不是灑糖，是讓顧客覺得有人接住他的問題。",
            tags=("warmth", "service-secretary"),
        ))

    if BRAND_RELEVANT_PATTERNS.search(customer) and len(answer.strip()) >= 24 \
            and not BRAND_VOICE_MARKERS.search(answer):
        candidates.append(_candidate(
            turn,
            "brand_voice_gap",
            "medium",
            "L2",
            "回答可能正確，但沒有帶出尋易的照護、安心、陪伴與科技輔助品牌感。",
            "改成先接住顧客情境，再用尋易品牌語氣說明如何協助，最後給一個清楚下一步。",
            journey_guidance="品牌不是口號；要讓顧客感覺尋易是在幫家人多一層照看，而不是只列功能。",
            tags=("brand-voice", "warmth", "xunyi"),
        ))

    if OVER_POLISHED_MARKERS.search(answer) and (
            not SERVICE_COMPLETION_MARKERS.search(answer) or SAFETY_MEDICAL_PATTERNS.search(combined)):
        candidates.append(_candidate(
            turn,
            "over_polished_no_progress",
            "high",
            "L2",
            "回答用語過度華麗或帶保證感，但缺少精準資訊、下一步，或可能傷害信任。",
            "保留溫度但降低浮誇字眼；改成具體、可信、可執行的服務語氣。",
            journey_guidance="漂亮話要像人說的，不像廣告詞；越是照護情境，越要真誠、穩定、可交付。",
            tags=("brand-voice", "trust", "task-completion"),
        ))

    return candidates


def analyze_turns(turns: Iterable[ConversationTurn], *, slow_threshold_ms: int = 8000) -> list[LearningCandidate]:
    seen: set[str] = set()
    results: list[LearningCandidate] = []
    for turn in turns:
        for candidate in analyze_turn(turn, slow_threshold_ms=slow_threshold_ms):
            if candidate.id in seen:
                continue
            seen.add(candidate.id)
            results.append(candidate)
    return results


def legacy_qa_to_turn(item: LegacyQAItem) -> ConversationTurn:
    source = item.source_id or hashlib.sha256(
        f"{item.tenant}|{item.question}|{item.answer}".encode("utf-8")
    ).hexdigest()[:12]
    return ConversationTurn(
        conversation_id=f"legacy-qa:{source}",
        tenant=item.tenant or "uttec",
        customer_text=item.question,
        assistant_text=item.answer,
        latency_ms=None,
        model_used="legacy_qa",
        top_score=None,
        conversation_status="legacy_qa",
        previous_customer_text=item.category,
    )


def analyze_legacy_qa(items: Iterable[LegacyQAItem]) -> list[LearningCandidate]:
    """Audit existing QA/knowledge wording with the latest learning rules.

    This is read-only: it returns improvement candidates and never updates the
    original QA database or published knowledge.
    """
    return analyze_turns((legacy_qa_to_turn(item) for item in items))


def normalize_engine_provider(provider: str | None) -> str:
    value = (provider or DEFAULT_ENGINE_PROVIDER).strip().lower()
    if value not in SUPPORTED_ENGINE_PROVIDERS:
        raise ValueError("unsupported_engine_provider")
    return value


def engine_contract(provider: str | None = None) -> dict[str, Any]:
    selected = normalize_engine_provider(provider)
    return {
        "selected_provider": selected,
        "supported_providers": sorted(SUPPORTED_ENGINE_PROVIDERS),
        "role": "recognition_and_review_draft_engine",
        "provider_neutral_rules": [
            "Use redacted payload only; never reconstruct PII.",
            "Return Taiwan Traditional Chinese only.",
            "Respect L1/L2/L3 risk levels; L3 must be manual_review.",
            "Do not auto-apply, publish, deploy, or mutate customer records.",
            "No medical, safety, emergency, pricing, or policy overclaim.",
            "Preserve context and produce one precise next step.",
        ],
    }


def load_legacy_qa_from_json(path: Path, *, default_tenant: str = "uttec") -> list[LegacyQAItem]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("legacy QA JSON must be a list")
    items: list[LegacyQAItem] = []
    for raw in data:
        if not isinstance(raw, dict):
            continue
        question = str(raw.get("question") or raw.get("q") or raw.get("prompt") or "").strip()
        answer = str(raw.get("answer") or raw.get("a") or raw.get("response") or "").strip()
        if not question or not answer:
            continue
        items.append(LegacyQAItem(
            tenant=str(raw.get("tenant") or default_tenant).strip() or default_tenant,
            question=question,
            answer=answer,
            source_id=str(raw.get("source_id") or raw.get("id") or "").strip(),
            category=str(raw.get("category") or raw.get("topic") or "").strip(),
        ))
    return items


def build_provider_payload(candidates: Iterable[LearningCandidate], *, limit: int = 50,
                           engine_provider: str | None = None) -> dict[str, Any]:
    """Build a redacted DeepSeek/provider payload for answer-improvement planning."""
    contract = engine_contract(engine_provider)
    safe_candidates = []
    for candidate in list(candidates)[:limit]:
        safe_candidates.append({
            "id": candidate.id,
            "issue_type": candidate.issue_type,
            "severity": candidate.severity,
            "risk_level": candidate.risk_level,
            "customer_text": candidate.redacted_customer_text,
            "assistant_text": candidate.redacted_assistant_text,
            "reason": candidate.reason,
            "suggested_next_step": candidate.suggested_next_step,
            "journey_guidance": candidate.journey_guidance,
            "can_auto_apply": candidate.can_auto_apply,
            "tags": candidate.tags,
        })
    return {
        "engine": contract,
        "policy": {
            "language": "Traditional Chinese only",
            "tone": "warm phone-service secretary; human, precise, not over-chatty",
            "phase": "review suggestions only; do not activate answers automatically",
            "privacy": "payload is redacted; do not request or reconstruct PII",
            "high_risk": "medical, emergency, privacy, pricing, policy require human review",
            "navigation_model": "Amap-style: keep the customer's current route, avoid returning to the start, offer one useful reroute.",
            "service_completion_model": "Taobao-style: detect sales, quote, handoff, or after-sales intent; preserve context; summarize known facts; ask only the missing key detail; help the customer finish the task.",
            "handoff_context": "When human handoff is needed, pass the customer's need, category, prior answers, and contact fields so the customer does not repeat themselves.",
            "empty_warmth_denied": "Do not write warm but useless replies. Warmth must be paired with a concrete answer or next step.",
            "brand_voice": "XunYi/UT brand voice: caring technology for family and care institutions; warm, attentive, trustworthy, Taiwan Traditional Chinese, never exaggerated; prefer Taiwan service phrasing such as '我先幫您整理', '方便的話', and '可以直接回我' over command-like questionnaire wording.",
            "answer_shape": "Use: acknowledge customer's situation -> answer with XunYi-specific value -> offer one precise next step.",
            "provider_neutral": "These rules apply equally to DeepSeek, Gemini, GPT, Grok, and custom engines.",
        },
        "candidates": safe_candidates,
    }


def build_draft_prompt_payload(candidates: Iterable[LearningCandidate], *, limit: int = 30,
                               engine_provider: str | None = None) -> dict[str, Any]:
    """Build the strict payload sent to DeepSeek for review-only draft suggestions."""
    return {
        "system_prompt": DRAFT_SYSTEM_PROMPT,
        "input": build_provider_payload(candidates, limit=limit, engine_provider=engine_provider),
    }


def parse_draft_suggestions(provider_result: dict[str, Any],
                            candidates: Iterable[LearningCandidate]) -> list[DraftSuggestion]:
    """Validate provider draft output and keep all suggestions review-only."""
    by_id = {candidate.id: candidate for candidate in candidates}
    raw_items = provider_result.get("draft_suggestions", [])
    if not isinstance(raw_items, list):
        raise ValueError("draft_suggestions must be a list")
    suggestions: list[DraftSuggestion] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        candidate_id = str(raw.get("candidate_id", "")).strip()
        candidate = by_id.get(candidate_id)
        if candidate is None:
            continue
        risk = str(raw.get("risk_level") or candidate.risk_level)
        status = str(raw.get("status") or "review_only")
        if candidate.risk_level == "L3" or risk == "L3":
            status = "manual_review"
            revised = ""
            next_action = "高風險候選需人工審核，不得直接產生可上線回答。"
        else:
            status = "review_only"
            revised = redact_for_external_model(str(raw.get("revised_answer", ""))).strip()[:600]
            next_action = str(raw.get("next_action", "送入回答修訂審核。")).strip()[:200]
        suggestions.append(DraftSuggestion(
            candidate_id=candidate_id,
            status=status,
            revised_answer=revised,
            rationale=redact_for_external_model(str(raw.get("rationale", ""))).strip()[:300],
            risk_level=candidate.risk_level,
            next_action=redact_for_external_model(next_action),
        ))
    return suggestions


def draft_suggestion_report(suggestions: Iterable[DraftSuggestion]) -> dict[str, Any]:
    items = [asdict(suggestion) for suggestion in suggestions]
    status_counts: dict[str, int] = {}
    for item in items:
        status_counts[item["status"]] = status_counts.get(item["status"], 0) + 1
    return {
        "generated_at": int(time.time()),
        "phase": "phase4-review-only-drafts",
        "total_suggestions": len(items),
        "status_counts": status_counts,
        "draft_suggestions": items,
    }


def load_draft_report(path: Path | None = None) -> dict[str, Any]:
    report_path = path or LATEST_DRAFTS_PATH
    if not report_path.exists():
        return {
            "phase": "phase4-review-only-drafts",
            "total_suggestions": 0,
            "status_counts": {},
            "draft_suggestions": [],
            "missing": True,
        }
    data = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("draft suggestion report must be a JSON object")
    suggestions = data.get("draft_suggestions", [])
    if not isinstance(suggestions, list):
        raise ValueError("draft_suggestions must be a list")
    return data


def load_draft_review_items(report_path: Path | None = None,
                            decisions_path: Path | None = None) -> list[dict[str, Any]]:
    report = load_draft_report(report_path)
    decisions = load_draft_review_decisions(decisions_path)
    items: list[dict[str, Any]] = []
    for raw in report.get("draft_suggestions", []):
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        item_id = draft_item_id(item)
        decision = decisions.get(item_id)
        item.update({
            "id": item_id,
            "review_status": str(decision.get("action", "pending")) if decision else "pending",
            "decision_note": str(decision.get("note", "")) if decision else "",
            "can_publish_directly": False,
        })
        items.append(item)
    return items


def mark_draft_review_item(item_id: str, action: str, actor: str, note: str = "",
                           report_path: Path | None = None,
                           decisions_path: Path | None = None) -> None:
    if action not in {"reviewed", "rejected", "proposed"}:
        raise ValueError("invalid_draft_review_action")
    for item in load_draft_review_items(report_path, decisions_path):
        if item["id"] == item_id:
            if item["review_status"] != "pending":
                raise ValueError("draft_review_item_not_pending")
            append_draft_review_decision(item_id, action, actor, note, decisions_path)
            return
    raise ValueError("draft_review_item_not_found")


def _candidate_by_id(report_path: Path | None = None) -> dict[str, dict[str, Any]]:
    report = load_report(report_path)
    return {
        str(item.get("id")): item
        for item in report.get("candidates", [])
        if isinstance(item, dict) and item.get("id")
    }


def _clip_customer_field(text: str, limit: int) -> str:
    value = re.sub(r"\s+", " ", redact_for_external_model(text or "")).strip()
    return value[:limit].rstrip()


def build_draft_knowledge_proposal(item_id: str, *,
                                   draft_report_path: Path | None = None,
                                   candidate_report_path: Path | None = None,
                                   decisions_path: Path | None = None) -> dict[str, str]:
    """Build a review-only knowledge proposal payload from one draft item.

    This does not write to DB and does not publish.  It only prepares the same
    customer-facing fields that `knowledge_changes.propose` will validate.
    """
    target: dict[str, Any] | None = None
    for item in load_draft_review_items(draft_report_path, decisions_path):
        if item.get("id") == item_id:
            target = item
            break
    if target is None:
        raise ValueError("draft_review_item_not_found")
    if target.get("review_status") != "pending":
        raise ValueError("draft_review_item_not_pending")
    if target.get("status") == "manual_review" or target.get("risk_level") == "L3":
        raise ValueError("draft_requires_manual_review")

    answer = _clip_customer_field(str(target.get("revised_answer", "")), 300)
    if not answer:
        raise ValueError("draft_answer_empty")

    candidate_id = str(target.get("candidate_id", ""))
    candidate = _candidate_by_id(candidate_report_path).get(candidate_id)
    if not candidate:
        raise ValueError("draft_candidate_context_missing")

    tenant = _clip_customer_field(str(candidate.get("tenant", "")), 80)
    question = _clip_customer_field(str(candidate.get("redacted_customer_text", "")), 200)
    if not tenant or not question:
        raise ValueError("draft_candidate_context_missing")

    issue_type = _clip_customer_field(str(candidate.get("issue_type", "unknown")), 80)
    reason = _clip_customer_field(
        "；".join(part for part in [
            f"智慧學習候選 {candidate_id}",
            f"問題類型 {issue_type}",
            str(target.get("rationale", "")),
            str(target.get("next_action", "")),
        ] if part),
        1000,
    )
    if len(reason) < 3:
        raise ValueError("draft_reason_empty")

    return {
        "tenant": tenant,
        "question": question,
        "answer": answer,
        "reason": reason,
    }


def candidate_report(candidates: Iterable[LearningCandidate]) -> dict[str, Any]:
    items = [asdict(candidate) for candidate in candidates]
    issue_counts: dict[str, int] = {}
    risk_counts: dict[str, int] = {}
    for item in items:
        issue_counts[item["issue_type"]] = issue_counts.get(item["issue_type"], 0) + 1
        risk_counts[item["risk_level"]] = risk_counts.get(item["risk_level"], 0) + 1
    return {
        "generated_at": int(time.time()),
        "phase": "phase1-read-only",
        "total_candidates": len(items),
        "issue_counts": issue_counts,
        "risk_counts": risk_counts,
        "candidates": items,
    }


def load_report(path: Path | None = None) -> dict[str, Any]:
    report_path = path or LATEST_REPORT_PATH
    if not report_path.exists():
        return {
            "phase": "phase1-read-only",
            "total_candidates": 0,
            "issue_counts": {},
            "risk_counts": {},
            "candidates": [],
            "missing": True,
        }
    data = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("self-learning report must be a JSON object")
    candidates = data.get("candidates", [])
    if not isinstance(candidates, list):
        raise ValueError("self-learning report candidates must be a list")
    return data


def load_turns_from_json(path: Path) -> list[ConversationTurn]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        rows = data.get("turns", [])
    else:
        rows = data
    if not isinstance(rows, list):
        raise ValueError("input JSON must be a list or object with turns")
    turns: list[ConversationTurn] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        turns.append(ConversationTurn(
            conversation_id=str(row.get("conversation_id", "")),
            tenant=str(row.get("tenant", row.get("slug", "uttec")) or "uttec"),
            customer_text=str(row.get("customer_text", row.get("question", "")) or ""),
            assistant_text=str(row.get("assistant_text", row.get("answer", "")) or ""),
            latency_ms=int(row["latency_ms"]) if row.get("latency_ms") is not None else None,
            model_used=str(row.get("model_used", "") or ""),
            top_score=float(row["top_score"]) if row.get("top_score") is not None else None,
            conversation_status=str(row.get("conversation_status", row.get("status", "bot")) or "bot"),
            created_at=str(row.get("created_at", "") or ""),
            previous_customer_text=str(row.get("previous_customer_text", "") or ""),
        ))
    return turns


# ---------------------------------------------------------------------------
# 定期排程（照 app/opening_summary.py 的形狀：一次可測、迴圈只睡與呼叫、
# 防重狀態存檔案、單次例外吞掉記 log）
# ---------------------------------------------------------------------------

# 與 scripts/run_self_learning.py 的 READ_ONLY_SQL 同形；排程路徑不經命令列入口，
# 但參數編號必須連號（$1/$2/$3），否則 Postgres 會拋 IndeterminateDatatypeError。
_SCHEDULE_READ_ONLY_SQL = """
WITH assistant_messages AS (
    SELECT a.id, a.conversation_id, a.content AS assistant_text,
           a.model_used, a.top_score, a.latency_ms, a.created_at,
           c.status AS conversation_status, t.slug AS tenant
      FROM messages a
      JOIN conversations c ON c.id = a.conversation_id
      JOIN tenants t ON t.id = c.tenant_id
     WHERE a.role = 'assistant'
       AND t.slug = $1
       AND a.created_at >= NOW() - ($3::int * INTERVAL '1 hour')
     ORDER BY a.created_at DESC
     LIMIT $2
)
SELECT s.*, u.content AS customer_text,
       p.content AS previous_customer_text
  FROM assistant_messages s
  JOIN LATERAL (
      SELECT content FROM messages u
       WHERE u.conversation_id = s.conversation_id
         AND u.role = 'user'
         AND u.created_at <= s.created_at
       ORDER BY u.created_at DESC, u.id DESC
       LIMIT 1
  ) u ON TRUE
  LEFT JOIN LATERAL (
      SELECT content FROM messages p
       WHERE p.conversation_id = s.conversation_id
         AND p.role = 'user'
         AND p.created_at < s.created_at
       ORDER BY p.created_at DESC, p.id DESC
       OFFSET 1 LIMIT 1
  ) p ON TRUE
 ORDER BY s.created_at DESC
"""


def load_schedule_state(path: Path | None = None) -> dict:
    state_path = path or SCHEDULE_STATE_PATH
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception:
        logger.exception("智慧學習排程狀態檔讀取失敗，以空狀態繼續")
        return {}


def save_schedule_state(state: dict, path: Path | None = None) -> None:
    state_path = path or SCHEDULE_STATE_PATH
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(state_path)


async def collect_turns_from_pool(pool, tenant: str, *, limit: int = 100,
                                  hours: int = 24) -> list[ConversationTurn]:
    """Read-only：從連線池撈對話回合，不寫資料庫。"""
    async with pool.acquire() as conn:
        rows = await conn.fetch(_SCHEDULE_READ_ONLY_SQL, tenant, limit, hours)
    turns: list[ConversationTurn] = []
    for row in rows:
        data = dict(row)
        turns.append(ConversationTurn(
            conversation_id=str(data.get("conversation_id", "")),
            tenant=str(data.get("tenant", tenant)),
            customer_text=str(data.get("customer_text") or ""),
            assistant_text=str(data.get("assistant_text") or ""),
            latency_ms=int(data["latency_ms"]) if data.get("latency_ms") is not None else None,
            model_used=str(data.get("model_used") or ""),
            top_score=float(data["top_score"]) if data.get("top_score") is not None else None,
            conversation_status=str(data.get("conversation_status") or "bot"),
            created_at=str(data.get("created_at") or ""),
            previous_customer_text=str(data.get("previous_customer_text") or ""),
        ))
    return turns


async def run_self_learning_once(
    app,
    now: datetime | None = None,
    state_path: Path | None = None,
    report_path: Path | None = None,
    *,
    limit: int = 100,
    hours: int = 24,
    slow_threshold_ms: int = 8000,
) -> dict[str, Any] | None:
    """跑一次智慧學習分析並寫入候選報告。同一天已跑過則跳過（回傳 None）。

    防重狀態寫進檔案，服務重啟後同一天不會再跑一遍。
    # 蓄意違規錨點：拿掉下面 `if ran.get(day_key): return None`，
    # tests/test_self_learning_schedule.py 的同日防重那一條必須變紅。
    """
    now = now or datetime.now(TAIPEI)
    state = load_schedule_state(state_path)
    day_key = now.astimezone(TAIPEI).date().isoformat()
    ran = state.setdefault("ran", {})
    if ran.get(day_key):
        return None

    all_candidates: list[LearningCandidate] = []
    for tenant in app.state.tenants.all():
        turns = await collect_turns_from_pool(
            app.state.pool, tenant.slug, limit=limit, hours=hours)
        all_candidates.extend(
            analyze_turns(turns, slow_threshold_ms=slow_threshold_ms))

    report = candidate_report(all_candidates)
    out = report_path or LATEST_REPORT_PATH
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    ran[day_key] = datetime.now(TAIPEI).isoformat()
    save_schedule_state(state, state_path)
    return report


async def self_learning_loop(app, sleep_seconds: int = 60) -> None:
    """無限迴圈：呼叫一次、吞例外、睡覺。測試測的是 run_self_learning_once。"""
    while True:
        try:
            await run_self_learning_once(app)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("智慧學習背景迴圈失敗，下一輪自動重試")
        await asyncio.sleep(sleep_seconds)
