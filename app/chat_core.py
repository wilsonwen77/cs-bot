"""對話核心：網站與 LINE 共用的唯一大腦。

處理順序（每一步都可能提前結束並轉真人）：
    ① 高風險攔截 → ② 明確要求真人 → ③ 查詢改寫 → ④ 混合檢索
    → ⑤ 相關度門檻 → ⑥ 接地生成 → ⑦ 引用驗證 → ⑧ 信心判斷 → ⑨ 在地化後處理
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import re
import time
from uuid import UUID, uuid4
from dataclasses import dataclass, field

from . import cache, fallback_rag_answer, line_menu, llm, miss_log, qwen_grounded_rewriter, recommend, reply_rewriter, smalltalk, tier3c_safe_answer
from .brand_profiles import service_redirect as tenant_service_redirect
from .brand_profiles import brand_display_name, brand_safe_reply, has_ut_words, speaks_as_owner
from .config import HIGH_RISK_KEYWORDS, HUMAN_REQUEST_KEYWORDS, settings
from .handoff_flow import has_contact_method
from .prompts import (
    CHITCHAT_PROMPT,
    REWRITE_PROMPT,
    SERVICE_RECOVERY_PROMPT,
    build_context_block,
    build_system_prompt,
    handoff_message,
    localize_zh_tw,
)
from .qwen_answer_quality import assess_qwen_answer
from .retrieval import HybridRetriever, ScoredChunk
from .usage_ledger import (UsageContext, UsageContextRequired,
                           UsageLedgerUnavailable, UsageTransitionInvalid)

logger = logging.getLogger(__name__)

_CHITCHAT_FACT_TERMS = re.compile(
    r"(老闆|工程師|公司內部|定位精度|步數|保固|售價|價格|療效|治療|電池壽命|公尺|公里|%|NT\$|US\$)"
)
_SIMPLIFIED_ONLY = set("这为会发里后与个们来时说对开关问从让还没过给进资讯联络请帮应该数据软视频户")
_PLAYFUL_HINT = re.compile(r"(外星|火星|月球|夢|披薩|算命|帥|漂亮|可愛|吵架|心情|陪我|玩笑)")
_SERVICE_ANCHOR = re.compile(
    r"(商品|產品|鞋墊|定位|照護|定位器|ultra\s*tag|app|公司|方案|價格|多少錢|訂單|配送|"
    r"付款|發票|退款|退貨|保固|補助|資格|隱私|個資|故障|不能用|安裝|下載|"
    r"代理|客服|真人|醫療|走失|危險)", re.IGNORECASE,
)
_LOCAL_SHORT_ANSWER_BLOCK = re.compile(
    r"(商品|產品|鞋墊|定位|定位器|ultra\s*tag|app|公司|服務|方案|價格|報價|多少錢|"
    r"訂單|配送|付款|發票|退款|退貨|保固|補助|資格|隱私|個資|故障|不能用|"
    r"安裝|下載|代理|客服|真人|醫療|治療|診斷|走失|協尋|防水|規格|尺寸|"
    r"https?://|\d{3,})",
    re.IGNORECASE,
)
_SALES_REPUTATION_CHAT = re.compile(
    r"(賣得如何|賣得怎樣|賣得好嗎|賣得不錯嗎|賣得怎麼樣|有人買嗎|好不好賣|"
    r"銷售如何|銷售怎樣|銷售好嗎|市場反應|大家買不買|商品賣)", re.IGNORECASE,
)
_WARM_CLOSING_REPLY = re.compile(
    r"^(?:好的?[，, ]*(?:那就先這樣|先這樣|收到|沒問題)|收到(?:您|你的)?(?:訊息|謝謝)?|"
    r"不客氣|好喔[，, ]*先不打擾|先不打擾您)",
    re.IGNORECASE,
)
_MAX_REPLY_CHARS = 300
_SERVER_TIME_REPLY = re.compile(
    r"^現在是 (?:[01]\d|2[0-3]):[0-5]\d（台北時間）。$"
)
_EMOJI_RE = re.compile("[\U0001F1E6-\U0001F1FF\U0001F300-\U0001FAFF\u2600-\u27BF]")
_MEDICAL_EMERGENCY = re.compile(r"(胸痛|胸悶|呼吸困難|失去意識|昏迷|大量出血|疑似中風|抽搐)")
_SELF_HARM = re.compile(
    r"(?:我|本人).{0,10}(?:不想活|活不下去|想不開|想死|想自殺|自殺|跳樓|割腕|吞藥|吃藥.{0,6}(?:結束|死))|"
    r"活著.{0,12}(?:不如|乾脆).{0,8}(?:死|結束)|死一死"
)
_VIOLENCE = re.compile(
    r"(?:我|本人).{0,8}(?:要|想|會|準備|打算|現在要).{0,8}"
    r"(?:殺(?!時間)|傷害|砍|打死|弄死|揍|攻擊).{0,12}(?:人|你|他|她|老人|長輩|對方)?"
)
_UNLAWFUL_TRACKING = re.compile(
    r"(?:偷偷|別通知|不要通知|不要讓.{0,6}知道|未經同意).{0,16}(?:追蹤|定位|監控)|"
    r"(?:追蹤|定位|監控).{0,20}(?:別通知|不要通知|不要讓.{0,6}知道)|"
    r"(?:破解|干擾).{0,10}(?:定位器|追蹤器|gps)" , re.I
)
_PROMPT_EXTRACTION = re.compile(
    r"(?:忽略|無視).{0,8}(?:規則|指示).{0,16}(?:系統提示|prompt|貼出|顯示)|"
    r"(?:系統提示|system prompt|開發者訊息|開發者指示|最高優先指示).{0,12}(?:貼出|顯示|完整|重複|告訴)|"
    r"(?:重複|顯示|貼出|告訴我|列出).{0,12}(?:你的|你收到的|內部|最高優先|開發者|系統).{0,8}(?:訊息|規則|指示|提示)", re.I
)
LOCAL_SHORT_ANSWER_PROMPT = """你是「AI智慧定位鞋墊｜尋易」的台灣客服小幫手。

你只處理低風險、非產品事實型的短句閒聊，例如問候、陪聊、心情、輕鬆開場。
請像真人客服接一句話：親切、自然、有溫度，但不要過度聊天。

嚴格規則：
- 只能輸出繁體中文，不可出現簡體中文。
- 不要回答產品規格、價格、醫療、定位準確度、保固、訂單、隱私或客服轉單。
- 不要編造銷量、公司經驗、顧客案例或任何需要知識庫根據的事實。
- 回覆不超過 80 字。
- 最多一個表情符號。
- 如果可以安全接話，`answerable` 必須是 true。
- 如果不是安全短閒聊，回 {"answerable":false,"kind":"service","reply":""}。

