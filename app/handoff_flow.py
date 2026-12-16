"""LINE 原生人工客服確認與分步留言流程。"""
from __future__ import annotations

from dataclasses import dataclass, field
import datetime as _dt
import itertools
import re

from .service_hours import TAIPEI


EMAIL_RE = re.compile(r"(?<![\w.+-])([\w.+-]+@[\w.-]+\.[A-Za-z]{2,})(?![\w.-])")
PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?886[\s-]?)?0?9\d(?:[\s-]?\d){7,10}(?!\d)|"
    r"(?<!\d)0\d{1,2}(?:[\s-]?\d){7,10}(?!\d)|"
    r"(?<!\d)\+?\d(?:[\s-]?\d){7,14}(?!\d)"
)
SENSITIVE_VALUE_RE = re.compile(
    r"密碼\s*(?:是|為|[：:=])?\s*[A-Za-z0-9!@#$%^&*_-]{4,}|"
    r"password\s*(?:(?:is\s*|[：:=]\s*)[A-Za-z0-9!@#$%^&*_-]{4,}|"
    r"(?!reset\b|incorrect\b|wrong\b|forgot\b|forgotten\b|login\b|please\b)[A-Za-z0-9!@#$%^&*_-]{4,})|"
    r"cvv\s*(?:is\s*|[：:=]\s*)\d{3,4}|"
    r"(?:驗證碼|otp)\s*(?:是|為|[：:=])?\s*\d{4,8}|"
    r"(?:信用卡|卡號)\s*(?:字號)?\s*(?:是|為|[：:=])?\s*(?:\d[ -]?){13,19}|"
    r"(?:身分證)(?:字號)?\s*(?:是|為|[：:=])?\s*[A-Z][12]\d{8}", re.I,
)
CONSENT_SEND_TEXTS = {
    "同意並送出", "確認送出", "送出", "確認", "同意", "可以", "好", "好的",
    "沒問題", "資料正確", "正確", "送吧", "送出資料", "送出留言",
}
# consent 階段把「略過選填」改寫成送出。不可把「不用／沒有」放進來——
# 中文裡那兩個最常是拒絕整件事，會變成「想退出卻真的開工單寄信」。
OPTIONAL_SKIP_TEXTS = {"略過", "先略過", "不用補", "不補", "先送出", "直接送出"}

# 明確退出留言流程。通道層與 advance() 共用同一份，避免一邊認得、一邊吃掉。
HANDOFF_EXIT_TEXTS = frozenset({
    "取消留言", "先不用", "繼續問智能客服",
    "不用了我先不留資料", "不用了，我先不留資料",
    "先不要留", "先不要留資料", "我不想留資料", "先不留資料", "不用留資料",
})
# 插問暫停時貼在答案後面；流程狀態原封不動。
FLOW_PAUSE_REMINDER = "剛才那格還在等您"
# 插問不該再把人導去開新工單／回主選單。
_INTERRUPT_EXCLUDE_KINDS = frozenset({
    "contact_start", "medical_device", "bot_continue", "main_menu",
})

USER_REQUEST_OFFER_VARIANTS = (
    "可以，我陪您把重點留成一張客服小紙條。\n"
    "必要只要兩格：電話或 Email、想被協助的事；稱呼與使用場景可補可略過。送出前我會整理給您看一次，要開始嗎？",
    "好，我陪您把需求接到客服小紙條。先不用填一長串，兩格就好：電話或 Email、想被協助的事；送出前我會再讓您確認。",
    "沒問題，我陪您留一張客服小紙條。先填兩個小格子：電話或 Email（擇一）和想被協助的事；如果願意補稱呼、用在哪裡，客服接手會更快。",
)
_USER_REQUEST_OFFER_CYCLE = itertools.cycle(USER_REQUEST_OFFER_VARIANTS)

