"""Tenant-facing copy profiles.

The service logic is shared across tenants, but starter menus and smalltalk
must sound like the current brand.  This keeps UT/XunYi copy from leaking into
Fit-Notes conversations while preserving the same handoff, memory and context
machinery.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


UT_FORBIDDEN_IN_FIT_NOTES = ("UTTEC", "尋易", "Ultra Tag", "定位鞋墊", "AI智慧定位鞋墊", "AI 智慧定位鞋墊")


@dataclass(frozen=True)
class BrandProfile:
    slug: str
    assistant_name: str
    service_scope: str
    smalltalk_intro: str
    service_redirect: str
    reply_overrides: dict[str, tuple[str, list[str]]]


FIT_NOTES = BrandProfile(
    slug="fit-notes",
    assistant_name="Fit-Notes 客服小幫手",
    service_scope="保養、健康保健、運動保護、頭髮養護、購物與退換貨問題",
    smalltalk_intro=(
        "我是 Fit-Notes 客服小幫手。可以陪您輕鬆聊兩句，也能協助保養、健康保健、"
        "運動保護、頭髮養護、購物與退換貨問題。"
    ),
    service_redirect=(
        "我是 Fit-Notes 客服小幫手，剛才陪您聊了一下，接著我可以幫您看產品分類、"
        "用法成分、運費付款、退換貨或聯絡客服。請問想先從哪一項開始？"
    ),
    reply_overrides={
        "main_menu": (
            "您好，歡迎來到 Fit-Notes。這裡可以協助您快速找到產品、購物與客服方向：",
            ["產品特色", "購物須知", "查詢訂單", "付款", "配送", "退貨", "聯絡客服人員"],
        ),
        "company": (
            "Fit-Notes 是以日常保養與健康支持為核心的品牌，內容包含皮膚保養、健康保健、"
            "運動保護與頭髮養護等方向。若您想看品牌理念或商品分類，我可以接著幫您整理。",
            ["產品特色", "購物須知", "聯絡客服人員"],
        ),
        "product": (
            "可以，我先用好理解的方式介紹 Fit-Notes。\n\n"
            "Fit-Notes 主要整理保養、健康保健、運動保護與頭髮養護等產品資訊，回答時會以品牌知識庫為準，"
            "不把保健品說成藥品，也不亂承諾效果。\n\n"
            "您想先看產品分類、某一款商品用法，還是購物／配送問題？",
            ["產品特色", "購物須知", "聯絡客服人員"],
        ),
        "product_features": (
            "Fit-Notes 的產品資訊會依分類說明成分、用法與注意事項。若涉及個人膚況、用藥、孕哺或疾病判斷，"
            "我會建議交由客服或專業人員確認，這樣比較安心。",
            ["產品特色", "聯絡客服人員"],
        ),
        "commerce": (
            "購物須知我可以先幫您整理。Fit-Notes 常見問題包含付款方式、配送、國際寄送、訂單修改與退換貨；"
            "若要查個別訂單，會需要客服人員接續處理。",
            ["查詢訂單", "付款", "配送", "退貨", "聯絡客服人員"],
        ),
        "order_lookup": (
            "可以，我先幫您整理訂單查詢。為了保護資料，我不會直接猜訂單狀態；"
            "請留下訂單編號，以及 Email 或電話其中一項，我會整理給 Fit-Notes 客服接續確認。",
            ["聯絡客服人員", "購物須知", "配送"],
        ),
        "payment": (
            "付款方式會以 Fit-Notes 購物須知與結帳頁實際顯示為準。若您遇到刷卡、幣別或付款失敗問題，"
            "可以留下聯絡方式與狀況，我會幫您整理給客服。",
            ["購物須知", "聯絡客服人員"],
        ),
        "shipping": (
            "配送會依收件地區、物流與訂單狀態而不同。Fit-Notes 知識庫有提到國際配送與運費資訊；"
            "若您要查某筆訂單進度，請讓客服接續確認會最準。",
            ["購物須知", "聯絡客服人員"],
        ),
        "return_policy": (
            "退換貨我會保守回答，以 Fit-Notes 購物須知為準；像拆封、瑕疵、寄錯或退款時間這類個案，"
            "建議交給客服人員確認，避免讓您白跑流程。",
            ["購物須知", "聯絡客服人員"],
        ),
        "app": (
            "Fit-Notes 目前這個入口主要協助產品與購物客服，不是 App 操作型服務。"
            "您可以問商品分類、成分用法、付款配送或退換貨，我會依知識庫幫您整理。",
            ["產品特色", "購物須知", "聯絡客服人員"],
        ),
        "app_download": (
            "Fit-Notes 目前沒有在這個客服入口提供 App 下載連結。"
            "若您想找官方網站、商品頁或購物協助，可以告訴我需求，我會幫您整理。",
            ["產品特色", "購物須知", "聯絡客服人員"],
        ),
        "zh_tw_only": (
            "可以，我會使用繁體中文回覆。Fit-Notes 相關的產品、購物、退換貨與客服問題，都可以直接問我。",
            ["產品特色", "購物須知", "聯絡客服人員"],
        ),
    },
)


def profile_for(tenant=None) -> BrandProfile | None:
    slug = getattr(tenant, "slug", None)
    if slug == "fit-notes":
        return FIT_NOTES
    return None


def reply_override(kind: str, tenant=None) -> tuple[str, list[str]] | None:
    profile = profile_for(tenant)
    if profile is None:
        return None
    return profile.reply_overrides.get(kind)


def smalltalk_intro(tenant=None) -> str | None:
    profile = profile_for(tenant)
    return profile.smalltalk_intro if profile else None


def service_redirect(tenant=None) -> str | None:
    profile = profile_for(tenant)
    return profile.service_redirect if profile else None


# ── 誰可以說 UT 的話 ───────────────────────────────────────────────────
# 選單（line_menu.REPLIES）、閒聊（smalltalk）、轉回服務、轉真人流程的預設文案，
# 全都是 UT／尋易的內容。2026-09-11 部署探針：default 與 60b-news 問「產品介紹」
# 拿到定位鞋墊；Codex 異質審查再指出閒聊會自稱「UTTEC 有創科技的尋易客服小幫手」、
# 轉真人的說明寫著「尋易是定位與照護輔助工具」。
#
# 這裡是「主人」的唯一來源，line_menu／smalltalk／chat_core／handoff_flow 都讀它。
MENU_OWNER_SLUGS = frozenset({"uttec"})
# 模板文案（閒聊、轉回服務、轉真人）用的完整清單：連泛稱的「鞋墊」也算，
# 因為那些句子是寫給 UT 的，出現在別的品牌就是錯的。
# XunYi：Codex 異質審查 2026-09-11 指出英文閒聊 alien／bored 回的是「XunYi」，上一版清單沒收。
UT_BRAND_WORDS = ("尋易", "Ultra Tag", "UltraTag", "UTTEC", "有創科技", "定位鞋墊", "鞋墊",
                  "ultra-tag", "positioning insole", "insole", "Insole", "XunYi", "Xunyi", "xunyi")
# 任何回覆（包含知識庫與模型的答案）出口用的「品牌識別字」：不含泛稱的「鞋墊」——
# 別的品牌自己的知識庫可能合法地提到鞋墊（例如運動保護類商品），不能因此把答案換掉。
UT_IDENTITY_WORDS = ("尋易", "XunYi", "Xunyi", "xunyi", "UTTEC", "有創科技", "Ultra Tag", "UltraTag",
                     "ultra-tag", "定位鞋墊")


def speaks_as_owner(tenant=None) -> bool:
    """這個品牌能不能直接說 UT 的預設文案。

    沒有品牌、或品牌物件沒有 slug（單一品牌時代的呼叫與測試替身）＝主人，行為不變；
    正式的 Tenant 一定有 slug（資料表 NOT NULL），真實的其他品牌不會從這裡漏過去。
    """
    slug = getattr(tenant, "slug", None) if tenant is not None else None
    return slug is None or slug in MENU_OWNER_SLUGS


def has_ut_words(text: str) -> bool:
    # 不分大小寫：模型可能寫出「uttec」「XUNYI」（Codex 異質審查第三輪）。
    low = (text or "").lower()
    return any(word.lower() in low for word in UT_BRAND_WORDS)


def _has_identity_words(text: str) -> bool:
    low = (text or "").lower()
    return any(word.lower() in low for word in UT_IDENTITY_WORDS)


# 「我是某某」的自我介紹。只改自稱那一段——
#   內容裡客觀提到尋易（「我們不販售尋易產品」「文件稱它為『尋易客服小幫手』」）不能動；
#   英文只換到 assistant／bot 為止，後面的句子（例如退貨條件）一個字都不能吃掉。
# （Codex 異質審查第四輪：上一版中文會換掉引號裡的名稱、英文會把整個子句一起刪掉，
#   而「我是 UTTEC 的客服助理」這種說法又沒認出來。）
# （Codex 第五輪：中文句子裡用英文品牌名自稱「我是 XunYi 的客服助理」兩條都沒認出來；
#   反過來，引號裡的「我是…」是在引用別人的話，不是自稱，不能換。
#   第六輪：只看「我是」前面有沒有緊貼引號不夠——「您好，我是尋易客服小幫手。」前面是逗號。
#   所以先找出整段引號區間，落在區間裡的自稱一律不動。）
_UT_NAMES = r"(?:UTTEC|有創科技|尋易|Ultra\s*Tag|Xun\s*Yi)"
_ZH_INTRO = re.compile(
    rf"我是\s*[「『]?\s*{_UT_NAMES}"
    rf"(?:\s*(?:{_UT_NAMES}|的|[「」『』]))*"
    r"\s*(?:客服小幫手|客服助理|客服人員|智能客服|小幫手|助理)",
    re.IGNORECASE)
_EN_INTRO = re.compile(
    r"\bI(?:'m| am)\s+(?:the\s+|an?\s+)?(?:xun\s*yi|uttec|ultra\s*tag)(?:'s)?"
    r"(?:\s+(?:customer|service|support|virtual|ai|chat))*\s+(?:assistant|bot|helper|agent)\b",
    re.IGNORECASE)
# 成對的引號區間。英文單引號不算（I'm、XunYi's 的撇號會把整句切錯）。
# 不跨段落：沒有收尾的引號不會把後面整篇都當成引用。
# 有方向的引號（「」『』“”）要配對巢狀：「先選「開始」，我是…」裡第一個 」 不是結尾
# （Codex r7 Major：用正則找最近的 」 會讓外層引用提早結束，後面的「我是…」被當成自稱改掉）。
_QUOTE_PAIRS = {"「": "」", "『": "』", "“": "”"}
_QUOTE_CLOSERS = set(_QUOTE_PAIRS.values())
_ASCII_QUOTED = re.compile(r"\"[^\"\n]*\"")


def _quoted_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    stack: list[tuple[str, int]] = []
    for i, ch in enumerate(text):
        if ch == "\n":
            stack.clear()
        elif ch in _QUOTE_PAIRS:
            stack.append((ch, i))
        elif ch in _QUOTE_CLOSERS:
            for depth in range(len(stack) - 1, -1, -1):
                if _QUOTE_PAIRS[stack[depth][0]] == ch:
                    # 每一對收尾都記下來（不只最外層）：外層沒收尾時，裡層那段仍是引用。
                    spans.append((stack[depth][1], i + 1))
                    del stack[depth:]
                    break
    spans.extend(m.span() for m in _ASCII_QUOTED.finditer(text))
    return spans


def _replace_outside_quotes(pattern: re.Pattern, replacement: str, text: str) -> str:
    spans = _quoted_spans(text)

    def swap(match: re.Match) -> str:
        start = match.start()
        # 自稱本身帶的「」（我是「尋易」客服小幫手）起點在引號外面，照樣要換。
        if any(a <= start < b for a, b in spans):
            return match.group(0)
        return replacement

    return pattern.sub(swap, text)


def brand_display_name(tenant=None) -> str:
    """給中性文案用的品牌稱呼。沒有名字時說「我們」，不硬塞一個代稱。"""
    name = (getattr(tenant, "name", "") or "").strip()
    return name or "我們"


def brand_safe_reply(text: str, tenant=None, lang: str = "zh-TW", *, grounded: bool = False) -> str:
    """任何回覆送出前的最後一道：不是 UT 的品牌，不可以用 UT 的身分說話。

    2026-09-11 Codex 異質審查（第二輪）：模板一個一個修一定會漏——檢索沒結果時的
    俏皮後備句、模型閒聊，都會被 `introduce_chitchat_reply` 加上「我是尋易客服小幫手」。
    所以在出口（ChatCore.done、LINE 轉人工後的閒聊）統一收。

    第三輪修正：分清「自稱」與「客觀提到」。
        grounded=True（知識庫／模型依來源回答）  只改自我介紹，內容一個字都不動——
                                                 「我們不販售尋易產品」是合法的答案。
        grounded=False（閒聊、模板、後備句）      自我介紹改掉後仍有品牌識別字，整句換成中性澄清。
    """
    if speaks_as_owner(tenant) or not text:
        return text
    brand = brand_display_name(tenant)
    fixed = _replace_outside_quotes(_ZH_INTRO, f"我是{brand}的客服小幫手", text)
    fixed = _replace_outside_quotes(_EN_INTRO, f"I'm the {brand} service assistant", fixed)
    if grounded:
        return fixed
    if _has_identity_words(fixed):
        if lang == "en":
            return (f"I'm the {brand} service assistant. Could you tell me a bit more about "
                    "what you'd like to know, so I can point you to the right answer?")
        return f"我是{brand}的客服小幫手。想先確認一下：可以多說一點您想了解的產品或服務嗎？"
    return fixed