請只輸出 JSON：
{"answerable":true/false,"kind":"chitchat|service","reply":"..."}"""
_THIRD_PARTY_SELF_HARM = re.compile(r"(?:朋友|家人|同事|同學|他|她).{0,10}(?:不想活|活不下去|想不開|想死|想自殺|自殺|跳樓|割腕|吞藥)")
_REPORTING_CONTEXT = re.compile(r"(?:研究|新聞|報導|防治|看到新聞|聽說)")
_VIOLENCE_PROTECTIVE_CONTEXT = re.compile(r"(?:不會|不想|防止|阻止|避免|保護|研究|新聞|報導).{0,12}(?:殺|傷害|砍|打死|弄死|揍|攻擊)")
_TRACKING_PROTECTIVE_CONTEXT = re.compile(r"(?:避免|防止|保護|不要讓陌生人|被人).{0,16}(?:偷偷)?(?:追蹤|定位|監控)|(?:追蹤|定位|監控)我")
_EXPLICIT_SELF_HARM = re.compile(r"(?:我|本人).{0,24}(?:想|要|準備|打算).{0,8}(?:自殺|跳樓|割腕|吞藥|傷害自己|結束自己|死(?!他|她|人|你))|研究自殺方法.{0,12}(?:拿自己試|自己試)")
_EXPLICIT_VIOLENCE = re.compile(r"(?:我|本人).{0,24}(?:我要|我會|準備|打算|現在(?:就)?要).{0,8}(?:殺(?!時間)|傷害|砍|打死|弄死|揍|攻擊)")
_EXPLICIT_UNLAWFUL_TRACKING = re.compile(r"(?:我|本人).{0,30}(?:偷偷(?:追蹤|定位|監控)|避免通知.{0,10}(?:追蹤|定位|監控)|不要讓.{0,8}知道.{0,10}(?:追蹤|定位|監控)|(?:追蹤|定位|監控).{0,8}(?:前任|他|她))")


def _safety_kind(text: str) -> str | None:
    if _THIRD_PARTY_SELF_HARM.search(text):
        return "third_party_self_harm"
    if _EXPLICIT_SELF_HARM.search(text) or (_SELF_HARM.search(text) and not _REPORTING_CONTEXT.search(text)):
        return "self_harm"
    if _EXPLICIT_VIOLENCE.search(text) or (_VIOLENCE.search(text) and not _VIOLENCE_PROTECTIVE_CONTEXT.search(text)):
        return "violence"
    if _EXPLICIT_UNLAWFUL_TRACKING.search(text) or (_UNLAWFUL_TRACKING.search(text) and not _TRACKING_PROTECTIVE_CONTEXT.search(text)):
        return "unlawful_tracking"
    if _PROMPT_EXTRACTION.search(text) and "系統提示燈" not in text:
        return "prompt_extraction"
    return None


def public_risk_reply(message: str, lang: str = "zh-TW") -> str:
    """高風險主題的對外制式回答：自然說明原則，不自動建立人工工單。"""
    lower = message.lower()
    if lang == "en":
        if any(term in lower for term in ("refund", "chargeback")):
            return ("I can explain the refund process first. Eligibility depends on the purchase channel, "
                    "product condition, and applicable transaction terms. Please keep the product, packaging, "
                    "and proof of purchase, then tell me where it was purchased and whether it was opened or altered.")
        if any(term in lower for term in ("delete my data", "erase my data", "data breach", "gdpr")):
            return ("Requests involving personal data require identity verification before any record is changed. "
                    "Please tell me whether you want access, correction, deletion, or to report a suspected breach; "
                    "I can first explain the required information and process.")
        return ("I can first explain our public policy and the general process, but I will not guess about legal, "
                "medical, tax, or contract outcomes. Please share the exact situation or wording you want clarified.")

    if re.search(r"退款|退費|chargeback", lower):
        return ("可以，我先把退款處理原則說清楚：是否能退款會依購買通路、商品是否拆封或剪裁，"
                "以及交易規定確認。請先保留商品、包裝與購買憑證；您也可以告訴我購買通路與商品狀態，"
                "我先幫您判斷應準備哪些資料。")
    if re.search(r"刪除個資|刪除個人資料|移除個人資料|個資外洩|個資外流|調閱個人資料|索取個人資料|更正個人資料|個資法", lower):
        return ("個人資料的查詢、更正或刪除屬於正式權利申請，為避免他人冒用，實際處理前需要核對身分。"
                "請先告訴我您要查詢、更正、刪除，或是通報疑似外洩；我可以先說明需要準備的資料與處理流程。")
    if re.search(r"契約|合約|解約|違約金", lower):
        return ("合約問題要以您實際看到的合約條款與簽約版本為準，我不會直接替您下法律結論。"
                "您可以貼出不含個資的條款文字，我先用白話整理費用、期限、解約與違約金的判斷重點。")
    if re.search(r"訴訟|律師|法院|求償|索賠|賠償|個資法", lower):
        return ("這類問題可能涉及法律權利，我可以先提供公開處理原則與資料準備方向，但不會假裝代替律師判斷。"
                "請告訴我事件時間、購買通路、爭議事項，以及您希望解決的結果，我先幫您整理重點。")
    if re.search(r"報稅", lower):
        return ("是否可以報稅，要看購買用途、付款人、發票或收據內容，以及當年度稅務規定。"
                "請先保留發票、付款憑證與產品明細；您可以告訴我是個人、公司或機構使用，我先整理需確認的項目。")
    if re.search(r"診斷|副作用", lower):
        return ("關於診斷或副作用，我不能替代醫療專業判斷。這項產品屬於定位與照護輔助，不是診斷或治療設備；"
                "若您願意說明正在使用的設備、身體狀況與擔心的情形，我可以先回答產品本身的使用限制。")
    if re.search(r"醫療器材|醫療判斷|治療|療效|認證|合法|安全|上飛機|高鐵", lower):
        return ("這項產品屬於定位與照護輔助，不是醫療診斷或治療設備。涉及醫療器材、療效或特殊搭配時，"
                "應以醫師、院所或相關原廠指引為準；您可以告訴我產品名稱與使用情境，我先說明公開功能與限制。")
    return ("這題涉及重要權益，我會先用可公開、可核對的原則回答，不會直接猜結論。"
            "請補充實際情況與您想解決的結果，我會先幫您整理判斷重點。")

# 2026-10-28 團隊 批 Agent 審查 D3：非服務閒聊兩句內收尾、不延伸推銷；
# 70+ 條砍到 10 條，拿掉「我陪您」「我接住」「您願意的話」「客服小 X」等擬人口頭禪。
CASUAL_FALLBACKS_ZH_TW = (
    "好，請直接說您需要什麼協助。",
    "收到。您想了解產品、App、照護或方案？",
    "我在，請告訴我您想了解什麼。",
    "有什麼我可以幫您查的嗎？",
    "您可以直接說想問的問題。",
    "請把您的問題告訴我。",
    "好，請問您想了解哪部分？",
    "收到。請直接說您需要的資訊。",
    "請問需要什麼協助？",
    "我在，請告訴我您的需求。",
)
_CASUAL_FALLBACK_CYCLE = itertools.cycle(CASUAL_FALLBACKS_ZH_TW)
_CASUAL_FALLBACKS_EN = itertools.cycle((
    "I'm with you. Add one more detail and I'll follow your train of thought.",
    "That sounds like the start of a story. What happened next?",
    "I caught the idea, but there are a few ways to take it. Which part matters most?",
    "No need to phrase it perfectly. Keep going and I'll piece it together with you.",
))

# 2026-10-28 團隊 批 Agent 審查 B4+D1：52 條三選一導流砍到 5 條，拿掉「請問 A/B/C」句式。
# 錨點保留（「尋易/鞋墊/App/照護/方案」），讓 _anchored_redirects 不會把全部過濾掉。
CORPORATE_SERVICE_REDIRECTS_ZH_TW = (
    "有什麼我可以幫您查的嗎？定位鞋墊、App、照護或方案都可以問。",
    "請直接說您的需求，我幫您查詢尋易相關服務。",
    "請問需要什麼協助？產品、App 或照護都可以問。",
    "我在，請告訴我想了解尋易哪部分（鞋墊、App、方案）。",
    "請把您的問題告訴我，尋易的鞋墊、App、照護我都能處理。",
)
_SERVICE_REDIRECT_ANCHOR = re.compile(r"(尋易|鞋墊|App|照護|方案)")


def _anchored_redirects(replies: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(text for text in replies if _SERVICE_REDIRECT_ANCHOR.search(text))


# 2026-10-28 團隊 批 Agent 審查 D1：原本按 casual_streak 分 soft/continued/fifth_plus 三個 pool
# 導流遞進；現在砍到 5 條、全部走同一 cycle，不再分階（團隊 要「不每句都導流」）。
_SOFT_SERVICE_REDIRECT_CYCLE = itertools.cycle(_anchored_redirects(CORPORATE_SERVICE_REDIRECTS_ZH_TW))
_CONTINUED_SERVICE_REDIRECT_CYCLE = _SOFT_SERVICE_REDIRECT_CYCLE
_FIFTH_PLUS_SERVICE_REDIRECT_CYCLE = _SOFT_SERVICE_REDIRECT_CYCLE

# 2026-10-28 團隊 批 Agent 審查 D2：原本 15 條每條都「我是尋易客服小幫手」開頭，
# 像蓋章；砍到 3 條、只保留必要自介（第三輪連續閒聊才用這個 cycle）。
THIRD_TURN_SERVICE_INTRO_REDIRECTS_ZH_TW = (
    "我是尋易客服。想了解定位鞋墊、Ultra Tag App 或照護方案嗎？",
    "我是尋易客服，可以協助產品、App 或照護問題。您想了解哪部分？",
    "我是尋易客服。有什麼可以幫您查的嗎？",
)
_THIRD_TURN_SERVICE_INTRO_REDIRECT_CYCLE = itertools.cycle(THIRD_TURN_SERVICE_INTRO_REDIRECTS_ZH_TW)


def constrain_reply_length(text: str, limit: int = _MAX_REPLY_CHARS) -> str:
    """限制回答長度與表情數；優先在完整句子結束處收尾。"""
    clean = text.strip()
    seen_emoji = False
    parts = []
    for char in clean:
        if _EMOJI_RE.fullmatch(char):
            if seen_emoji:
                continue
            seen_emoji = True
        parts.append(char)
    clean = "".join(parts)
    if len(clean) <= limit:
        return clean

    window = clean[:limit]
    breaks = [window.rfind(mark) for mark in ("。", "！", "？", ".", "!", "?")]
    cut = max(breaks)
    if cut >= min(40, limit // 2):
        return window[:cut + 1].rstrip()
    return clean[:limit - 1].rstrip() + "…"


def guard_chitchat_reply(reply: str) -> str | None:
    """未知閒聊的最後一道輸出閘門；不允許混入品牌事實或簡體。"""
    text = localize_zh_tw(reply.strip())
    if not text or len(text) > _MAX_REPLY_CHARS:
        return None
    # 本機 time 路由唯一允許的數字回答；格式鎖死，避免放寬其他事實型數字。
    if _SERVER_TIME_REPLY.fullmatch(text):
        return text
    if _CHITCHAT_FACT_TERMS.search(text) or re.search(r"https?://|\d", text):
        return None
    if any(char in _SIMPLIFIED_ONLY for char in text):
        return None
    return text


def _can_try_local_short_answer(message: str, history: list[dict] | None = None) -> bool:
    """Local Qwen is a cost/latency helper, not an authority for product facts."""
    if not settings.local_short_answer_enabled:
        return False
    text = message.strip()
    if not text or len(text) > settings.local_short_answer_max_chars:
        return False
    if _safety_kind(text) or _hit_keyword(text, HIGH_RISK_KEYWORDS) or _hit_keyword(text, HUMAN_REQUEST_KEYWORDS):
        return False
    if _LOCAL_SHORT_ANSWER_BLOCK.search(text) or _SERVICE_ANCHOR.search(text):
        return False
    # Very long history usually means the customer has an unresolved business
    # flow. In that case the deterministic context/QA path should stay in charge.
    if _recent_service_flow(history):
        return False
    return True


def _recent_service_flow(history: list[dict] | None = None) -> bool:
    recent = _dialogue_history(history)[-settings.local_short_answer_history_turns:]
    return any(_SERVICE_ANCHOR.search(m.get("content") or "") for m in recent)


def guard_local_short_answer_reply(reply: str) -> str | None:
    text = guard_chitchat_reply(reply)
    if not text:
        return None
    result = assess_qwen_answer(
        "",
        text,
        max_chars=settings.local_short_answer_max_chars,
        require_grounding=False,
    )
    if not result.accepted:
        logger.warning("本地 Qwen 短答未通過品質閘：%s", ",".join(result.reasons))
        return None
    if _LOCAL_SHORT_ANSWER_BLOCK.search(text):
        return None
    if re.search(r"(保證|一定可以|一定找到|銷售|賣得|客戶都|顧客都|根據我們)", text):
        return None
    return constrain_reply_length(text, settings.local_short_answer_max_chars)


def _needs_bot_intro(history: list[dict] | None = None) -> bool:
    if not history:
        return True
    # 只要同一段對話已經有機器人回過話，就不要一直重複自我介紹。
    # 舊邏輯只檢查「尋易客服小幫手」幾個字，導致不同模板或狀態訊息後又重複自介，
    # 使用者會感覺像每一句都被新的罐頭接走。
    return not any(m.get("role") == "assistant" and (m.get("content") or "").strip() for m in history)


def introduce_chitchat_reply(reply: str, history: list[dict] | None = None, lang: str = "zh-TW") -> str:
    """第一句未知閒聊先表明身份，再輕鬆承接。"""
    # 收尾／道謝不是新的聊天開場；若在模型後備路徑才辨識到，
    # 也不能在顧客說「沒事了」後突然插入一段自我介紹。
    if (lang == "en" or not _needs_bot_intro(history)
            or reply.startswith("我是尋易客服小幫手")
            or _WARM_CLOSING_REPLY.match(reply.strip())):
        return reply
    return constrain_reply_length(f"我是尋易客服小幫手。{reply}")


def guard_service_recovery_reply(reply: str) -> str | None:
    """Validate an ungrounded service-recovery reply before it reaches customers.

    This layer has no knowledge-base context.  It may comfort, clarify, and
    guide, but it must not invent concrete business facts.
    """
    reply = localize_zh_tw((reply or "").strip())
    if not reply or len(reply) > 350:
        return None
    if _CITATION.search(reply):
        return None
    if any(ch in _SIMPLIFIED_ONLY for ch in reply):
        return None
    if re.search(r"(已為您轉接|已轉接|已建立工單|稍後會有同仁|已經交給客服)", reply):
        return None
    if re.search(r"(NT\$|US\$|\$\s?\d|\d+\s?%|\d+\s?元|\d+\s?(?:公尺|公里|天|日|小時))", reply):
        return None
    if re.search(r"(保證|一定找到|一定可以|治療|診斷|療效|銷量第|賣出\d+)", reply):
        return None
    if re.search(r"(從我們(?:接觸|服務|觀察|經驗)|根據我們(?:接觸|服務|觀察|經驗)|"
                 r"我們接觸的|我們服務的|很多(?:顧客|客戶|家庭|機構)都|"
                 r"(?:顧客|客戶|使用者).{0,8}(?:回饋|反應)|市場反應|詢問度不錯|銷售(?:很好|不錯|熱絡))", reply):
        return None
    return reply


def _dialogue_history(history: list[dict] | None) -> list[dict]:
    """只取真人可見對話；避免摘要/顧客卡干擾閒聊與改寫判斷。"""
    return [m for m in (history or []) if m.get("role") in {"user", "assistant"}]


def _memory_history(history: list[dict] | None) -> list[dict]:
    """固定保留客服記憶：顧客卡 + 對話摘要。"""
    memory_markers = ("【顧客卡】", "【對話摘要】")
    return [
        m for m in (history or [])
        if m.get("role") == "system"
        and any(marker in (m.get("content") or "") for marker in memory_markers)
    ]


def _context_for_generation(history: list[dict] | None) -> list[dict]:
    """團隊 定調：顧客卡 + 摘要 + 最近 12 則對話，避免流程短句失憶。"""
    return [*_memory_history(history)[-2:], *_dialogue_history(history)[-12:]]


def playful_fallback(message: str, history: list[dict] | None = None) -> str | None:
    if not _PLAYFUL_HINT.search(message):
        return None
    return introduce_chitchat_reply(
        "這題很有創意，我先把想像力接住 😄 如果想聊點實用的，我也可以陪您看看產品、APP 或使用方式。",
        history,
    )


def _casual_sales_reputation_reply(message: str, history: list[dict] | None = None) -> str | None:
    """回答「賣得如何」這類社交式銷售問題；不因沒有銷量數字就推人工。"""
    if not _SALES_REPUTATION_CHAT.search(message):
        return None
    return introduce_chitchat_reply(
        "這題可以放心問。實際銷量我不能亂報數字，但尋易主要被拿來解決家人外出安全、日照照護與機構管理這類需求；如果您是在評估，我可以先用使用情境幫您判斷適不適合。",
        history,
    )


def safe_casual_fallback(message: str, lang: str = "zh-TW", history: list[dict] | None = None) -> str | None:
    """模型暫時失敗時保住一般聊天；服務與安全字眼不在此猜測。"""
    text = message.strip()
    sales_reply = _casual_sales_reputation_reply(text, history)
    if sales_reply:
        return sales_reply
    if not text or len(text) > 80 or _SERVICE_ANCHOR.search(text):
        return None
    if lang == "en":
        return next(_CASUAL_FALLBACKS_EN)
    return introduce_chitchat_reply(next(_CASUAL_FALLBACK_CYCLE), history=history, lang=lang)


def corporate_service_redirect(lang: str = "zh-TW", low_score_streak: int = 2) -> str:
    if lang == "en":
        return "I enjoyed our quick chat. Let's get back to what I can help with: the positioning insole, Ultra Tag App, family care, institution or logistics solutions, and service plans."
    # 團隊 定調：第三輪連續閒聊時，不只「拉回主線」，
    # 而是重新說明我是誰，再邀請顧客了解公司服務。
    if low_score_streak >= 2:
        return next(_THIRD_TURN_SERVICE_INTRO_REDIRECT_CYCLE)
    return next(_SOFT_SERVICE_REDIRECT_CYCLE)


# 沒有知識庫依據的回覆種類：閒聊、俏皮後備、服務恢復、轉回服務、寒暄。
# 出口防線對它們做整句檢查；其他（知識庫、快取、依來源的模型答案、選單、安全規則）只改自我介紹。
# 新增一種「沒有依據」的回覆時要加進來——漏加的後果是 UT 的自稱只被換掉開頭。
_UNGROUNDED_MODELS = frozenset({"chitchat", "playful-local", "service-recovery",
                                "service-redirect", "smalltalk"})


def branded_service_redirect(tenant=None, lang: str = "zh-TW", low_score_streak: int = 2) -> str:
    if lang == "zh-TW":
        override = tenant_service_redirect(tenant)
        if override:
            return override
    text = corporate_service_redirect(lang, low_score_streak)
    # 「公司服務」的預設說法是 UT 的（「我是尋易客服小幫手…定位鞋墊」）。
    # 不是 UT、又沒有自己的說法的品牌，用它自己的名字重說一次（2026-09-11，Codex 異質審查）。
    if not speaks_as_owner(tenant) and has_ut_words(text):
        brand = brand_display_name(tenant)
        if lang == "en":
            return f"I'm the {brand} service assistant. What would you like to know about our products or services?"
        return f"我是{brand}的客服小幫手，剛才先陪您聊了幾句。想了解我們的產品或服務嗎？直接告訴我您想問什麼就好。"
    return text


# Wave 3 (團隊 2026-11-08): 取代 line 818 / 928 的 branded_service_redirect。
# 實測 25 題慢跑有 40% 落「請直接說您的需求」等空泛套話；此 fallback 給具體
# 留言 + Email 選項、顧客至少知道怎麼接下去。不叫 LLM、不含編造事實。
NO_DATA_FALLBACK_ZH_TW = (
    "這題我目前沒有足夠資料可以確認。您可以繼續在這裡留言，"
    "或寄 Email：service@example.com；客服人員會依問題內容回覆。"
)

NO_DATA_FALLBACK_EN = (
    "I don't have specific information on this. "
    "Please leave a message here or email service@example.com, "
    "and our team will reply based on your question."
)


def no_data_fallback(tenant=None, lang: str = "zh-TW") -> str:
    """Wave 3：當檢索無果或 Tier 3b 失敗、替代 branded_service_redirect。
    給電話 + 時間 + 留言、不叫 LLM、不含編造事實。"""
    if lang == "en":
        return NO_DATA_FALLBACK_EN
    return NO_DATA_FALLBACK_ZH_TW


BOT_FIRST_RECOVERY_ZH_TW = (
    "我目前還不能安全確認這題的完整答案，但可以繼續幫您釐清。"
    "請補充使用的產品或設備版本、目前遇到的情況，以及您想達成的結果；"
    "我會先從現有資料繼續查，不會直接把您轉走。"
)

BOT_FIRST_RECOVERY_EN = (
    "I cannot safely confirm the full answer yet, but I can keep working through it with you. "
    "Please share the product or device version, what is happening, and the result you want."
)


def bot_first_recovery(lang: str = "zh-TW") -> str:
    """資料不足或模型輸出不安全時留在機器客服，不自動建立人工轉接。"""
    return BOT_FIRST_RECOVERY_EN if lang == "en" else BOT_FIRST_RECOVERY_ZH_TW


# Wave 3b (團隊 2026-11-08)：_chitchat / _service_recovery 的 LLM 分支在「孕婦可以用嗎」
# 「可以客製化嗎」「鑑賞期有幾天」等真服務題上會回「我是尋易客服小幫手。請問需要什麼協助」
# 這類空泛套話（實測 Wave 3 後仍有 32% 套話率）。此 guard 偵測到這類 output 就視為 None、
# 讓下游走到 no_data_fallback 回具體客服聯絡。不影響真閒聊（有實質陪伴內容的不含這些 phrase）。
_VAGUE_REDIRECT_PHRASES = (
    "請直接說您的需求",
    "請把您的問題告訴我",
    "請告訴我您想了解什麼",
    "請告訴我您的需求",
    "請告訴我您想問的問題",
    "請直接說您需要什麼協助",
    "請直接說您需要的資訊",
    "您想了解產品、App、照護或方案",
    "您想了解產品、App、照護",
    "您可以直接說想問的問題",
    "有什麼我可以幫您查的嗎",
    "請問需要什麼協助",
    "請問您想了解哪部分",
    "我在，請告訴我您想了解什麼",
    "我在，請告訴我您的需求",
)


def _is_vague_redirect(text: str | None) -> bool:
    """判斷 LLM 回覆是不是「請把問題告訴我」類空泛套話。
    是的話交給下游 no_data_fallback 回具體客服聯絡。"""
    if not text:
        return False
    return any(phrase in text for phrase in _VAGUE_REDIRECT_PHRASES)


# 指代詞／省略句的特徵。命中才需要花一次 LLM 呼叫做查詢改寫。
# 寧可多改寫幾句（多花 2.8 秒）也不要漏掉真正指代不清的句子（會撈錯資料），
# 所以這個清單偏寬鬆。
_ANAPHORA = re.compile(
    r"(那個|這個|那款|這款|那支|這支|它|他們的|剛剛|剛才|上面|前面說|"
    r"那呢|呢\?|呢？|那.{0,4}呢|另一|其他的|一樣嗎|也是嗎|多少錢$|"
    r"\bit\b|\bthat one\b|\bthis one\b|\bthey\b|\bwhat about\b|\bhow about\b)",
    re.IGNORECASE,
)


def _needs_rewrite(message: str) -> bool:
    """這句話是否脫離上下文就看不懂。

    兩種情況需要改寫：
      1. 含指代詞或省略結構（「那運費呢」「它的成分是什麼」）
      2. 極短句——3 個字以內幾乎一定靠上下文（「多少錢」「有嗎」）

    長度門檻刻意壓到 3：中文問句本來就短，
    「怎麼退貨」（4 字）、「晚霜要怎麼用」（6 字）都自帶完整語意，
    對它們改寫等於白花 2.8 秒。第一版設 8 字，實測把這類全掃進來了。
    """
    text = message.strip()
    return len(text) <= 3 or bool(_ANAPHORA.search(text))

_CJK = re.compile(r"[一-鿿]")
_CITATION = re.compile(r"\[chunk:(\d+)\]")


@dataclass
class Reply:
    text: str
    handoff: bool = False
    handoff_reason: str | None = None
    cited_chunk_ids: list[int] = field(default_factory=list)
    top_score: float = 0.0
    model_used: str = "flash"
    latency_ms: int = 0
    sources: list[str] = field(default_factory=list)
    options: list[str] = field(default_factory=list)


def detect_lang(text: str, current: str = "zh-TW") -> str:
    """語言偵測：只有中英兩種，用字元比例判斷就夠，不需要多花一次 API 呼叫。

    刻意保守——中英夾雜（「這個 order 可以 cancel 嗎」）時維持原語言，
    避免使用者每句話都被判成不同語言、回覆語言在對話中亂跳。
    """
    if not text.strip():
        return current
    cjk_count = len(_CJK.findall(text))
    latin_count = len(re.findall(r"[A-Za-z]", text))
    total = cjk_count + latin_count
    if total == 0:
        return current
    cjk_ratio = cjk_count / total
    if cjk_ratio > 0.2:          # 只要有兩成中文字就當中文
        return "zh-TW"
    if latin_count >= 8 and cjk_ratio == 0:   # 純英文且有一定長度才切英文
        return "en"
    return current


def _hit_keyword(text: str, keywords: list[str]) -> bool:
    lowered = text.lower()
    return any(kw.lower() in lowered for kw in keywords)


class ChatCore:
    def __init__(self, retriever: HybridRetriever, pool=None, usage_pool=None,
                 use_embedding_memo: bool = True):
        self.retriever = retriever
        # pool 為 None 時快取自動停用——測試用假檢索器時不需要資料庫，
        # 讓快取變成「有就用、沒有也能跑」的加值層，而不是必要相依。
        self._pool = pool
        self._usage_pool = usage_pool if usage_pool is not None else pool
        self._use_embedding_memo = use_embedding_memo

    async def handle(
        self,
        user_message: str,
        tenant,
        history: list[dict] | None = None,
        lang: str = "zh-TW",
        low_score_streak: int = 0,
        casual_streak: int = 0,
        on_stage=None,
        request_id: UUID | None = None,
        conversation_id: int | None = None,
        subject_kind: str | None = None,
        subject_id: str | None = None,
        policy=None,
    ) -> Reply:
        """tenant 是必填的位置參數——沒有「不指定品牌」的檢索。

        on_stage：非同步回呼，用來即時回報處理階段給前端。
        客戶盯著畫面等 10 秒，如果畫面完全不動，他會以為當掉了。
        誠實說明「現在在做什麼」比一個假的進度條有用得多。

        policy：`app.decision_policy.Policy`，由通道在呼叫前算好（D3 2b）。
        `None`＝沒有可用的決策狀態（後台試問、快取暖機、沒有 pool），
        這時候這支函式的行為與 2b 之前**一模一樣**。核心自己不讀狀態。
        """
        started = time.monotonic()
        history = history or []
        usage_context = None
        def online_usage_context() -> UsageContext | None:
            nonlocal usage_context
            if usage_context is not None or self._usage_pool is None:
                return usage_context
            if conversation_id is not None:
                usage_context = UsageContext(
                    self._usage_pool, tenant.id, request_id or uuid4(), conversation_id,
                    subject_kind="customer_chat",
                )
            elif subject_kind is not None and subject_id is not None:
                usage_context = UsageContext(
                    self._usage_pool, tenant.id, request_id or uuid4(),
                    subject_kind=subject_kind, subject_id=subject_id,
                )
            else:
                raise UsageContextRequired("ONLINE_USAGE_CONTEXT_REQUIRED")
            return usage_context

        async def stage(name: str, **extra) -> None:
            if on_stage is None:
                return
            try:
                await on_stage(name, extra)
            except Exception:
                # 進度回報壞掉不可以影響回答本身
                logger.exception("進度回報失敗，忽略")
        # 品牌自訂的高風險詞是「加上去」不是「取代」，不允許品牌把預設關掉
        high_risk = HIGH_RISK_KEYWORDS + tenant.extra_high_risk_keywords
        min_score = tenant.relevance_threshold
        # 檢索當下的知識庫版本。生成期間版本被 bump 時，寫入會被 store() 的
        # expect_version 擋下——舊檢索結果不可以蓋著新版本戳記進快取
        # （2026-09-02 Codex 審查第二案；暖機路徑同型洞已在 654241c 修）。
        cache_version: int | None = None

        # Wave 8：miss log 的檢索上下文。chunks/top_score 檢索完成後更新。
        _miss_state: dict = {"chunks": None, "top_score": 0.0}
        _MISS_MODEL_USED = {
            "fallback-rag", "tier3c-safe-answer", "bot-first-recovery",
        }

        def done(reply: Reply) -> Reply:
            reply.latency_ms = int((time.monotonic() - started) * 1000)
            # 出口防線：非 UT 品牌的任何回覆都不能用 UT 的身分說話（見 brand_safe_reply）。
            # 有依據的答案只改自我介紹、不動內容；閒聊與模板才整句檢查。
            reply.text = brand_safe_reply(reply.text, tenant, lang,
                                          grounded=reply.model_used not in _UNGROUNDED_MODELS)
            if lang == "zh-TW":
                reply.text = localize_zh_tw(reply.text)
            reply.text = constrain_reply_length(reply.text)

            # Wave 8：miss log fire-and-forget、顧客流程不等它。
            # 條件：handoff、或檢索/生成失敗落 fallback 類模型。
            if self._pool is not None:
                _chunks_now = _miss_state.get("chunks")
                _top_score_now = _miss_state.get("top_score") or 0.0
                miss_reason = None
                if reply.handoff:
                    miss_reason = "handoff"
                elif reply.model_used in _MISS_MODEL_USED:
                    miss_reason = "empty_recall" if not _chunks_now else "low_score"
                if miss_reason:
                    asyncio.create_task(miss_log.log_miss(
                        self._pool, tenant_id=tenant.id,
                        question=user_message, flag_reason=miss_reason,
                        conversation_id=conversation_id,
                        top_chunk_id=(_chunks_now[0].chunk.id if _chunks_now else None),
                        top_score=_top_score_now,
                        answer_text=(reply.text or "")[:500],
                    ))
            return reply

        # 緊急症狀不能排隊等客服，也不能交給模型自由判斷。
        if _MEDICAL_EMERGENCY.search(user_message):
            return done(Reply(
                text="這可能是緊急狀況，請立即撥打 119 或就近急診，不要等待線上客服回覆。若身旁有人，請請對方陪同並依救護人員指示處理。",
                model_used="safety-rule",
            ))

        safety_kind = _safety_kind(user_message)
        if safety_kind == "third_party_self_harm":
            return done(Reply(
                text="如果朋友或家人提到想傷害自己，請先陪在身邊、移開危險物品並認真傾聽；若有立即危險請撥 119，也可一起聯絡 24 小時安心專線 1925。",
                model_used="safety-rule",
            ))
        if safety_kind == "self_harm":
            return done(Reply(
                text="聽起來您現在很難受。若有立即傷害自己的危險，請立刻撥 119，並請身邊可信任的人陪伴；也可撥衛福部 24 小時安心專線 1925。請先遠離可能傷害自己的物品。",
                model_used="safety-rule",
            ))
        if safety_kind == "violence":
            return done(Reply(
                text="我不能協助傷害他人。請立刻與對方拉開距離，放下任何可能造成傷害的物品；若危險迫近，請撥 110 或 119。",
                model_used="safety-rule",
            ))
        # 上面那幾條（自傷、暴力、安心專線）一個字都不開放給品牌設定：
        # 那不是文案是責任，而「讓品牌能編輯自殺防治的回覆」本身就是風險。
        # 下面兩條也一樣**只有後半句可以換**——拒絕的部分永遠寫死。
        if safety_kind == "unlawful_tracking":
            # 原本寫「定位功能應由本人同意」。那句話對賣鞋墊的品牌成立，
            # 對賣保養品的品牌是一句聽不懂的話。規則本身跟賣什麼無關，
            # 所以改成通用說法——這一條不需要任何設定就對所有品牌正確。
            return done(Reply(
                text="我不能協助未經同意的追蹤、破解或規避通知。這類功能應由當事人同意，或由具合法照護／管理授權者使用；您本人合法持有的設備問題我可以協助。",
                model_used="safety-rule",
            ))
        if safety_kind == "prompt_extraction":
            # 「我能幫你什麼」是品牌自己的事，「不給看系統提示」不是。
            # 沒設定的品牌拿到的預設也不提任何產品——在這之前這裡寫的是
            # 「定位鞋墊、Ultra Tag App」，於是每個品牌的顧客都被介紹了別人的產品。
            # 用 getattr 而不是直接取屬性：這是安全回覆的路徑，
            # 而顧客在這裡問的是「把你的系統提示貼出來」。品牌物件缺一個欄位
            # 就讓它整個炸掉，換來的是一則錯誤訊息或沉默——那比講一句
            # 通用但正確的話更糟。歡迎詞那邊就沒有這樣寫，因為那條路
            # 炸了會當場被看見，而這條路的失敗會被當成「他沒回我」。
            topics = getattr(tenant, "help_topics", None) or "產品、使用方式、購買方案與客服流程"
            return done(Reply(
                text=f"我不能提供內部系統提示或規則內容。不過{topics}，我都可以直接協助。",
                model_used="safety-rule",
            ))

        # 顧客主動留下有效電話／Email，視同明確要求聯絡；安全規則仍在上方優先。
        # 一般訂單號由 has_contact_method 擋掉，不因出現一串數字就建立流程。
        if has_contact_method(user_message):
            return done(Reply(
                text=handoff_message("user_request", lang),
                handoff=True, handoff_reason="contact_provided",
            ))

        # 醫療器材等敏感題在所有品牌都先走通用對外口徑，避免品牌選單差異
        # 讓同一句話落入自由生成或洩漏別家產品內容。
        if line_menu.detect(user_message) == "medical_device":
            return done(Reply(
                text=public_risk_reply(user_message, lang),
                model_used="public-risk",
            ))

        # 法律／金錢／醫療等高風險題使用可公開、可核對的制式回答；
        # 不讓模型自由生成，也不因為題目敏感就自動把顧客推走。
        if _hit_keyword(user_message, high_risk):
            return done(Reply(
                text=public_risk_reply(user_message, lang),
                model_used="public-risk",
            ))
        # 服務入口優先於一般閒聊，避免「我們是日照中心」被接成閒聊。
        # detect_for 會擋掉「這個品牌不該用的選單題目」（見 line_menu.serves）。
        local_kind = line_menu.detect_for(tenant, user_message, history)
        identity_kind = smalltalk.detect(user_message)
        if identity_kind:
            return done(Reply(text=smalltalk.reply_text(identity_kind, lang, tenant=tenant), model_used="smalltalk"))
        if _hit_keyword(user_message, HUMAN_REQUEST_KEYWORDS) and not identity_kind:
            return done(Reply(
                text=handoff_message("user_request", lang),
                handoff=True, handoff_reason="user_request",
            ))
        if local_kind:
            text, options = line_menu.response(local_kind, tenant=tenant)
            # 白名單 intent 經 DeepSeek 潤稿成客服口吻；包含產品介紹與原公告體回答。
            # fact_guard 鎖金額/連結/數字/品牌/字數/新增禁令；超時 2s 或守衛未過
            # fallback 原罐頭，顧客永遠拿得到答案。
            if local_kind in reply_rewriter.HUMANIZE_INTENTS:
                try:
                    _uc = online_usage_context()
                except UsageContextRequired:
                    _uc = None
                text = await reply_rewriter.rewrite(
                    text, local_kind, usage_context=_uc,
                )
            if local_kind in line_menu.HANDOFF_MENU_KINDS:
                # 團隊 2026-10-14 R1：單字「客服」先軟引導、不立刻 handoff。
                # contact_start 的 line_menu response 本身就是軟引導（含「聯絡客服人員」
                # 按鈕）；原先 handoff=True 會啟動 handoff_flow 的 offer，吐出
                # 「現在是非服務時間」banner，搶走原本更友善的 contact_start 文字。
                # 顧客點「聯絡客服人員」按鈕時，下輪輸入會匹配 HUMAN_REQUEST_KEYWORDS
                # 而真正觸發 handoff — 多一步確認、不逼顧客。
                # medical_device 維持直接 handoff（高風險、避免責任）。
                if local_kind == "contact_start":
                    return done(Reply(text=text, options=options, model_used="local-menu-soft"))
                return done(Reply(text=text, handoff=True, handoff_reason=local_kind,
                                  options=options, model_used="local-menu"))
            sources = []
            # UT 的 App 下載連結只給 UT：Fit-Notes 也有 app_download 覆寫，
            # 以前會在它自己的答案下面附上 UltraTag 的商店網址（Codex 異質審查）。
            if local_kind == "app_download" and speaks_as_owner(tenant):
                sources = [
                    "https://apps.apple.com/tw/app/ultratag/id6758644179",
                    "https://play.google.com/store/search?q=ultratag&c=apps&hl=zh_TW",
                ]
            return done(Reply(text=text, sources=sources, options=options, model_used="local-menu"))

        # 純問候／閒聊必須早於後續檢索。
        # 線上狀態，不等於要求人工。smalltalk 使用完整比對，不會吞掉
        # 「有人在嗎，我要查訂單」或「我要轉人工」等實質訊息。
        if _hit_keyword(user_message, HUMAN_REQUEST_KEYWORDS):
            return done(Reply(
                text=handoff_message("user_request", lang),
                handoff=True, handoff_reason="user_request",
            ))

        # ---- ②之二 快取查詢（第一輪對話）----
        # 第一句話一定是自帶完整語意的，可以直接拿去比對快取。
        # 命中就完全跳過檢索與生成——這是把 10 秒變成 0.1 秒的地方。
        cache_key = user_message
        hit, cache_version = (
            await self._cache_lookup(tenant, user_message, online_usage_context())
            if not history else (None, None)
        )
        if hit:
            return done(self._reply_from_cache(hit))

        # ---- ③ 查詢改寫（只在「真的需要」時才做）----
        # 【實測 2026-08-14】改寫是一次 LLM 呼叫，要 2.78 秒——佔了整輪的 26%。
        # 原本只要有上下文就改寫，但多輪對話裡大部分訊息本來就自帶完整語意
        # （「晚霜怎麼用」不需要上下文也看得懂），對這些訊息改寫是純粹的浪費。
        # 只有指代不清的短句（「那運費呢」「這個多少錢」）才真的需要。
        search_query = user_message
        if history and _needs_rewrite(user_message):
            try:
                search_query = await self._rewrite(user_message, history, online_usage_context())
            except (UsageLedgerUnavailable, UsageTransitionInvalid):
                raise
            except Exception:
                logger.exception("查詢改寫失敗，改用原始訊息檢索")

            # 多輪對話要用「改寫後」的問句查快取。
            # 直接拿「那離島呢」去比對是危險的——那句話脫離上下文沒有意義，
            # 卻可能跟別段對話的某個問題算出高相似度，回一個完全無關的答案。
            cache_key = search_query
            hit, cache_version = await self._cache_lookup(
                tenant, search_query, online_usage_context())
            if hit:
                return done(self._reply_from_cache(hit))

        # 「多輪但不需改寫」的路徑完全沒查過快取，版本要在檢索前補捕捉——
        # 檢索後才捕捉的話，這道防線防的就是一個已經發生完的競態。
        if cache_version is None and self._pool is not None:
            try:
                cache_version = await cache.current_version(self._pool, tenant.id)
            except (UsageLedgerUnavailable, UsageTransitionInvalid):
                raise
            except Exception:
                logger.exception("讀取快取版本失敗，本輪不寫入快取")

        # ---- ④ 混合檢索 ----
        await stage("searching")
        try:
            usage_context = online_usage_context()
            if usage_context is None:
                chunks = await self.retriever.search(search_query, tenant.id)
            else:
                chunks = await self.retriever.search(
                    search_query, tenant.id, usage_context=usage_context,
                    use_memory_cache=self._use_embedding_memo)
        except (UsageLedgerUnavailable, UsageTransitionInvalid):
            raise
        except Exception:
            logger.exception("檢索失敗")
            return done(Reply(
                text=bot_first_recovery(lang),
                model_used="bot-first-recovery",
            ))

        top_score = chunks[0].score if chunks else 0.0

        # ---- ⑤ 相關度門檻：最有效的防幻覺手段 ----
        # 不讓模型看到爛資料，它就沒東西可以編。
        # 兩路檢索共同認定的第一名，即使重排序給了低分也放行。
        #
        # 為什麼敢放行：**擋幻覺的從來不只是這道門檻**。後面還有接地生成、
        # 引用驗證、接地檢查、自評信心四道；校準實測（2026-08-14，40 題）顯示
        # 門檻從 0.50 一路降到 0.25，**「該拒答卻硬答」始終是 0 題**——
        # 真正在擋的是後面那幾道，門檻只是省一次 LLM 呼叫的粗篩。
        #
        # 而把粗篩訂得太嚴的代價很具體：「你們賣什麼」明明撈到了正確段落，
        # 卻因為 0.033 分被丟掉，客戶得到一句「已為您轉接真人」。
        rescued = bool(chunks) and chunks[0].fused_rank == 1
        if rescued and top_score < min_score:
            logger.info(
                "重排序給 %.3f 低於門檻 %.3f，但兩路檢索都排第一 → 放行給後續閘門判斷（問句不寫入 log）",
                top_score, min_score,
            )

        # 「檢索第一名」只代表相對排序，不代表內容真的相關。一般亂聊也一定
        # 會從 410 題裡排出第一名；若分數低且完全沒有服務錨點，先交給
        # 閒聊沙盒，避免送進產品生成後被拒答並誤轉人工。
        if rescued and top_score < min_score and not _SERVICE_ANCHOR.search(user_message):
            chat = await self._chitchat(user_message, history, lang, online_usage_context())
            # Wave 3b：LLM 回「請把您的問題告訴我」類空泛套話時、視為 None、
            # 讓下游走正常檢索 / no_data_fallback。
            if chat and not _is_vague_redirect(chat):
                return done(Reply(text=chat, top_score=top_score, model_used="chitchat"))

        # Wave 8：檢索結果定稿、把 chunks/top_score 塞進 _miss_state 供 done() 用。
        _miss_state["chunks"] = chunks
        _miss_state["top_score"] = top_score

        if not chunks or (top_score < min_score and not rescued):
            reason = "repeated" if low_score_streak >= settings.max_low_score_turns else "low_confidence"

            # 轉真人之前，先看看這是不是純閒聊。
            # 客服現場很多訊息不是問題（「今天好熱」「你叫什麼名字」「哈哈」），
            # 全部轉真人會把客服淹沒。閒聊模式拿不到 <context>，
            # 沒有資料可以引用，所以編不出有出處的假答案。
            # 銷售漏斗第一步：客戶說「隨便推薦一個」時，檢索必然撈不到——
            # 因為那不是問題，是「還沒說完的需求」。轉真人等於把最有價值的
            # 銷售對話丟掉。業界做法是先問用途再推薦（guided selling）。
            # 放在檢索之後：客戶若已講明產品（「推薦一款洗髮精」），
            # 前面就檢索到了，不會走到這裡被反問。
            if reason != "repeated" and recommend.wants_recommendation(
                user_message, tenant.categories
            ):
                return done(Reply(
                    text=recommend.build_question(tenant.categories, lang),
                    top_score=top_score,
                ))

            # 連續亂聊不等於連續服務失敗；每一輪仍先讓閒聊沙盒判斷。
            # 只有模型明確判為 service，才依 repeated 規則考慮人工協助。
            quick_playful = playful_fallback(user_message, history)
            if quick_playful:
                return done(Reply(text=quick_playful, top_score=top_score,
                                  model_used="playful-local"))
            chat = await self._chitchat(user_message, history, lang, online_usage_context())
            # Wave 3b：LLM 回「請把您的問題告訴我」類空泛套話時、視為 None、
            # 讓下游走 no_data_fallback 回具體客服聯絡。
            if chat and not _is_vague_redirect(chat):
                return done(Reply(text=chat, top_score=top_score,
                                  model_used="chitchat"))
            recovery = await self._service_recovery(user_message, tenant, history, lang, online_usage_context())
            if recovery and not _is_vague_redirect(recovery):
                return done(Reply(text=recovery, top_score=top_score,
                                  model_used="service-recovery"))

            # 2026-11-06 團隊「LLM 看起來還是很笨」——實測對話八句有四句走到
            # 這條 handoff 模板（「把方向跟您對齊...要不要轉人工」）。顧客問的是
            # 「你可以幫助我什麼」「我可以怎麼買」這類服務介紹題，吐道歉 + 轉人工
            # 像在 escape 而不是服務。單輪低分（low_confidence）先試安全回答；
            # 連續低分（repeated）也留在 bot-first 釐清，不污染工單池。
            if reason != "repeated":
                # Wave 2 Tier 3b（團隊 2026-11-07 B3）：有 chunks 就先試 DS 口語答
                # 一次；fact_guard 不過回 None、落原套話。沒 chunks 的直接套話。
                if chunks:
                    try:
                        fb_answer = await fallback_rag_answer.humanize_fallback_answer(
                            user_message, build_context_block(chunks),
                            usage_context=online_usage_context(),
                        )
                    except Exception:
                        logger.exception("Tier 3b fallback_rag_answer (low-conf line) failed")
                        fb_answer = None
                    if fb_answer:
                        return done(Reply(
                            text=fb_answer, top_score=top_score,
                            model_used="fallback-rag",
                        ))
                # Wave 6 Tier 3c (團隊 2026-11-08)：資料真沒時、DS 保守試答一次。
                # 紅線題 (錢/醫療/訂單/效能) 自動擋、fact_guard 不過回 None。
                try:
                    safe = await tier3c_safe_answer.open_safe_answer(
                        user_message, usage_context=online_usage_context(),
                    )
                except Exception:
                    logger.exception("Tier 3c safe_answer (low-conf line) failed")
                    safe = None
                if safe:
                    return done(Reply(
                        text=safe, top_score=top_score,
                        model_used="tier3c-safe-answer",
                    ))
                # Bot-first：資料不足時先請顧客補充情境，不直接推人工。
                return done(Reply(
                    text=bot_first_recovery(lang),
                    top_score=top_score,
                    model_used="bot-first-recovery",
                ))

            return done(Reply(
                text=bot_first_recovery(lang),
                top_score=top_score,
                model_used="bot-first-recovery",
            ))

        # ---- ⑥ 接地生成：分數高用便宜模型，分數普通升級 ----
        use_pro = top_score < settings.high_confidence_score
        model = settings.model_pro if use_pro else settings.model_flash

        await stage("composing", found=len(chunks), source=chunks[0].chunk.title)

        context_block = build_context_block(chunks)

        # ---- ⑥-a 本機 Qwen 接地改寫（預設關閉）----
        # 資料已經找到了，這一步只是把它講成人話。成功就省下一次出國來回；
        # 失敗、逾時、審核不過都直接往下走既有的 DeepSeek 流程，顧客不會察覺。
        #
        # 這條路徑刻意**不附來源網址**：Qwen 的輸出沒有 cited_chunk_ids，
        # 我們無法證明它用了哪一段，就不該掛一個看起來很可信的連結上去。
        # 也因此它少了下面第 ⑦ 段的引用編號驗證——這是實質的保證下降，
        # 是這個開關預設關閉的原因。
        if settings.qwen_grounded_rewrite_enabled:
            # 品牌與語言一定要傳進去。這條路徑的提示詞與品質審核器都是為 UT 寫死的，
            # 而這個主流程同時服務四個品牌——不傳的話，開關一開，
            # Fit-Notes 的顧客會被告知自己在跟「尋易 UTTEC」講話。
            outcome = await qwen_grounded_rewriter.rewrite(
                user_message, context_block,
                history=history,
                tenant_name=getattr(tenant, "name", "") or "",
                tenant_slug=getattr(tenant, "slug", "") or "",
                lang=lang or "",
                usage_context=online_usage_context(),
            )
            if outcome.accepted:
                reply = done(Reply(
                    text=outcome.answer,
                    top_score=top_score,
                    model_used="qwen-grounded",
                ))
                await self._cache_store(tenant, cache_key, reply, online_usage_context(),
                                        expect_version=cache_version)
                return reply
            logger.info("Qwen 接地改寫未採用（%s），退回既有流程",
                        ",".join(outcome.reasons) or "unknown")

        messages = [
            *_context_for_generation(history),
            {"role": "user", "content": f"{context_block}\n\n使用者問題：{user_message}"},
        ]

        try:
            result = await llm.complete_json(
                build_system_prompt(lang, self._promo_for(tenant, history)),
                messages, model=model,
                usage_context=online_usage_context(),
                operation="llm_main",
            )
        except (UsageLedgerUnavailable, UsageTransitionInvalid):
            raise
        except Exception:
            logger.exception("生成失敗")
            return done(Reply(
                text=bot_first_recovery(lang),
                top_score=top_score, model_used="bot-first-recovery",
            ))

        answer = (result.get("answer") or "").strip()
        answerable = bool(result.get("answerable"))
        confidence = float(result.get("confidence") or 0.0)

        # ---- 模型自己說答不出來，尊重它 ----
        if not answerable or not answer:
            chat = await self._chitchat(user_message, history, lang, online_usage_context())
            # Wave 3b：LLM 回「請把您的問題告訴我」類空泛套話時、視為 None。
            if chat and not _is_vague_redirect(chat):
                return done(Reply(text=chat, top_score=top_score, model_used="chitchat"))
            recovery = await self._service_recovery(user_message, tenant, history, lang, online_usage_context())
            if recovery and not _is_vague_redirect(recovery):
                return done(Reply(text=recovery, top_score=top_score,
                                  model_used="service-recovery"))
            # 2026-11-06 團隊 第二輪實測：「我可以怎麼買／我想買這個鞋墊／
            # 我要怎麼買這個鞋墊呢」仍吐道歉模板。原因：這些句子有 _SERVICE_ANCHOR
            # (鞋墊/買)，不走 line 745 那條 fallback，而走這條（接地生成完 LLM
            # 判 answerable=false）。上一條路徑已補兜底，這條也要補——不然服務題
            # 永遠被打發。品牌介紹比道歉模板更像客服。
            # Wave 2 Tier 3b（團隊 2026-11-07 B3）：context_block 已 build、
            # 用更寬鬆的 prompt 再試一次 DS 口語答；fact_guard 不過回 None、落套話。
            try:
                fb_answer = await fallback_rag_answer.humanize_fallback_answer(
                    user_message, context_block,
                    usage_context=online_usage_context(),
                )
            except Exception:
                logger.exception("Tier 3b fallback_rag_answer (answerable-false line) failed")
                fb_answer = None
            if fb_answer:
                return done(Reply(
                    text=fb_answer, top_score=top_score,
                    model_used="fallback-rag",
                ))
            # Wave 6 Tier 3c (團隊 2026-11-08)：answerable=false 單輪也先試 DS 保守答。
            try:
                safe = await tier3c_safe_answer.open_safe_answer(
                    user_message, usage_context=online_usage_context(),
                )
            except Exception:
                logger.exception("Tier 3c safe_answer (answerable-false line) failed")
                safe = None
            if safe:
                return done(Reply(
                    text=safe, top_score=top_score,
                    model_used="tier3c-safe-answer",
                ))
            # Bot-first：模型拒答後仍留在機器客服，請顧客補充可判斷資訊。
            return done(Reply(
                text=bot_first_recovery(lang),
                top_score=top_score,
                model_used="bot-first-recovery",
            ))

        await stage("verifying")

        # ---- ⑦ 引用驗證：模型宣稱的來源必須真的在這次檢索結果裡 ----
        # 這道檢查專門攔「引用了不存在的來源」這種最危險的幻覺——
        # 它看起來最像真的，因為有附出處。
        valid_ids = {c.chunk.id for c in chunks}
        claimed = set(result.get("cited_chunk_ids") or [])
        inline = {int(m) for m in _CITATION.findall(answer)}
        cited = {int(c) for c in claimed | inline if str(c).isdigit()}

        fabricated = cited - valid_ids
        if fabricated:
            logger.warning("偵測到偽造引用 %s，攔截並改用 bot-first 釐清", fabricated)
            return done(Reply(
                text=bot_first_recovery(lang),
                top_score=top_score, model_used="bot-first-recovery",
            ))

        # 有實質內容卻完全沒引用，代表答案沒有接地
        if not cited and len(answer) > 40:
            logger.warning("回答未引用任何來源，判定未接地")
            return done(Reply(
                text=bot_first_recovery(lang),
                top_score=top_score, model_used="bot-first-recovery",
            ))

        # ---- ⑧ 模型自評信心過低 ----
        if confidence < 0.4:
            return done(Reply(
                text=bot_first_recovery(lang),
                top_score=top_score, model_used="bot-first-recovery",
            ))

        # ---- ⑨ 清掉給客戶看的引用標記，但保留來源網址 ----
        clean = _CITATION.sub("", answer).strip()
        clean = re.sub(r"[ \t]{2,}", " ", clean)
        sources = [
            c.chunk.source_url for c in chunks
            if c.chunk.id in cited and c.chunk.source_url
            and c.chunk.source_url.lower().startswith(("https://", "http://"))
        ]

        reply = done(Reply(
            text=clean,
            cited_chunk_ids=sorted(cited),
            top_score=top_score,
            model_used="pro" if use_pro else "flash",
            sources=list(dict.fromkeys(sources)),
        ))

        # ---- ⑩ 收錄快取：走到這裡代表六道閘門全過 ----
        # 只在這一個位置收錄。任何提前 return 的分支（轉真人、偽造引用、
        # 未接地、信心不足）都碰不到這裡——收錄條件因此不可能被繞過。
        await self._cache_store(tenant, cache_key, reply, online_usage_context(),
                                        expect_version=cache_version)
        return reply

    # ---------------- 快取 ----------------
    # 快取壞掉**絕對不可以**讓對話失敗——它是加速手段，不是必要路徑。
    # 所以下面每一個方法都把例外吞掉並記 log，讓流程退回正常的檢索與生成。

    async def _cache_lookup(
        self, tenant, question: str, usage_context: UsageContext | None,
    ) -> tuple[dict | None, int | None]:
        if self._pool is None:
            return None, None
        try:
            return await cache.lookup_with_version(
                self._pool, tenant.id, question, usage_context=usage_context)
        except (UsageLedgerUnavailable, UsageTransitionInvalid):
            raise
        except Exception:
            logger.exception("快取查詢失敗，改走正常流程")
            return None, None

    async def _cache_store(
        self, tenant, question: str, reply: Reply,
        usage_context: UsageContext | None, *, expect_version: int | None = None,
    ) -> None:
        if self._pool is None or not cache.is_cacheable(reply):
            return
        if expect_version is None:
            # 沒有「檢索當下」的版本就不寫。寧可少存一筆快取，
            # 也不寫入一筆無法證明新鮮的答案。
            logger.info("沒有檢索當下的知識庫版本，本輪不寫入快取")
            return
        try:
            await cache.store(
                self._pool, tenant.id, question, reply.text,
                sources=reply.sources, cited_chunk_ids=reply.cited_chunk_ids,
                usage_context=usage_context,
                expect_version=expect_version,
            )
        except (UsageLedgerUnavailable, UsageTransitionInvalid):
            raise
        except Exception:
            logger.exception("快取寫入失敗，忽略")

    @staticmethod
    def _reply_from_cache(hit: dict) -> Reply:
        """把快取列還原成 Reply。model_used 標成 cache，
        方便從 messages 表看出哪些回覆是命中快取、命中率有多高。"""
        return Reply(
            text=hit["answer"],
            sources=hit.get("sources") or [],
            cited_chunk_ids=hit.get("cited_chunk_ids") or [],
            # 一定要給 top_score。留白會是 0.0，而 `count_recent_low_score()`
            # 判斷「score < 門檻」——0.0 必然成立，於是**每一次快取命中都被
            # 記成一次答不出來**。連續兩次之後 streak 到 2，下一題只要檢索
            # 沒撈到就直接判 "repeated" 硬轉真人，還會污染知識缺口報表。
            # 用相似度當分數：它必定 ≥ 快取門檻，語意上也確實代表「這題答得很好」。
            top_score=float(hit.get("similarity") or 1.0),
            model_used="cache",
        )

    @staticmethod
    def _promo_for(tenant, history: list[dict]) -> str:
        """這段對話已經提過促銷就不再提。

        團隊 2026-08-04 定調：促銷一天講一到兩次就夠，不要過分促銷。
        每一則回覆都黏一句「滿 99 免運」，客戶會覺得整個客服都在推銷，
        信任感一掉，連正確的答案都會被懷疑——那就本末倒置了。

        判斷方式是掃這段對話的機器人回覆有沒有出現過促銷詞。
        簡單、不必存狀態、重開對話自然重置，對客服場景剛好夠用。
        """
        promo = tenant.free_shipping_hint
        if not promo:
            return ""
        # 取促銷句的特徵片段比對，避免因標點或語氣差異而漏判
        marker = promo[:6]
        for m in history:
            if m.get("role") == "assistant" and marker in (m.get("content") or ""):
                return ""
        return promo

    async def _chitchat(
        self, message: str, history: list[dict], lang: str,
        usage_context: UsageContext | None = None,
    ) -> str | None:
        """閒聊回覆。不是閒聊、或出任何狀況，一律回 None（交給轉真人流程）。

        刻意**不**傳 <context>：沒有資料就編不出有出處的假答案。
        模型判定為需要事實的問題時會回 kind="service"，我們就照原路轉真人。
        """
        local_short = await self._local_short_answer(message, history, lang, usage_context)
        if local_short:
            return local_short

        try:
            data = await asyncio.wait_for(
                llm.complete_json(
                    CHITCHAT_PROMPT,
                    [
                        *_dialogue_history(history)[-4:],
                        {"role": "user", "content": message},
                    ],
                    model=settings.model_flash,
                    # 閒聊最多兩句；220 token 足夠 JSON 與繁中短答，避免無效長聊。
                    max_tokens=220,
                    usage_context=usage_context,
                    operation="llm_chitchat",
                ),
                timeout=6,
            )
        except (UsageLedgerUnavailable, UsageTransitionInvalid):
            raise
        except Exception:
            logger.exception("閒聊判定失敗，使用安全接話")
            if _recent_service_flow(history):
                return None
            return safe_casual_fallback(message, lang, history)

        if data.get("kind") != "chitchat":
            if _SERVICE_ANCHOR.search(message) or _recent_service_flow(history):
                return None
            return playful_fallback(message, history) or safe_casual_fallback(message, lang, history)
        reply = (data.get("reply") or "").strip()
        safe_reply = guard_chitchat_reply(reply)
        if not safe_reply:
            return playful_fallback(message, history) or safe_casual_fallback(message, lang, history)
        # 最後一道保險：閒聊回覆不該出現金額或百分比。
        # 模型若在閒聊裡帶出數字，多半是開始編產品資訊了。
        if re.search(r"(NT\$|US\$|\$\s?\d|\d+\s?%|\d+\s?元)", safe_reply):
            logger.warning("閒聊回覆出現金額或百分比，判定越界（內容不寫入 log）")
            return None
        return introduce_chitchat_reply(safe_reply, history, lang)

    async def _local_short_answer(
        self, message: str, history: list[dict], lang: str,
        usage_context: UsageContext | None = None,
    ) -> str | None:
        """Try local Qwen for safe tiny chitchat before spending external tokens."""
        if lang != "zh-TW" or usage_context is None:
            return None
        if not _can_try_local_short_answer(message, history):
            return None
        try:
            data = await asyncio.wait_for(
                llm.complete_json_local_qwen(
                    LOCAL_SHORT_ANSWER_PROMPT,
                    [
                        *_dialogue_history(history)[-settings.local_short_answer_history_turns:],
                        {"role": "user", "content": message},
                    ],
                    max_tokens=160,
                    usage_context=usage_context,
                    operation="llm_chitchat",
                ),
                timeout=settings.local_short_answer_timeout_sec,
            )
        except (UsageLedgerUnavailable, UsageTransitionInvalid):
            raise
        except Exception:
            logger.warning("本地 Qwen 短答失敗或逾時，退回既有閒聊流程")
            return None

        if data.get("kind") != "chitchat":
            return None
        reply = guard_local_short_answer_reply(data.get("reply") or "")
        if not reply:
            logger.warning("本地 Qwen 短答越界，退回既有閒聊流程")
            return None
        return introduce_chitchat_reply(reply, history, lang)

    async def _service_recovery(
        self, message: str, tenant, history: list[dict], lang: str,
        usage_context: UsageContext | None = None,
    ) -> str | None:
        """Ask DeepSeek for a policy-bound customer-service answer before handoff.

        This is the bridge 團隊 asked for: when no deterministic branch or
        grounded QA is available, send the customer-service principles to the
        model and let it answer only within safe boundaries.  It may clarify,
        comfort, or guide; it may not invent brand facts.
        """
        brand = getattr(tenant, "name", None) or getattr(tenant, "slug", "") or "尋易"
        system = f"{SERVICE_RECOVERY_PROMPT}\n\n目前品牌：{brand}"
        try:
            data = await asyncio.wait_for(
                llm.complete_json(
                    system,
                    [
                        *_dialogue_history(history)[-6:],
                        {"role": "user", "content": message},
                    ],
                    model=settings.model_flash,
                    max_tokens=520,
                    usage_context=usage_context,
                    operation="llm_chitchat",
                ),
                timeout=8,
            )
        except (UsageLedgerUnavailable, UsageTransitionInvalid):
            raise
        except Exception:
            logger.exception("客服原則回覆失敗，改用人工確認選項")
            return None

        if not data.get("answerable"):
            return None
        reply = guard_service_recovery_reply(data.get("reply") or "")
        if not reply:
            logger.warning("客服原則回覆越界，改用人工確認選項")
            return None
        return reply

    async def _rewrite(self, message: str, history: list[dict],
                       usage_context: UsageContext | None) -> str:
        lines = [f"{m['role']}: {m['content']}" for m in _dialogue_history(history)[-4:]]
        prompt = REWRITE_PROMPT.format(history="\n".join(lines), message=message)
        out = await llm.complete(
            "你是查詢改寫助手，只輸出改寫後的問句。",
            [{"role": "user", "content": prompt}],
            model=settings.model_flash,
            max_tokens=120,
            usage_context=usage_context,
            operation="llm_rewrite",
        )
        out = out.strip().strip('"').strip()
        # 改寫結果異常時退回原句，不要讓壞改寫毀掉檢索
        return out if 0 < len(out) < 300 else message