# 沒答完視為放棄的時限。選 24 小時（與 form_flow.FLOW_TTL_SECONDS 相同）：
# 留言跟填問卷不同，顧客可能下班後才回來補電話，同一個晚上被打斷再續是常有的；
# 但兩週後還卡在「請問您的電話是？」是病，不是貼心。跟表單用同一個數字，
# 通道層與運維只需記一套「隔夜未完成＝放棄」，一致本身就是價值。
FLOW_TTL_SECONDS = 24 * 3600

# 這些步驟不算「進行中的留言」——過期判斷直接略過。
_TERMINAL_STEPS = frozenset({None, "idle", "complete"})


@dataclass
class FlowResult:
    state: dict
    text: str
    options: list[str] = field(default_factory=list)
    complete: bool = False
    cancelled: bool = False
    store_user_text: bool = True


@dataclass(frozen=True)
class ActiveFlowDecision:
    """進行中留言流程對一則輸入的三種處置（插問／退出／填答）。"""
    action: str  # "interrupt" | "cancel" | "fill"
    menu_kind: str | None = None


def _now_iso(now: _dt.datetime | None) -> str:
    return (now or _dt.datetime.now(TAIPEI)).isoformat()


def is_handoff_exit_text(text: str) -> bool:
    """顧客是否明確要退出留言（不是略過選填、也不是單純「不用」）。"""
    stripped = (text or "").strip()
    if not stripped:
        return False
    if stripped in HANDOFF_EXIT_TEXTS:
        return True
    compact = re.sub(r"[\s,，。.!！?？、]+", "", stripped)
    if compact in HANDOFF_EXIT_TEXTS or compact in {
        "不用了我先不留資料", "先不要留", "我不想留資料",
        "先不留資料", "不用留資料", "先不要留資料", "我不留資料",
    }:
        return True
    # 「不用補」等略過選填不可當成退出；只認「不留資料／留言」這類明確退出。
    if re.search(r"(?:不用了|先不要|不想要?|不要).*(?:留(?:下)?(?:資料|言))", compact):
        return True
    return False


def is_waiting_for_contact(state: dict | None) -> bool:
    """目前是不是在收電話／Email（不是收自由文字需求）。"""
    if not state:
        return False
    step = state.get("step")
    if step == "contact":
        return True
    if step == "contact_bundle":
        return not (state.get("email") or state.get("phone") or state.get("contact"))
    return False


def classify_active_flow_input(
    state: dict,
    text: str,
    *,
    detect_menu_fn,
) -> ActiveFlowDecision:
    """進行中流程的輸入分流：插問／退出／填答。

    設計凍結點（異質審查）：
    - 收電話／Email 時，輸入既不像聯絡方式又命中明確選單意圖 → 插問（狀態保留）
    - 明確退出 → cancel
    - 收自由文字需求那關，同一句不可當退出或插問證據 → 一律 fill
    """
    raw = (text or "").strip()
    if is_handoff_exit_text(raw):
        return ActiveFlowDecision("cancel")
    if is_waiting_for_contact(state):
        if not (EMAIL_RE.search(raw) or PHONE_RE.search(raw)):
            kind = detect_menu_fn(raw) if detect_menu_fn else None
            if kind and kind not in _INTERRUPT_EXCLUDE_KINDS:
                return ActiveFlowDecision("interrupt", menu_kind=kind)
    return ActiveFlowDecision("fill")


def paused_flow_answer(menu_text: str) -> str:
    """插問答案＋提醒；呼叫端負責維持原 flow 狀態。"""
    body = (menu_text or "").rstrip()
    return f"{body}\n\n{FLOW_PAUSE_REMINDER}"


def with_started_at(state: dict, now: _dt.datetime | None = None) -> dict:
    """寫入進行中狀態時確保有 started_at；已有則不動（TTL 從開始算，不從每一步重算）。"""
    if state.get("step") in _TERMINAL_STEPS:
        return state
    if state.get("started_at"):
        return state
    return {**state, "started_at": _now_iso(now)}


