"""Derived conversation state for short-context customer-service routing."""
from __future__ import annotations

from dataclasses import dataclass, field
import re

from .input_normalizer import normalize_basic_input


def _plain(text: str) -> str:
    normalized = normalize_basic_input(text or "")
    value = re.sub(r"^[^\w\u4e00-\u9fff]+|[！？!?。]+$", "", normalized).lower()
    return re.sub(r"\s+", "", value)


@dataclass(frozen=True)
class ConversationState:
    role_guess: str = "unknown"
    intent_guess: str = "unknown"
    lead_stage: str = "browse"
    last_menu_kind: str | None = None
    handoff_readiness: int = 0
    suggested_route: str | None = None
    reasons: tuple[str, ...] = field(default_factory=tuple)


def derive_conversation_state(message: str, history: list[dict] | None = None) -> ConversationState:
    """Infer a bounded state from recent visible dialogue only.

    This is intentionally non-persistent.  It gives routing a little memory
    without changing the database or treating the guess as customer truth.
    """
    history = history or []
    current = _plain(message)
    recent_parts = [
        _plain(str(item.get("content") or ""))
        for item in history[-6:]
        if item.get("role") in {"user", "assistant", "system"}
    ]
    context = "".join(recent_parts)
    # 機器人自己的例子和選單不能成為顧客的身分／購買意圖證據。
    # 全部可見文字仍供 last_menu_kind 判斷「剛才提供哪個入口」；
    # role、intent 與轉單成熟度只讀顧客說過的話。
    customer_context = "".join(
        _plain(str(item.get("content") or ""))
        for item in history[-6:]
        if item.get("role") == "user"
    )
    customer_combined = f"{customer_context}{current}"
    reasons: list[str] = []

    role_guess = _role_guess(customer_combined, reasons)
    intent_guess = _intent_guess(customer_combined, current, reasons)
    last_menu_kind = _last_menu_kind(context)
    readiness = _handoff_readiness(role_guess, intent_guess, customer_combined, current, reasons)
    lead_stage = "handoff_ready" if readiness >= 4 else "qualified" if readiness >= 2 else "browse"
    suggested_route = _suggested_route(role_guess, intent_guess, readiness,
                                       current, customer_combined)

    return ConversationState(
        role_guess=role_guess,
        intent_guess=intent_guess,
        lead_stage=lead_stage,
        last_menu_kind=last_menu_kind,
        handoff_readiness=readiness,
        suggested_route=suggested_route,
        reasons=tuple(reasons),
    )


def _role_guess(text: str, reasons: list[str]) -> str:
    if re.search(r"(日照|長照|照護機構|醫療機構|醫療院所|機構|住民|中心)", text):
        reasons.append("role:institution")
        return "institution"
    if re.search(r"(醫師|個管師|照管|健康管理師|臨床)", text):
        reasons.append("role:care_professional")
        return "care_professional"
    if re.search(r"(藥局|輔具商|通路|代理|經銷)", text):
        reasons.append("role:partner")
        return "partner"
    if re.search(r"(物流|倉儲|倉庫|車隊|貨物|籠車|棧板|api)", text):
        reasons.append("role:logistics")
        return "logistics"
    if re.search(r"(家屬|家人|媽媽|爸爸|阿嬤|阿公|長輩|失智)", text):
        reasons.append("role:family")
        return "family"
    return "unknown"


def _intent_guess(text: str, current: str, reasons: list[str]) -> str:
    if re.search(r"(報價|詢價|估價|多少錢|方案怎算|費用|價格)", text):
        reasons.append("intent:quote")
        return "quote"
    if re.search(r"(導入|合作|採購|大量|評估|想用|可以用|能用|管理)", text):
        reasons.append("intent:implementation")
        return "implementation"
    if re.search(r"(外出安全|外出管理|自行離開|出入口|警示|提醒|通知)", text):
        reasons.append("intent:outdoor_safety")
        return "outdoor_safety"
    if re.search(r"(客服|真人|留言|聯絡)", current):
        reasons.append("intent:handoff")
        return "handoff"
    if re.search(r"(產品|鞋墊|定位器|app|ultratag|規格|尺寸|安裝|下載)", text):
        reasons.append("intent:product")
        return "product"
    return "unknown"


def _last_menu_kind(context: str) -> str | None:
    checks = (
        ("daycare_outdoor", r"外出安全|外出管理|團體外出|出入口提醒"),
        ("daycare_module", r"日照照護模組|日照模組|多人照護"),
        ("partner_institution", r"醫療／長照機構|醫療/長照機構|醫療長照機構"),
        ("quote", r"方案報價|報價方向|不同情境算法"),
        ("product", r"ai智慧定位鞋墊|定位鞋墊|ultratag"),
        ("commerce", r"付款|發票|配送|退貨|購物須知"),
    )
    for kind, pattern in checks:
        if re.search(pattern, context):
            return kind
    return None


def _handoff_readiness(
    role_guess: str,
    intent_guess: str,
    combined: str,
    current: str,
    reasons: list[str],
) -> int:
    score = 0
    if role_guess in {"institution", "logistics", "partner"}:
        score += 2
    elif role_guess in {"family", "care_professional"}:
        score += 1
    if intent_guess in {"quote", "implementation", "handoff"}:
        score += 3
    elif intent_guess == "outdoor_safety":
        score += 2
    if re.search(r"(都有|都要|全部|全都要|可以導入|想報價|直接報價|請專人)", current):
        score += 1
    if re.search(r"(不滿|生氣|太慢|答不準|聽不懂)", combined):
        score += 1
    score = min(score, 5)
    if score:
        reasons.append(f"handoff_readiness:{score}")
    return score


def _suggested_route(
    role_guess: str,
    intent_guess: str,
    readiness: int,
    current: str,
    combined: str,
) -> str | None:
    ready_word = re.fullmatch(
        r"(?:都有|都要|都需要|都可以|全部|全部都要|全都要|想報價|可以導入嗎|可以導入|報價|方案)",
        current,
    )
    if role_guess == "institution" and readiness >= 4:
        if ready_word or intent_guess in {"quote", "implementation", "outdoor_safety"}:
            return "institution_service_ready"
    if role_guess == "logistics" and readiness >= 4 and re.search(r"(報價|導入|追蹤|管理|api)", combined):
        return "logistics_detail"
    if role_guess == "partner" and readiness >= 4 and re.search(r"(合作|代理|通路|報價|採購)", combined):
        return "partner_agent_detail"
    return None