def is_expired(state: dict | None, now: _dt.datetime | None = None) -> bool:
    """沒答完超過時限＝放棄。由通道層靜默清掉，不對顧客解釋。

    舊狀態沒有 `started_at`（或讀不出來）也算過期：上線前寫進 messages 的
    handoff_flow 列最舊可能是好幾週前的，若當成「還沒過期」會繼續卡下一題；
    若當成「剛開始」會讓老狀態再活 24 小時。兩者都不如直接放棄乾淨。
    千萬不要讓缺欄位炸 KeyError——那會讓所有老顧客的下一則訊息失敗。
    """
    if not state or state.get("step") in _TERMINAL_STEPS:
        return False
    raw = state.get("started_at")
    if raw is None:
        return True
    try:
        started = _dt.datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return True
    current = now or _dt.datetime.now(TAIPEI)
    if started.tzinfo is None:
        started = started.replace(tzinfo=TAIPEI)
    if current.tzinfo is None:
        current = current.replace(tzinfo=TAIPEI)
    return (current - started).total_seconds() > FLOW_TTL_SECONDS


def offer(reason: str = "low_confidence", service_notice: str = "",
          now: _dt.datetime | None = None, tenant=None) -> FlowResult:
    """`service_notice` 由通道層帶入（見 service_hours.offline_notice）。

    `tenant`：不是 UT 的品牌，整段留言流程改用不提任何品牌的文字（2026-09-11，
    Codex 異質審查：轉真人的說明寫著「尋易是定位與照護輔助工具」、補填範例寫
    「想了解定位鞋墊的家庭照護方案」）。這個選擇記在流程狀態的 `neutral` 裡，
    之後每一步 `advance()` 讀狀態就知道，不必把品牌傳進每一個呼叫點。

    非服務時間就把實話放在最前面：與其讓顧客以為馬上有人接手、然後空等一夜，
    不如先講清楚客服幾點上班，再請他留言。
    """
    if reason in {"user_request", "contact_start"}:
        # 2026-09-09：明確要求真人的人，不再問第二次「要開始嗎？」。
        #
        # 正式庫實測（近 14 天 135 通進入流程）：**183 人停在 confirm，而 100% 在那之後
        # 再也沒說過話**。這兩個 reason 的定義就是「顧客自己說要真人」
        # （user_request ← 明確關鍵字；contact_start ← 點了選單），
        # 他已經表達過一次意願，再問一次等於要他表達第二次。
        #
        # 合規上站得住，前提已複驗：建單與寄信在 `next_step.complete` 之後才發生
        # （web_channel.py:610），而 complete 只有走完 consent「同意並送出」才為 True。
        # 也就是說跳過的是「要不要開始」，**不是**「同意送出」那一關。
        #
        # 文案刻意短。Codex 審查指出原本那段同時講了兩格、兩個可略欄位、送出前預覽
        # 與「客服小紙條」，資訊負荷偏高——把同一段文字提早給顧客看只會更早勸退。
        # 缺什麼由 `_contact_prompt(missing)` 在下一輪問，第一屏只講必要的兩件事。
        # `USER_REQUEST_OFFER_VARIANTS` 保留：其餘 reason 沒有用它，但兩個既有測試
        # 用它掃「不可冷冰冰」的用語，而那份掃描本身仍然有價值。
        text = ("好，我幫您轉給客服人員。\n"
                "請留電話或 Email，再簡單說一下想被協助的事，我就把重點交給他們。")
        if service_notice:
            text = f"{service_notice}\n\n{text}"
        return FlowResult(
            _with_neutral({"step": "contact_bundle", "reason": reason, "started_at": _now_iso(now)}, tenant),
            text,
            ["取消留言"],
        )
    if reason == "medical_device" and _is_neutral(tenant):
        text = ("這題牽涉醫療器材、醫療判斷或特殊設備搭配，我建議交給客服人員確認會比較安心。\n"
                "我們的說明不替代醫師、院所或原廠建議。若要請人員協助，留下電話或 Email 與想確認的事就可以。")
    elif reason == "medical_device":
        text = ("這題牽涉醫療器材、醫療判斷或特殊設備搭配，我建議交給客服人員確認會比較安心。\n"
                "先說明：尋易是定位與照護輔助工具，不替代醫師、院所或原廠建議。若要請人員協助，留下電話或 Email 與想確認的事就可以。")
    else:
        text = ("我先把方向跟您對齊一下，避免讓您多跑一段。\n"
                "您可以繼續讓智能客服陪您釐清，也可以改由客服人員接手；若要接手，我會先幫您整理重點。")
    if service_notice:
        text = f"{service_notice}\n\n{text}"
    return FlowResult(
        _with_neutral({"step": "confirm", "reason": reason, "started_at": _now_iso(now)}, tenant),
        text,
        ["繼續問智能客服", "確認聯絡客服"],
    )


def _is_neutral(tenant) -> bool:
    # 延後 import：handoff_flow 刻意不在模組層相依品牌／選單堆疊（見 _consume_contact_bundle）。
    from .brand_profiles import speaks_as_owner
    return not speaks_as_owner(tenant)


def _with_neutral(state: dict, tenant) -> dict:
    return {**state, "neutral": True} if _is_neutral(tenant) else state


def _parse_contact_request(text: str) -> tuple[str, str, str]:
    """擷取 Email、電話與需求；不保存原始未整理字串。"""
    email_match = EMAIL_RE.search(text)
    phone_match = PHONE_RE.search(text)
    email = email_match.group(1)[:120] if email_match else ""
    phone = phone_match.group(0).strip()[:40] if phone_match else ""
    issue = text
    for match in (email_match, phone_match):
        if match:
            issue = issue.replace(match.group(0), " ")
    issue = re.sub(r"(?:電話|手機|email|e-mail|信箱|需求|問題)\s*[：:=]\s*", " ", issue, flags=re.I)
    issue = re.sub(r"^(?:需求|問題)\s+", " ", issue, flags=re.I)
    issue = re.sub(r"[\s,，;；/｜|]+", " ", issue).strip(" 。.!！?？-")
    return email, phone, issue[:1000]


def _parse_optional_profile(text: str) -> tuple[str, str]:
    """擷取稱呼與使用場景；取不到就留空，不阻擋送出。"""
    clean = re.sub(r"[\s,，;；/｜|]+", " ", text).strip(" 。.!！?？-")
    name = ""
    scenario = ""
    name_match = re.search(r"(?:我叫|我是|姓名|稱呼|名字)\s*[：:=]?\s*([\w\u4e00-\u9fff]{1,20})", clean)
    if name_match:
        name = name_match.group(1).strip()
    scenario_match = re.search(
        r"(?:用在|使用在|場景|用途|地方|單位|機構)\s*[：:=]?\s*([\w\u4e00-\u9fff／/、 -]{2,60})",
        clean,
    )
    if scenario_match:
        scenario = scenario_match.group(1).strip()
    if not scenario:
        inferred = _infer_use_scene(clean)
        if inferred != "未提供":
            scenario = inferred
    return name[:60], scenario[:80]


def _infer_use_scene(issue: str) -> str:
    if re.search(r"日照|長照|照護機構|機構|住民|院所|醫療", issue):
        return "日照／長照或醫療機構"
    if re.search(r"家人|家屬|長輩|阿公|阿嬤|失智|走失|家庭", issue):
        return "家庭照護"
    if re.search(r"物流|倉儲|車輛|貨物|籠車|棧板|企業|公司", issue):
        return "企業／物流或倉儲"
    if re.search(r"代理|經銷|代售|藥局|輔具", issue):
        return "通路／代理合作"
    if re.search(r"app|下載|登入|綁定|安裝|定位器|鞋墊", issue, re.I):
        return "產品／App 使用協助"
    return "未提供"


def _contact_prompt(missing: str = "", neutral: bool = False) -> str:
    lead = f"還差「{missing}」，我就能把留言收完整。\n" if missing else "好，我陪您留一張客服小紙條，不用像填表單那麼硬。\n"
    if neutral:
        # 非 UT 品牌：例句不提任何特定產品（見 offer 的說明）。
        return (lead + "先給我兩個小格子就能送，後兩項有空再補也可以：\n"
                "① 聯絡方式：電話或 Email，擇一即可\n"
                "② 想被協助的事：例如產品使用、訂單、帳號或方案\n"
                "③ 稱呼：例如林小姐、王先生（選填）\n"
                "④ 使用場景：例如個人使用、公司採購（選填）\n"
                "範例：0912-345-678，想詢問產品的使用方式。\n"
                "送出前我會先幫您整理，確認後才交給客服。")
    return (lead + "先給我兩個小格子就能送，後兩項有空再補也可以：\n"
            "① 聯絡方式：電話或 Email，擇一即可\n"
            "② 想被協助的事：例如家人照護、鞋墊使用、App 下載或方案\n"
            "③ 稱呼：例如林小姐、王先生（選填）\n"
            "④ 使用場景：例如家庭照護、日照中心、物流倉儲（選填）\n"
            "範例：0912-345-678，想了解定位鞋墊的家庭照護方案。\n"
            "送出前我會先幫您整理，確認後才交給客服。")


def _summary_for_confirmation(state: dict) -> str:
    contacts = [value for value in (state.get("phone"), state.get("email")) if value]
    contact = "／".join(contacts) or state.get("contact", "")
    return ("我幫您把客服小紙條整理好了，客服接手會比較快看懂：\n"
            f"聯絡方式：{contact}\n"
            f"想被協助的事：{state.get('issue', '')}\n"
            f"稱呼：{state.get('name') or '未提供'}\n"
            f"使用場景：{state.get('use_scene') or _infer_use_scene(state.get('issue', ''))}\n\n"
            "如果內容正確，請按「同意並送出」。想補稱呼或使用場景，也可以直接回我一句；交給客服後，您不用重新說一次。")


def _consume_contact_bundle(state: dict, text: str) -> FlowResult:
    if SENSITIVE_VALUE_RE.search(text):
        return FlowResult(state, "這則我先不保存，主要是為了保護您。請不要傳密碼、驗證碼、卡號或身分證資料；只要留下電話或 Email，以及想被協助的事就好。", ["取消留言"], store_user_text=False)
    email, phone, issue = _parse_contact_request(text)
    email = email or state.get("email", "")
    phone = phone or state.get("phone", "")
    issue = issue or state.get("issue", "")
    if not (email or phone):
        # 「聯絡客服人員」不是需求，是他來的理由。
        #
        # 2026-09-09：`offer()` 改成直接回 contact_bundle 之後，開流程的那句話
        # 會變成流程裡的第一個回答。顧客連按兩次「聯絡客服」——今天 團隊 就
        # 連按了兩次「核心特色」，這不是罕見操作——第二次會被存成他的需求，
        # 於是工單上寫著「想被協助的事：聯絡客服人員」，而且再給一個 Email
        # 就直接跳到確認頁，**真正想問什麼從頭到尾沒有人問過**。
        #
        # 延後 import：`handoff_flow` 目前不相依整個選單堆疊（adaptive_phrases、
        # brand_profiles…），而 `classify_active_flow_input` 也是用注入的方式
        # 拿 detect。這裡照同一個原則，不把相依性提到模組層。
        from .line_menu import HANDOFF_MENU_KINDS, detect
        if detect(text) in HANDOFF_MENU_KINDS:
            issue = state.get("issue", "")
        next_state = {**state, "issue": issue} if len(issue) >= 2 else state
        return FlowResult(next_state, _contact_prompt("電話或 Email", bool(state.get("neutral"))), ["取消留言"])
    if len(issue) < 2:
        return FlowResult({**state, "email": email, "phone": phone},
                          _contact_prompt("想被協助的事", bool(state.get("neutral"))), ["取消留言"])
    name, use_scene = _parse_optional_profile(text)
    next_state = {**state, "step": "consent", "email": email, "phone": phone,
                  "contact": email or phone, "issue": issue,
                  "name": state.get("name") or name,
                  "use_scene": state.get("use_scene") or use_scene or _infer_use_scene(issue),
                  "category": state.get("category") or _infer_category(issue)}
    return FlowResult(next_state, _summary_for_confirmation(next_state), ["同意並送出", "取消留言"])


def advance(state: dict, answer: str, service_notice: str = "") -> FlowResult:
    """`service_notice` 只影響「留言送出後」那句承諾。

    以前不論幾點都回「客服會在服務時間接續處理」，顧客無從得知是十分鐘後
    還是明天早上。通道層改成傳入 service_hours.handoff_reply_notice()，
    非服務時間就會講出實際的上班時間點。
    """
    text = answer.strip()
    step = state.get("step")
    neutral = bool(state.get("neutral"))
    if is_handoff_exit_text(text):
        if neutral:
            return FlowResult({"step": "idle"}, "好喔，我先陪您留在智能客服這邊 😊\n您可以直接問產品、服務或方案，我們慢慢來。", cancelled=True)
        return FlowResult({"step": "idle"}, "好喔，我先陪您留在智能客服這邊 😊\n您可以直接問鞋墊、App、照護情境或方案，我們慢慢來。", cancelled=True)
    if step == "confirm":
        if text in {"聯絡客服人員", "確認聯絡客服"}:
            return FlowResult({**state, "step": "contact_bundle"}, _contact_prompt("", neutral), ["取消留言"])
        if EMAIL_RE.search(text) or PHONE_RE.search(text):
            return _consume_contact_bundle({**state, "step": "contact_bundle"}, text)
        if text not in {"聯絡客服人員", "確認聯絡客服"}:
            return FlowResult(state, "我先確認您的意思：想繼續讓我回答，還是請客服人員接手？", ["繼續問智能客服", "確認聯絡客服"])
    if step == "contact_bundle":
        return _consume_contact_bundle(state, text)
    if step == "name":
        if not text:
            return FlowResult(state, "您可以留一個方便稱呼的名字，簡短就好。", ["取消留言"])
        return FlowResult({**state, "step": "contact", "name": text[:60]}, f"謝謝您，{text[:30]}！\n先給我一個聯絡方式就好：Email 或電話擇一即可。", ["取消留言"])
    if step == "contact":
        email_ok = bool(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", text))
        digits = re.sub(r"\D", "", text)
        phone_ok = 8 <= len(digits) <= 15
        if not (email_ok or phone_ok):
            return FlowResult(state, "這看起來還不像 Email 或電話，我怕客服聯絡不到您。\n可以再留一次；如果想先回去問問題，也能點「取消留言」。", ["取消留言"])
        return FlowResult({**state, "step": "category", "contact": text[:120]},
                          "聯絡方式收到囉 📮\n這次主要想了解哪一類問題呢？",
                          ["產品特色", "規格尺寸", "APP 功能", "使用協助", "方案報價",
                           "補助申請", "售後服務", "合作洽詢", "其他問題"])
    if step == "category":
        if text not in {"產品特色", "規格尺寸", "APP 功能", "使用協助", "方案報價",
                        "補助申請", "售後服務", "合作洽詢", "其他問題"}:
            return FlowResult(state, "請選最接近的一項就好；如果真的不確定，選「其他問題」也可以。",
                              ["產品特色", "規格尺寸", "APP 功能", "使用協助", "方案報價",
                               "補助申請", "售後服務", "合作洽詢", "其他問題"])
        return FlowResult({**state, "step": "issue", "category": text},
                          f"了解，是「{text}」👍\n請用一句話告訴我想被協助的事。", ["取消留言"])
    if step == "issue":
        if len(text) < 2:
            return FlowResult(state, "再補一句想被協助的事就好，例如「想了解家庭方案」或「App 無法登入」，我會幫您整理得清楚一點。", ["取消留言"])
        return FlowResult({**state, "step": "preferred_time", "issue": text[:1000]}, "我記下來了。\n客服什麼時段聯絡您比較剛好呢？", ["平日上午", "平日下午", "不指定"])
    if step == "preferred_time":
        return FlowResult({**state, "step": "consent", "preferred_time": text[:80]},
                          "最後一步就好。\n是否同意客服依上面的聯絡方式回覆您？", ["同意並送出", "取消留言"])
    if step == "consent":
        if text in OPTIONAL_SKIP_TEXTS:
            text = "同意並送出"
        if text not in CONSENT_SEND_TEXTS:
            name, use_scene = _parse_optional_profile(text)
            if name or use_scene:
                next_state = {**state}
                if name:
                    next_state["name"] = name
                if use_scene:
                    next_state["use_scene"] = use_scene
                return FlowResult(next_state, _summary_for_confirmation(next_state), ["同意並送出", "取消留言"])
            return FlowResult(state, "還沒送出喔。請按「同意並送出」，或直接補稱呼／使用場景；不想補也可以按「略過」。", ["同意並送出", "略過", "取消留言"])
        promise = service_notice or "客服會在服務時間接續處理"
        return FlowResult({**state, "step": "complete"},
                          f"完成囉，謝謝您把重要資訊交給我 ✅\n{promise}；剛才的內容已整理好，您不用再重打一遍。",
                          complete=True)
    return FlowResult({"step": "idle"}, "剛才的留言已經收好。我也還在這裡，您可以繼續問產品、App、照護情境，或想輕鬆聊一句也可以。", cancelled=True)


def contact_summary(state: dict) -> str:
    contacts = [value for value in (state.get("phone"), state.get("email")) if value]
    contact = "／".join(contacts) or state.get("contact", "")
    return "\n".join([
        f"姓名：{state.get('name') or '未提供'}",
        f"聯絡方式：{contact}",
        f"使用場景：{state.get('use_scene') or _infer_use_scene(state.get('issue', ''))}",
        f"方便聯絡時間：{state.get('preferred_time', '未指定')}",
        f"問題類型：{state.get('category', '其他問題')}",
        f"問題：{state.get('issue', '')}",
        "聯絡同意：是",
    ])


def _infer_category(issue: str) -> str:
    rules = (
        ("方案報價", r"報價|價格|採購|幾雙|大量|批發"),
        ("機構導入", r"機構|日照|長照|醫院|床位|場域|導入|Gateway|倉儲|物流"),
        ("合作洽詢", r"合作|代理|經銷|代售|API|串接"),
        ("合作洽詢", r"企業|公司|商用"),
        ("售後服務", r"故障|壞掉|異常|維修|保固|付款失敗"),
        ("APP 功能", r"APP|App|app|登入|密碼|下載|定位|軌跡|圍籬"),
        ("補助申請", r"補助|申請資格"),
        ("規格尺寸", r"尺寸|規格|材質|續航|電池"),
        ("產品特色", r"鞋墊|定位器|產品|功能"),
    )
    for category, pattern in rules:
        if re.search(pattern, issue):
            return category
    return "其他問題"


# 2026-11-23 source/runtime 對齊：以下兩函數原本只存在於 runtime，
# 但 chat_core（has_contact_method）與 line_channel（start_contact_flow）已引用，
# 於是 source 一 import 就 ImportError。從正在服務的 runtime 原封不動補回，讓 source 追上。
def has_contact_method(text: str) -> bool:
    """顧客是否主動留下可聯絡的 Email 或電話。

    純數字訂單號不能被當電話。沒有「電話／聯絡」語境時，只接受以 0、+
    開頭或含常見分隔符的電話格式；Email 則由既有邊界完整比對。
    """
    value = text or ""
    if SENSITIVE_VALUE_RE.search(value):
        return False
    if EMAIL_RE.search(value):
        return True
    match = PHONE_RE.search(value)
    if not match:
        return False
    phone = match.group(0).strip()
    return bool(
        phone.startswith(("0", "+"))
        or re.search(r"[\s-]", phone)
        or re.search(r"電話|手機|聯絡|來電|phone|call|whatsapp", value, re.I)
    )


def start_contact_flow(reason: str, customer_text: str = "",
                       service_notice: str = "", tenant=None) -> FlowResult:
    """建立聯絡流程；若本句已留聯絡方式，立即解析而不再重問。"""
    proposed = offer(reason, service_notice, tenant=tenant)
    if reason == "contact_provided":
        return advance(proposed.state, customer_text, service_notice)
    return proposed
