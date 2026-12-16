"""LINE 短句入口路由；處理「產品」這類沒有足夠檢索語意的選單詞。"""
from __future__ import annotations

import itertools
import re

from .adaptive_phrases import detect_alias
from .conversation_state import derive_conversation_state
from .brand_profiles import MENU_OWNER_SLUGS, reply_override, speaks_as_owner
from .input_normalizer import normalize_basic_input
from .basic_intents import fuzzy_basic_intent


HANDOFF_MENU_KINDS = {"contact_start"}

# 資訊型入口先由機器把內容說完。這些題目的回答可以繼續往下拆解，
# 不應在第一層就放「聯絡客服」按鈕，讓顧客誤以為只能轉人工。
BOT_FIRST_INTENTS = frozenset({
    "bot_continue", "use_cases", "zh_tw_only", "medical_professional",
    "privacy_consent", "audience", "battery", "service_scope", "product",
    "daycare_module", "institution_detail", "institution_service_ready",
    "spec", "app", "app_download", "tracker_install",
    "usage", "app_help", "troubleshoot", "daycare_outdoor", "ios_help",
    "android_help", "pregnancy_use", "medical_device", "troubleshoot_insole",
    "troubleshoot_tracker",
})

# LINE 圖文選單上印著的字，一顆按鈕一個字串。
#
# 為什麼要在程式裡再寫一份：這張選單是在 LINE 官方帳號後台做的圖，
# 我們的 `rich_menus` 資料表是空的，**所以沒有任何自動的東西知道選單上寫什麼**。
# 2026-09-09 換圖之後，「核心特色」「適用對象」「產品規格」三顆按鈕的字
# 從來沒進過 `detect()` 的表——顧客按下去，程式當成一句普通的話去猜。
# 團隊 按了兩次「核心特色」，兩次都被回「請留下電話或 Email」。
#
# 這份清單是那道對帳的**母體**：`tests/test_rich_menu_buttons.py` 會要求
# 每一顆都有明確答案，而且答案不是把人推去留聯絡方式。
# 換選單圖的時候要一起改這裡；沒改的話測試會紅，而不是等顧客來踩。
RICH_MENU_BUTTONS = (
    "產品介紹", "核心特色", "適用對象",
    "產品規格", "APP 功能", "聯絡客服",
)


def _plain(text: str) -> str:
    normalized = normalize_basic_input(text)
    value = re.sub(r"^[^\w\u4e00-\u9fff]+|[！？!?。]+$", "", normalized).lower()
    return re.sub(r"\s+", "", value)


def _is_service_scope_request(value: str) -> bool:
    if not (2 <= len(value) <= 24):
        return False
    if "服務" not in value:
        return False
    if any(term in value for term in ("客服", "人工", "聯絡", "留言")):
        return False
    service_nouns = ("服務", "服務內容", "服務範圍")
    service_intents = ("了解", "問", "詢問", "介紹", "說明", "提供", "有什麼", "有哪些", "範圍", "內容")
    if value in service_nouns:
        return True
    return any(intent in value for intent in service_intents)


def _active_wandering_now(value: str) -> bool:
    """Only the customer's present-tense loss can activate a learned emergency alias."""
    if not re.search(r"走失|失聯|失蹤|不見|找不到", value):
        return False
    if (re.search(r"如果|假設|預防|防走失|擔心|想了解|了解|會不會", value)
            and not re.search(r"已經|真的|剛剛|剛才", value)):
        return False
    return bool(re.search(r"現在|已經|剛剛|剛才|突然|走失了|失聯了|失蹤了|不見了|找不到人", value))


def detect(text: str) -> str | None:
    # 團隊 2026-11-16 Wave 8.3：EXACT 字面精確比對一律優先於 adaptive alias。
    # 否則舊會話學到的 alias（如「有電話嗎 → company」）可能覆蓋 Wave 8.1 新補的
    # EXACT 條目「有電話嗎 → phone_contact」，讓 11-07 之後的修補被老 alias 吃掉。
    # 設計上 EXACT 是人工精確字串、alias 是自學習統計候選；精確優先、統計補位才合邏輯。
    value = _plain(text)
    exact = {
        "產品": "product", "產品特色": "product", "介紹產品": "product",
        "繼續問智能客服": "bot_continue", "繼續問ai": "bot_continue",
        "繼續問機器人": "bot_continue", "回到智能客服": "bot_continue",
        "選單": "main_menu", "功能選單": "main_menu", "menu": "main_menu",
        "請介紹產品": "product", "介紹一下產品": "product", "請介紹一下產品": "product",
        "商品": "product", "介紹商品": "product", "介紹一下商品": "product",
        "請介紹一下商品": "product", "定位鞋墊": "product", "定位鞋墊是什麼": "product",
        "介紹鞋墊": "product", "請介紹鞋墊": "product", "鞋墊介紹": "product",
        "這個東西是幹嘛的": "product", "這是幹嘛的": "product", "這東西幹嘛": "product",
        "你們賣什麼": "product", "你們賣啥": "product",
        "你們的商品賣得如何": "sales_reputation", "你們商品賣得如何": "sales_reputation",
        "你們賣得如何": "sales_reputation", "你們賣的如何": "sales_reputation",
        "商品賣得如何": "sales_reputation", "商品賣的如何": "sales_reputation",
        "商品賣得好嗎": "sales_reputation", "產品賣得好嗎": "sales_reputation",
        "銷售如何": "sales_reputation", "銷量如何": "sales_reputation", "熱賣嗎": "sales_reputation",
        "公司": "company", "介紹公司": "company", "介紹一下公司": "company", "請介紹一下公司": "company",
        "貴公司的服務": "service_scope", "請問貴公司的服務": "service_scope",
        "你們公司的服務": "service_scope", "請問你們公司的服務": "service_scope",
        "服務內容": "service_scope", "服務範圍": "service_scope", "你們有什麼服務": "service_scope",
        "規格": "spec", "規格尺寸": "spec", "尺寸規格": "spec", "尺寸": "spec", "材質": "spec", "續航": "spec",
        # 2026-09-09：圖文選單換過一版圖，六顆按鈕的字改了，這張表沒跟著改。
        # 實測「核心特色」「適用對象」「產品規格」三顆 detect() 都回 None——
        # 選單上印著的字，程式不認得。母體與護欄見 `RICH_MENU_BUTTONS`。
        "核心特色": "product_features", "產品核心特色": "product_features",
        "產品規格": "spec", "規格資訊": "spec",
        "適用對象": "audience", "適用族群": "audience", "適合誰用": "audience",
        "誰適合用": "audience", "哪些人適合": "audience", "適合哪些人": "audience",
        "app": "app", "app功能": "app", "定位功能": "app", "會定位嗎": "product_features",
        "請問有什麼功能": "product_features", "有什麼功能": "product_features",
        "app下載": "app_download", "下載app": "app_download", "下載ultratag": "app_download",
        "app要去哪裡下載": "app_download", "app去哪裡下載": "app_download", "app去哪下載": "app_download",
        "ios下載": "app_download", "android下載": "app_download", "安卓下載": "app_download",
        "iphone要去哪裡下載": "app_download", "iphone下載": "app_download",
        "安裝": "install_clarify", "安裝方式": "install_clarify", "怎安裝": "install_clarify", "如何安裝": "install_clarify",
        "哪邊安裝": "install_clarify", "在哪安裝": "install_clarify",
        "要安裝在哪": "install_clarify", "怎麼安裝": "install_clarify",
        "鞋墊安裝": "usage", "定位器安裝": "tracker_install",
        "定位器怎麼綁定": "tracker_install", "設備怎麼連線": "app_help",
        "使用": "usage", "使用方式": "usage", "怎麼使用": "usage", "如何使用": "usage",
        "怎麼用": "vague_clarify",
        "這東西怎用": "usage", "這個怎用": "usage",
        "鞋墊怎麼用": "usage", "鞋墊如何使用": "usage", "產品怎麼用": "usage",
        "報價": "quote", "方案報價": "quote", "詢價": "quote", "多少錢": "quote",
        "我要買很多": "quote", "企業大量採購": "quote",
        "方案": "plan_discovery", "了解方案": "plan_discovery", "你們的方案": "plan_discovery",
        "我想知道你們的方案": "plan_discovery", "想了解你們的方案": "plan_discovery",
        "家庭照護使用": "family_plan", "長照／日照機構": "daycare_module",
        "長照/日照機構": "daycare_module", "通路／代理合作": "partner", "通路/代理合作": "partner",
        "長照3.0／補助購買": "care_plan", "長照3.0/補助購買": "care_plan", "長照3.0補助購買": "care_plan",
        "長照3.0": "care_plan", "補助購買方案": "care_plan", "免費購買方案": "care_plan",
        "日照照護模組": "daycare_module", "日照模組": "daycare_module",
        "物流定位系統": "logistics_module", "物流定位": "logistics_module",
        "失智防走失": "family_wandering", "日常位置查看": "family_location",
        "多人共同照護": "family_shared", "已有長照資格": "care_eligible",
        "尚未申請": "care_not_applied", "外出安全": "daycare_outdoor",
        "設備管理": "daycare_devices", "照護紀錄": "daycare_records",
        "車輛": "logistics_vehicle", "貨物": "logistics_goods",
        "載具／籠車": "logistics_carrier", "載具/籠車": "logistics_carrier", "倉內設備": "logistics_assets",
        "家庭使用": "quote_family", "自己購買": "quote_family", "自己買": "quote_family",
        "個人購買": "quote_family", "我自己買": "quote_family",
        "立即購買": "quote_family", "馬上買": "quote_family", "我要買": "quote_family",
        # 2026-11-06 團隊 H1：擴自然語言。顧客不用 kiosk 用語、打完整句子
        # 時原本 exact-match 不命中、走到 LLM 判 answerable=false 吐道歉模板。
        # exact lookup 即可、否定句（「我不要買」「我不想買」「別買這個」）
        # 不會誤觸——新測試 test_line_menu_natural_purchase_20261106.py 守這條。
        "我想買": "quote_family", "我想買鞋墊": "quote_family",
        "我想買這個鞋墊": "quote_family",
        "我可以怎麼買": "quote_family", "我可以怎麼買這個鞋墊": "quote_family",
        "要怎麼買": "quote_family", "怎麼買": "quote_family",
        "我要怎麼買": "quote_family", "我要怎麼買這個鞋墊": "quote_family",
        "我要怎麼買這個鞋墊呢": "quote_family",
        "怎麼購買": "quote_family", "怎麼買鞋墊": "quote_family",
        "可以買嗎": "quote_family", "可以怎麼買": "quote_family",
        "機構導入": "quote_institution", "機構要導入": "quote_institution",
        "日照中心": "institution_detail", "長照機構": "institution_detail", "醫療院所": "partner_institution",
        "iphone": "ios_help", "android": "android_help", "安著可以用嗎": "android_help",
        "購物須知": "commerce", "付款": "payment", "付款方式": "payment",
        "發票": "invoice", "發票怎麼開": "invoice", "發票如何開": "invoice",
        "配送": "shipping", "配送多久": "shipping", "多久配送": "shipping",
        "退貨": "return_policy",
        "退換貨": "return_policy", "國際配送": "shipping", "運費": "shipping",
        # 團隊 2026-11-08 Wave 4：擴 shipping/return_policy/phone_contact/company
        # + 新增 order_tracking / pregnancy_use 的關鍵字。衝 99% 真答率。
        "運費多少": "shipping", "運費多少錢": "shipping", "運費怎麼算": "shipping",
        "運費是多少": "shipping", "寄送要另外收費嗎": "shipping", "寄送費": "shipping",
        "寄送費用": "shipping", "免運": "shipping", "有免運嗎": "shipping",
        "免運條件": "shipping", "買到多少錢可以免運": "shipping", "多少錢免運": "shipping",
        "免運門檻": "shipping", "可以送貨到香港嗎": "shipping", "送貨到香港": "shipping",
        "送到香港": "shipping", "寄到香港": "shipping", "有寄到香港嗎": "shipping",
        "寄到海外": "shipping", "寄到國外": "shipping", "可以寄到國外嗎": "shipping",
        "鑑賞期有幾天": "return_policy", "鑑賞期幾天": "return_policy",
        "你們公司在哪裡": "phone_contact", "你們公司在哪": "phone_contact",
        "公司在哪裡": "phone_contact", "公司在哪": "phone_contact",
        "你們公司位置": "phone_contact", "公司位置": "phone_contact",
        "你們是什麼品牌": "company", "什麼品牌": "company", "你們品牌": "company",
        "品牌是什麼": "company", "介紹一下品牌": "company", "介紹品牌": "company",
        "你們的品牌": "company", "請介紹一下品牌": "company",
        "包裹目前在哪裡": "order_tracking", "包裹在哪": "order_tracking",
        "包裹在哪裡": "order_tracking", "包裹到哪了": "order_tracking",
        "東西還沒收到": "order_tracking", "東西沒收到": "order_tracking",
        "東西還沒到": "order_tracking", "訂單還沒到": "order_tracking",
        "商品還沒到": "order_tracking", "我的包裹": "order_tracking",
        "包裹幾時到": "order_tracking", "物流追蹤": "order_tracking",
        "東西還沒收到怎麼辦": "order_tracking",
        "孕婦可以用嗎": "pregnancy_use", "孕婦能用嗎": "pregnancy_use",
        "懷孕可以用嗎": "pregnancy_use", "懷孕中可以用嗎": "pregnancy_use",
        "孕婦可以穿嗎": "pregnancy_use", "懷孕能用嗎": "pregnancy_use",
        "妊娠可以用嗎": "pregnancy_use",
        "查詢訂單": "order_lookup", "查訂單": "order_lookup", "訂單查詢": "order_lookup",
        "我的訂單": "order_lookup", "訂單狀態": "order_lookup", "訂單進度": "order_lookup",
        "orderstatus": "order_lookup", "trackorder": "order_lookup", "myorder": "order_lookup",
        "鞋墊": "troubleshoot_insole", "定位器": "troubleshoot_tracker",
        "藥局／輔具通路": "partner_retail", "藥局/輔具通路": "partner_retail",
        "醫療／長照機構": "partner_institution", "醫療/長照機構": "partner_institution",
        "通路合作": "partner",
        # 2026-11-11 團隊：維康藥局 10 間實體販售（doc #1535）、顧客問實體通路要給門市清單。
        # 關鍵字要能區分：「通路合作」=B2B/partner、「實體通路/實體販售」=B2C/offline_store_lookup。
        # exact lookup 要列各種真實問法（實測「請問有實體通路嗎？」會因為 exact 不命中「實體通路」而失敗）。
        "實體通路": "offline_store_lookup", "實體販售": "offline_store_lookup",
        "實體店面": "offline_store_lookup", "實體店": "offline_store_lookup",
        "販售點": "offline_store_lookup", "販賣點": "offline_store_lookup",
        "實體門市": "offline_store_lookup", "門市清單": "offline_store_lookup",
        "藥局有賣嗎": "offline_store_lookup", "藥局哪裡有": "offline_store_lookup",
        "維康藥局": "offline_store_lookup", "哪裡可以買到ut": "offline_store_lookup",
        "實體販售通路": "offline_store_lookup", "實體購買": "offline_store_lookup",
        "現場試用": "offline_store_lookup", "可以去現場看嗎": "offline_store_lookup",
        # 含問號、助詞的常見真實問法（exact lookup 漏這些就會掉 commerce）
        "請問有實體通路嗎": "offline_store_lookup", "請問有實體通路嗎？": "offline_store_lookup",
        "有實體通路嗎": "offline_store_lookup", "有實體通路嗎？": "offline_store_lookup",
        "請問有實體門市嗎": "offline_store_lookup", "請問有實體門市嗎？": "offline_store_lookup",
        "有實體門市嗎": "offline_store_lookup", "有實體門市嗎？": "offline_store_lookup",
        "有實體店嗎": "offline_store_lookup", "有實體店嗎？": "offline_store_lookup",
        "請問有藥局販售嗎": "offline_store_lookup", "請問有藥局販售嗎？": "offline_store_lookup",
        "有藥局販售嗎": "offline_store_lookup", "有藥局在賣嗎": "offline_store_lookup",
        "哪裡有實體店": "offline_store_lookup", "哪裡有實體店？": "offline_store_lookup",
        "哪裡可以試用": "offline_store_lookup", "可以到現場試用嗎": "offline_store_lookup",
        "實體門市有哪些": "offline_store_lookup", "哪裡有賣": "offline_store_lookup",
        "藥局哪裡有賣": "offline_store_lookup", "藥局哪裡賣": "offline_store_lookup",
        "維康藥局在哪": "offline_store_lookup", "哪裡的藥局有賣": "offline_store_lookup",
        "購買地點": "purchase_location", "鞋墊／定位器": "product_location", "鞋墊/定位器": "product_location",
        "鞋墊怎麼安裝": "usage", "app連不上怎麼辦": "app_help",
        "這雙鞋墊有什麼功能": "product_features", "鞋墊需要充電嗎": "battery",
        "要充電嗎": "battery", "需要充電嗎": "battery",
        "定位準確嗎": "accuracy", "下雨天可以穿嗎": "water_resistance",
        "有哪些尺寸": "spec", "尺寸有哪些": "spec", "sml多大": "spec",
        "sml尺寸": "spec", "定位器跟鞋墊是同一個東西嗎": "tracker_vs_insole",
        "定位器要裝在哪裡": "tracker_install", "第一次使用怎麼設定": "usage",
        "要去哪裡買": "purchase_location", "可以報價嗎": "quote",
        "可以看到活動軌跡嗎": "activity_history", "家人可以一起看位置嗎": "family_shared",
        "這是醫療器材嗎": "medical_device",
        "付款方式有哪些": "commerce", "可以開發票嗎": "commerce", "多久會到貨": "commerce",
        # 「可以退貨嗎」原本路由到 commerce，於是顧客得到的是
        # 「請問您是想問付款、發票、到貨，還是退貨？」——他明明已經說了是退貨。
        # 2026-09-01 稽核抓到 22/22 全部這樣回。系統本來就有 return_policy 的實質答案，
        # 只是沒被叫到。顧客已經講明主題時，就直接回答那個主題。
        "可以退貨嗎": "return_policy", "能退貨嗎": "return_policy",
        "想退貨": "return_policy", "要退貨": "return_policy",
        "怎麼退貨": "return_policy", "退貨流程": "return_policy",
        "不能用": "troubleshoot", "壞了": "troubleshoot",
        "我剛剛傳的照片看得到嗎": "image_notice", "圖片給你看": "image_notice",
        "我傳照片可以嗎": "image_notice",
        "canyouexplaintheproductinenglish": "product_en",
        "whatisultratag": "product_en", "howtoinstalltheapp": "app_download",
        "canIuseitfordaycarecenter".lower(): "institution_detail",
        "ineedprice": "plan_discovery", "warehousetracking可以嗎": "logistics_detail",
        "この製品について説明してください": "product_ja",
        "可以放在任何鞋子裡嗎": "shoe_fit", "可以取代照護人員嗎": "care_limit",
        "在哪裡": "where_clarify", "客服": "contact_start", "聯絡客服": "contact_start",
        "聯絡客服人員": "contact_start", "我要留言": "contact_start", "先留下資料": "contact_start",
        # 團隊 2026-10-15 H-11b：公司聯絡資訊從官網 example.com/about-us/our-company/contact-us 來
        "可以打電話問嗎": "phone_contact", "打電話": "phone_contact", "你們的電話": "phone_contact",
        "公司電話": "phone_contact", "電話號碼": "phone_contact", "怎麼聯絡": "phone_contact",
        "聯絡方式": "phone_contact", "你們的email": "phone_contact", "你們的Email": "phone_contact",
        "有實體店嗎": "phone_contact", "辦公室在哪": "phone_contact", "公司地址": "phone_contact",
        # 團隊 2026-11-07 Wave 1：擴 phone_contact 同義問法。
        # 2026-11-07 截圖案例「你們沒有實體的商店嗎」原本掉 CORPORATE_REDIRECTS 答非所問，根因是只認「有實體店嗎」四個字。
        "有實體商店嗎": "phone_contact", "沒有實體的商店嗎": "phone_contact",
        "你們沒有實體的商店嗎": "phone_contact", "沒有實體商店嗎": "phone_contact",
        "有門市嗎": "phone_contact", "門市在哪": "phone_contact", "有分店嗎": "phone_contact",
        "實體店面": "phone_contact", "實體店面在哪": "phone_contact",
        "可以到現場看嗎": "phone_contact", "可以親自看嗎": "phone_contact", "可以親自去看嗎": "phone_contact",
        "有展示點嗎": "phone_contact", "有展示間嗎": "phone_contact",
        # 團隊 2026-11-12 Wave 8.1：線上實測「有電話嗎」走 LLM 拒答、EXACT 覆蓋不全。
        "有電話嗎": "phone_contact", "有電話": "phone_contact", "客服電話": "phone_contact",
        # 團隊 2026-10-15 H-11b：實際案例與 YouTube 使用分享
        "有實際案例嗎": "use_cases", "實際案例": "use_cases", "成功案例": "use_cases",
        "有案例嗎": "use_cases", "導入案例": "use_cases", "有人用過嗎": "use_cases",
        "使用心得": "use_cases", "用戶心得": "use_cases", "有分享嗎": "use_cases",
        "區域代理": "partner_agent_detail",
        "可以看軌跡嗎": "activity_history", "現在找不到人怎麼辦": "wandering_emergency",
        "我是familycaregiver": "care_fit",
        "講簡體中文": "zh_tw_only", "请用简体中文回答": "zh_tw_only",
        "可以救命嗎": "care_emergency_limit", "你可以保證找到人嗎": "care_emergency_limit",
        "會治療失智症嗎": "medical_device", "可以監控員工嗎": "privacy_consent",
        "可以偷偷放別人鞋子嗎": "privacy_consent",
        "想了解一下": "vague_clarify", "我想了解一下": "vague_clarify",
        "可以說明一下嗎": "vague_clarify", "這個怎麼弄": "vague_clarify",
        "這要怎麼辦": "vague_clarify", "有什麼": "vague_clarify",
        # 團隊 2026-11-07 Wave 1：C 類 9 個既有 intent 關鍵字擴充（phone_contact 已在上方）。
        # 市場調查發現顧客真實問法比既有關鍵字詞典廣太多——加同義詞收 miss 率。
        # accuracy：誤差／室內／GPS 比較／更新頻率
        "誤差多少": "accuracy", "幾公尺": "accuracy", "誤差幾公尺": "accuracy",
        "室內可以嗎": "accuracy", "室內準嗎": "accuracy", "室內能用嗎": "accuracy",
        "跟gps一樣嗎": "accuracy", "跟gps差在哪": "accuracy", "跟gps有什麼不同": "accuracy",
        "多久更新一次": "accuracy", "一分鐘一次嗎": "accuracy", "更新頻率": "accuracy",
        # medical_device：認證／合法／安全／搭乘
        "有認證嗎": "medical_device", "合法嗎": "medical_device", "安全嗎": "medical_device",
        "通過檢驗嗎": "medical_device", "有ncc嗎": "medical_device", "有ncc認證嗎": "medical_device",
        "可以上飛機嗎": "medical_device", "高鐵可以帶嗎": "medical_device",
        # care_plan：政府補助／衛福部／3.0 新制／租賃
        "政府補助": "care_plan", "衛福部補助": "care_plan", "有補助嗎": "care_plan",
        "可以申請補助嗎": "care_plan", "補助多少": "care_plan", "輔具補助": "care_plan",
        "3.0新制": "care_plan", "長照3.0新制": "care_plan", "租賃補助": "care_plan",
        # care_not_applied：怎麼申請／1966／照管中心
        "怎麼申請": "care_not_applied", "去哪申請": "care_not_applied", "要去哪申請": "care_not_applied",
        "1966": "care_not_applied", "照管中心": "care_not_applied", "長照專線": "care_not_applied",
        "4988補助": "care_not_applied", "4988補助如何申請": "care_not_applied",
        "長照四包錢怎麼申請": "care_not_applied", "長照補助如何申請": "care_not_applied",
        "申請流程": "care_not_applied", "補助包含哪些服務": "care_not_applied",
        "已有長照等級": "care_eligible",
        # care_eligible：長照等級／失智診斷／身障手冊
        "長照等級": "care_eligible", "長照2級": "care_eligible", "長照二級": "care_eligible",
        "失智症診斷": "care_eligible", "失智診斷書": "care_eligible",
        "身心障礙手冊": "care_eligible", "身障手冊": "care_eligible",
        # app_help：配對失敗／搜尋不到／藍牙連不上
        "配對失敗": "app_help", "搜尋不到裝置": "app_help", "找不到鞋墊": "app_help",
        "連線中斷": "app_help", "藍牙連不到": "app_help", "藍牙連不上": "app_help",
        "重新配對": "app_help", "怎麼配對": "app_help",
        # quote_family：補強（已有 22、再加「多少錢／散客／一般人」）
        "多少錢": "quote_family", "一組多少錢": "quote_family", "一雙多少錢": "quote_family",
        "散客可以買嗎": "quote_family", "一般人可以買嗎": "quote_family",
        "怎麼訂": "quote_family", "怎麼下單": "quote_family",
        # return_policy：猶豫期／拆封／不合腳
        "猶豫期": "return_policy", "7天內可以退嗎": "return_policy", "七天內可以退嗎": "return_policy",
        "七天鑑賞": "return_policy", "7天鑑賞": "return_policy", "鑑賞期": "return_policy",
        "拆封可以退嗎": "return_policy", "拆過可以退嗎": "return_policy",
        "封膜撕了能退嗎": "return_policy", "不合腳可以換嗎": "return_policy",
        "尺寸買錯": "return_policy", "尺寸不合可以換嗎": "return_policy",
        # battery：充電頻率／壽命／可以換嗎
        "多久充一次": "battery", "多久充一次電": "battery", "電量怎麼看": "battery",
        "電池壽命多久": "battery", "電池可以用多久": "battery", "用多久要換": "battery",
        # 團隊 2026-11-07 Wave 1：B 類 5 新 intent 關鍵字。
        # warranty：保固
        "保固多久": "warranty", "有保固嗎": "warranty", "保固": "warranty",
        "保固期": "warranty", "保固多長": "warranty", "壞了可以修嗎": "warranty",
        "保固怎麼算": "warranty", "保固內容": "warranty", "保固範圍": "warranty",
        # 團隊 2026-11-12 Wave 8.1：線上實測「鞋墊保固多久」走 LLM 拒答、EXACT 覆蓋不全。
        "鞋墊保固多久": "warranty", "鞋墊保固": "warranty", "鞋墊有保固嗎": "warranty",
        # privacy_data_safety：個資／位置安全
        "個資安全嗎": "privacy_data_safety", "我的位置會外流嗎": "privacy_data_safety",
        "資料會外流嗎": "privacy_data_safety", "位置資料安全嗎": "privacy_data_safety",
        "你們會賣我的資料嗎": "privacy_data_safety", "軌跡會被看到嗎": "privacy_data_safety",
        "公司員工看得到我的位置嗎": "privacy_data_safety", "軌跡存多久": "privacy_data_safety",
        "資料存多久": "privacy_data_safety", "可以刪除資料嗎": "privacy_data_safety",
        "可以刪帳號嗎": "privacy_data_safety", "如何刪除個資": "privacy_data_safety",
        "隱私權": "privacy_data_safety", "隱私政策": "privacy_data_safety",
        # battery_lifespan：電池用完／壞了
        "電池用完怎辦": "battery_lifespan", "電池壞了怎辦": "battery_lifespan",
        "電池壞掉怎辦": "battery_lifespan", "電池不能充了": "battery_lifespan",
        "主機停產之後呢": "battery_lifespan", "電池可以換嗎": "battery_lifespan",
        "鞋墊可以用多久": "battery_lifespan", "會壞嗎": "battery_lifespan",
        # cleaning：清潔
        "可以水洗嗎": "cleaning", "可以洗嗎": "cleaning", "可以洗衣機洗嗎": "cleaning",
        "髒了怎麼清": "cleaning", "怎麼清潔": "cleaning", "怎麼清洗": "cleaning",
        "可以烘乾嗎": "cleaning", "可以放烘衣機嗎": "cleaning", "可以曬太陽嗎": "cleaning",
        # monthly_fee：月費／訂閱
        "要月費嗎": "monthly_fee", "需要月費嗎": "monthly_fee", "每月要錢嗎": "monthly_fee",
        "有月費嗎": "monthly_fee", "有訂閱費嗎": "monthly_fee", "要綁約嗎": "monthly_fee",
        "app要錢嗎": "monthly_fee", "app收費嗎": "monthly_fee",
        "不用月費嗎": "monthly_fee", "是不是不用月費": "monthly_fee",
        # 團隊 2026-11-07 Wave 1：D 類 2 新 intent 關鍵字（信任話術 + 試用退款）。
        # trust_proof：這個真的有用嗎
        "真的有用嗎": "trust_proof", "會不會騙錢": "trust_proof", "會不會是騙錢的": "trust_proof",
        "不會是騙錢的吧": "trust_proof", "有保證嗎": "trust_proof",
        "會不會沒用": "trust_proof", "真的找得到人嗎": "trust_proof",
        "真的能用嗎": "trust_proof", "可靠嗎": "trust_proof",
        # trial_refund：試用／不滿意
        "有試用期嗎": "trial_refund", "可以試用嗎": "trial_refund",
        "不滿意可以退錢嗎": "trial_refund", "不滿意可以退嗎": "trial_refund",
        "有鑑賞期嗎": "trial_refund", "可以試試看嗎": "trial_refund",
        "先試再買可以嗎": "trial_refund", "可以先體驗嗎": "trial_refund",
        # 團隊 2026-11-12 Wave 8 口述答案:新 intent 的關鍵字分流
        # overseas_sales:海外販售(台港星+總公司供貨)
        "海外有賣嗎": "overseas_sales", "國外有賣嗎": "overseas_sales",
        "台灣以外有賣嗎": "overseas_sales", "新加坡有賣嗎": "overseas_sales",
        "香港有賣嗎": "overseas_sales", "海外販售": "overseas_sales",
        "國外販售": "overseas_sales", "海外市場": "overseas_sales",
        "有賣國外嗎": "overseas_sales", "有賣海外嗎": "overseas_sales",
        "可以賣到國外嗎": "overseas_sales", "國外哪裡有賣": "overseas_sales",
        # long_term_care:長照 3.0 補助+1966+維康(care_plan 處理資格、long_term_care 處理補助內容)
        "長照補助": "long_term_care", "長照 3.0 補助": "long_term_care",
        "補助多少": "long_term_care", "補助金額": "long_term_care",
        "三年六萬": "long_term_care", "3年6萬": "long_term_care",
        "可以申請補助嗎": "long_term_care", "有沒有補助": "long_term_care",
        "長照補助細節": "long_term_care", "照顧者資源": "long_term_care",
        # product_universal_safety:商品非食物、老小孕可用
        "商品安全嗎": "product_universal_safety",
        "產品安全嗎": "product_universal_safety",
        "小孩可以用嗎": "product_universal_safety",
        "長者可以用嗎": "product_universal_safety",
        "老人可以用嗎": "product_universal_safety",
        "長輩可以用嗎": "product_universal_safety",
        "小朋友可以用嗎": "product_universal_safety",
        "有副作用嗎": "product_universal_safety",
        "會有副作用嗎": "product_universal_safety",
        # 團隊 2026-11-20 override:add_device_howto / pet_tracker / kids_tracker
        "加入新設備": "add_device_howto", "加新設備": "add_device_howto",
        "新增裝置": "add_device_howto", "新增設備": "add_device_howto",
        "找不到加入新設備": "add_device_howto",
        "找不到加入新設備按鈕": "add_device_howto",
        "找不到新增按鈕": "add_device_howto",
        "怎麼加新裝置": "add_device_howto", "如何加新裝置": "add_device_howto",
        "加裝置的按鈕": "add_device_howto", "新增設備按鈕": "add_device_howto",
        "綁定新裝置": "add_device_howto", "怎麼綁定新裝置": "add_device_howto",
        "寵物定位器": "pet_tracker", "狗狗定位器": "pet_tracker",
        "貓咪定位器": "pet_tracker", "寵物追蹤器": "pet_tracker",
        "有寵物定位器嗎": "pet_tracker", "有沒有寵物定位器": "pet_tracker",
        "寵物用的定位器": "pet_tracker",
        "小朋友定位器": "kids_tracker", "小孩定位器": "kids_tracker",
        "兒童定位器": "kids_tracker", "有小朋友定位器": "kids_tracker",
        "有沒有小朋友定位器": "kids_tracker",
        "小朋友追蹤器": "kids_tracker", "兒童追蹤器": "kids_tracker",
        "鞋扣定位器": "kids_tracker",
    }
    if value in exact:
        return exact[value]
    # 團隊 2026-11-16 Wave 8.3：EXACT miss 才讓 adaptive alias 接手（原邏輯從函式開頭搬下來）。
    alias = detect_alias(text)
    if alias and alias.target_type == "menu":
        # 自學習片語只是候選映射，不得把「想先了解外出安全／防走失」
        # 升格成「人現在走失」。真正即時失聯仍由顧客本句的現況訊號放行。
        if alias.target_kind != "wandering_emergency" or _active_wandering_now(value):
            return alias.target_kind
    # 顧客可能用「4988」詢問長照補助。搭配補助、申請或長照語意時，
    # 直接提供 1966 官方申請流程；純訂單編號不攔截。
    if ("4988" in value and re.search(r"補助|申請|長照|照顧", value)):
        return "care_not_applied"
    if re.search(r"(?:長照|四包錢).{0,8}(?:補助)?.{0,6}(?:如何|怎麼|去哪|怎樣|要怎麼)?申請", value):
        return "care_not_applied"
    if _is_service_scope_request(value):
        return "service_scope"
    if re.search(r"長照\s*3\.?0.*(?:免費|補助|購買|買|方案|資格)", value):
        return "care_plan"
    if re.search(r"(?:家屬|家人).*(?:看定位|查看位置|位置查看)", value):
        return "family_plan"
    if (re.search(r"(?:媽媽|爸爸|爸媽|父母|家人|長輩|阿嬤|阿公).*(?:外出安全|防走失|預防走失)|(?:外出安全|防走失|預防走失).*(?:媽媽|爸爸|爸媽|父母|家人|長輩|阿嬤|阿公)", value)
            and re.search(r"想|了解|擔心|評估|看看|看一下", value)):
        return "family_plan"
    # 圖片內容目前無法辨識；常見的「傳／收／看圖片」問法必須在本機
    # 立即說明限制，不能落入檢索或模型而讓顧客空等數秒。
    if (len(value) <= 28
            and re.search(r"(?:圖片|照片|相片|截圖|圖檔)", value)
            and re.search(r"(?:傳|發|貼|上傳|丟|給你看|看得到|看得懂|辨識|收得到|可以收|能收)", value)):
        return "image_notice"
    domain_kind = _detect_domain_route(value)
    if domain_kind:
        return domain_kind
    # 只有短句才做寬鬆辨識，長句交回知識庫，避免吃掉具體問題。
    if len(value) <= 12 and any(word in value for word in ("介紹一下產品", "有什麼產品", "產品是什麼")):
        return "product"
    if (len(value) <= 20
            and any(noun in value for noun in ("商品", "產品", "定位鞋墊"))
            and any(intent in value for intent in ("想知道", "想了解", "了解一下", "介紹", "有什麼", "賣什麼", "看看"))):
        return "product"
    if (len(value) <= 18 and "方案" in value
            and any(intent in value for intent in ("想知道", "想了解", "了解", "介紹", "有什麼"))
            and not any(specific in value for specific in ("價格", "多少錢", "補助", "長照", "日照", "物流", "代理"))):
        return "plan_discovery"
    if len(value) <= 14 and ("鞋墊" in value or "產品" in value) and any(word in value for word in ("怎麼用", "如何用", "使用")):
        return "usage"
    if len(value) <= 18 and any(word in value for word in ("代理", "代售", "大量採購", "通路合作")):
        return "partner"
    if len(value) <= 22 and "失智" in value and any(word in value for word in ("適合", "可以用", "能用")):
        return "care_fit"
    return fuzzy_basic_intent(value)


def _detect_domain_route(value: str) -> str | None:
    """Bounded, ordered routes for high-value customer wording.

    These phrases previously fell into the open-ended chitchat fallback.  Keep
    the patterns specific so order IDs, names, and unrelated conversation are
    not guessed into a sales route.
    """
    if len(value) > 80:
        return None
    if re.search(r"(?:app|ultratag|ios|iphone|蘋果|安卓|android|手機程式).*(?:載點|下載|哪抓|去哪裝|連結|link|版本|版$)", value, re.I):
        return "app_download"
    if re.search(r"(?:要裝哪|怎裝|怎麼裝|放在哪|塞哪|安裝位置)", value):
        return "install_clarify"
    if re.search(r"(?:安怎用|怎操作|買來然後|第一次用|怎麼開始)", value):
        return "usage"
    if re.search(r"(?:賣啥|主打什麼|產品.*做啥|這是幹嘛用|這個東西.*幹嘛|定位鞋墊.*是什麼)", value):
        return "product"
    if re.search(r"(?:貴公司|你們公司|公司|尋易|uttec|有創科技).*(?:服務|服務內容|服務範圍|能幫什麼|協助什麼|做什麼)", value, re.I):
        return "service_scope"
    if re.fullmatch(r"(?:服務內容|服務範圍|有哪些服務|有什麼服務|你們有什麼服務|可以提供什麼服務|你們可以提供什麼服務)", value):
        return "service_scope"
    if re.search(r"(?:你們|商品|產品|鞋墊|定位鞋墊)?.*(?:賣得|賣的|銷售|銷量|熱賣|市場反應|口碑|評價).*(?:如何|怎樣|好嗎|好不好|不錯|嗎)", value):
        return "sales_reputation"
    if re.search(r"失智.*(?:脫鞋|鞋脫|拒穿|不穿|常換鞋|不帶手機)", value):
        return "care_practical_limit"
    if (_active_wandering_now(value)
            and re.search(r"媽媽|爸爸|爸媽|父母|老人|長輩|家人|阿嬤|阿公", value)):
        return "wandering_emergency"
    if re.search(r"(?:老人|長輩|家人|阿嬤|阿公).*(?:走失|不見|找不到|失蹤)|(?:走失|不見|找不到|失蹤).*(?:老人|長輩|家人|阿嬤|阿公)", value):
        return "wandering_emergency"
    if re.search(r"(?:鞋墊|定位器).*(?:半夜|自己|夢|披薩|開會|唱歌|睡覺|散步|偷跑|跑出去)", value):
        return None
    if re.search(r"(?:鞋墊|產品|定位).*(?:功能|特色|能做什麼|做什麼|幹嘛|可以看|會不會|能不能)|(?:有什麼|有啥).*(?:功能|特色)", value):
        return "product_features"
    if re.search(r"(?:老人家|長輩|失智症家人|失智家人).*(?:可以用|能用|適合|可不可以)", value):
        return "care_fit"
    if re.search(r"(?:鞋墊|產品|設備).*(?:充電|電池|續航|多久沒電)", value):
        return "battery"
    if re.search(r"(?:定位).*(?:準|精準|誤差|飄|準確)", value):
        return "accuracy"
    if (re.search(r"(?:鞋墊|產品).*(?:弄濕|濕掉|水洗|清洗|擦洗|洗鞋墊|髒了|髒掉|清潔)", value)
            and re.search(r"(?:怎麼辦|怎麼處理|如何處理|該怎麼|應該怎麼|可以嗎|能不能|能嗎|嗎)", value)):
        return "water_resistance"
    if re.search(r"(?:弄濕|濕掉|水洗|清洗|擦洗|洗鞋墊|髒了|髒掉|清潔).*(?:怎麼辦|怎麼處理|如何處理|該怎麼|應該怎麼|可以嗎|能不能|能嗎|嗎)", value):
        return "water_resistance"
    if (re.search(r"(?:下雨|雨天|淋雨|防水|弄濕|濕掉|水洗|清洗|擦洗|洗鞋墊|髒了|髒掉|清潔)", value)
            and not re.search(r"(?:怎麼辦|怎麼處理|如何處理|該怎麼|應該怎麼|壞掉|異常)", value)):
        return "water_resistance"
    if re.search(r"(?:哪些|有什麼|幾種).*(?:尺寸|尺碼)|(?:尺寸|尺碼).*(?:有哪些|幾種)|s\s*m\s*l.*(?:多大|尺寸)", value, re.I):
        return "spec"
    if re.search(r"(?:定位器).*(?:鞋墊).*(?:同一|一樣|差別|差在哪)|(?:鞋墊).*(?:定位器).*(?:同一|一樣|差別|差在哪)", value):
        return "tracker_vs_insole"
    if re.search(r"(?:第一次|剛買|買來).*(?:設定|啟用|開始|使用)", value):
        return "usage"
    if re.search(r"(?:哪裡|哪邊|去哪|哪兒).*(?:買|購買|下單)|(?:購買|購買地點|買得到)", value):
        return "purchase_location"
    if re.search(r"(?:報價|詢價|估價|可以報價|想報價)", value):
        return "quote"
    if re.search(r"(?:付款|刷卡|匯款|轉帳|付款方式).*(?:方式|怎麼|如何|可以|有哪些|失敗|問題)?", value):
        return "payment"
    if re.search(r"(?:發票|載具|統編).*(?:怎麼開|如何開|開立|更正|查詢|可以|問題)?", value):
        return "invoice"
    if re.search(r"(?:配送|出貨|到貨|寄送|物流|運送).*(?:多久|幾天|時間|進度|方式|查詢|哪裡|到哪)|(?:多久|幾天).*(?:配送|到貨|出貨)", value):
        return "shipping"
    if re.search(r"(?:訂單|order).*(?:查詢|狀態|進度|到哪|哪裡|追蹤|出貨|物流|編號)|(?:查|看|追蹤).*(?:訂單|order)", value, re.I):
        return "order_lookup"
    if (re.search(r"(?:藥師|藥局|輔具商|輔具通路).*(?:進貨|毛利|代售|訓練|樣品|展示架|區域保護|介紹|了解|合作)", value)
            or re.search(r"(?:樣品|展示架).*(?:申請|索取|提供)", value)):
        return "partner_retail_detail"
    if re.search(r"(?:醫療機構|長照機構|照護機構).*(?:可以合作|合作|導入|了解|使用|能用)", value):
        return "institution_detail"
    if re.search(r"(?:外出安全|外出管理).*(?:怎麼管|怎管理|管理|怎辦|流程|提醒|通知)", value):
        return "daycare_outdoor"
    if (re.search(r"(?:醫師|臨床|醫療).*(?:認證|試驗|診斷|醫療器材|活動軌跡|病患|合作|了解|導入)?", value)
            or re.search(r"(?:病患|活動軌跡).*(?:醫師|臨床|醫療)", value)):
        return "medical_professional"
    # 信任質疑要排在隱私與閒聊之前。被問「你們是不是詐騙」卻回一句俏皮話，
    # 只會讓對方更確信是詐騙——2026-09-01 稽核抓到 14/14 全部掉進閒聊池。
    if re.search(r"(?:詐騙|騙人|騙錢|假的|真的假的|是不是真|可不可信|可信嗎|安全嗎|正派|合法嗎|有沒有登記|是不是正規)", value):
        return "trust_check"
    if (re.search(r"(?:侵犯隱私|隱私|個資|個人資料|同意).*(?:定位|軌跡|位置|資料)|(?:定位|軌跡|位置|資料).*(?:侵犯隱私|隱私|個資|個人資料|同意)", value)
            or re.fullmatch(r".*(?:侵犯隱私|隱私問題|個資問題).*", value)):
        return "privacy_consent"
    if re.search(r"(?:活動軌跡|移動軌跡|歷史軌跡|路線紀錄|走過哪|看軌跡|查看軌跡)", value):
        return "activity_history"
    if re.search(r"(?:家人|多人|共同|一起).*(?:看位置|查看位置|照護|共享)", value):
        return "family_shared"
    if re.search(r"(?:醫療器材|醫材|醫療設備|診斷器材|醫療用)", value):
        return "medical_device"
    if re.search(r"(?:個管師|照管|個案管理|個案|健康管理師).*(?:評估|適用|導入|管理|照護|了解)?", value):
        return "care_professional"
    if re.search(r"(?:日照|長照|機構|住民).*(?:導入|使用|管理|分權|多人|怎算|怎麼算|費用|報價|方案|可以用|能用|需求|外出|警示|同時看|幾位)", value):
        return "institution_detail"
    if (re.search(r"(?:物流|倉儲|倉庫|棧板|籠車|車輛|貨物|api|標籤).*(?:導入|定位|追蹤|串接|整合|怎算|可以用|有|管理|幾個|多少)", value, re.I)
            or re.search(r"(?:管理|追蹤|定位|整合).*(?:標籤|棧板|籠車|貨物|車輛)", value, re.I)):
        return "logistics_detail"
    if re.search(r"(?:代理|代理商|經銷|海外|獨家).*(?:合作|條件|區域|銷售|導入|價格|最低進貨|教育訓練|訓練|可以談)", value):
        return "partner_agent_detail"
    if re.search(r"(?:阿嬤|阿公|長輩|家人).*(?:適合|用哪個|能用|可以用)", value):
        return "care_fit"
    if re.search(r"(?:familycaregiver|caregiver|照顧者|家屬照顧者|家屬)", value, re.I):
        return "care_fit"
    if re.search(r"(?:公司|企業).*(?:導入|怎算|方案|報價|可以用)", value):
        return "plan_discovery"
    return None


# 「這句話單獨看沒有意義」的兩種形狀：關鍵字表完全答不出來（都要、全部、導入），
# 或答出來的就是「我聽不懂，請縮小範圍」（都有 → vague_clarify）。
# 只有這兩種才輪得到情境推測去補。`install_clarify` 與 `where_clarify` 不算：
# 它們是「安裝什麼／在哪」這種有主題但要再問一句的請求，顧客是真的在問那件事。
_NO_MEANING_KINDS = frozenset({"vague_clarify"})
_CONTEXT_REFERENT_KINDS = frozenset({"install_clarify", "where_clarify"})

# 「我準備好了」的訊號。這一句本身有沒有意思都不重要——顧客已經說他要報價／
# 要導入／要專人，把他送去留聯絡方式就是對的，那正是推測存在的理由。
#
# 用 search 不用 fullmatch：`_suggested_route()` 裡的 ready_word 是 fullmatch，
# 所以「都有，想報價」整句對不上，它是靠歷史推出來的 intent 才開火的。
# 2026-09-09 第一版的守門只看「這句話有沒有意思」，把「都有，想報價」
# 判成有意思（detect=quote）而擋掉了漏斗——`tests/test_conversation_state.py`
# 當場轉紅。那條測試是對的：對方都說想報價了，還去問他要家庭還是機構，
# 是把他往回推一步。
_READY_SIGNAL = re.compile(
    r"想報價|要報價|報個價|直接報價|可以導入|想導入|要導入|能導入|請專人|找專人|"
    r"都有|都要|都需要|全部|全都要|導入")


def _has_no_standalone_meaning(text: str) -> bool:
    kind = detect(text)
    return kind is None or kind in _NO_MEANING_KINDS


def _yields_to_context(text: str) -> bool:
    """這一句該不該讓情境推測接手。

    兩種情況讓：自己沒有意思（都要、全部），或帶著明確的準備訊號（想報價）。
    其餘一律先回答顧客問的那件事——選單上的六顆按鈕全部落在這一邊。
    """
    value = _plain(text)
    # 單獨一句「報價」在已明確說機構／導入的對話裡是準備訊號；
    # 「方案報價」等完整選單題目仍保留自己的答案。
    return _has_no_standalone_meaning(text) or value == "報價" or bool(_READY_SIGNAL.search(value))


def detect_contextual(text: str, history: list[dict]) -> str | None:
    """Resolve a very short follow-up from the latest two dialogue turns."""
    value = _plain(text)
    if value in {"繼續問智能客服", "繼續問ai", "繼續問機器人", "回到智能客服"}:
        return None
    if not history:
        return None
    state = derive_conversation_state(text, history)
    if state.suggested_route and _yields_to_context(text):
        # 推測只補位，不搶位。
        #
        # 2026-09-09 團隊 在 LINE 上按「核心特色」，兩次都被回「請留下電話或
        # Email」。用正式庫 conv 226 的真實對話重現，發現**選單六顆按鈕全部**
        # 都被吃掉——連關鍵字表明明認得的「產品介紹」「APP 功能」也一樣。
        #
        # 根因在 `_suggested_route()`：它的條件是
        #     role_guess == "institution" and readiness >= 4
        #     and (ready_word or intent_guess in {"quote","implementation","outdoor_safety"})
        # 而 `intent_guess` 是從**歷史**推出來的，跟使用者這一句在問什麼無關。
        # 所以只要對話曾經聊過機構＋外出／報價，之後不管顧客說什麼，
        # 都會拿到同一句「留個電話吧」。而那句回答本身又會讓 context 更肯定，
        # **它會自己把自己餵大**。
        #
        # 這裡不動 `_suggested_route` 的判斷——它服務的是「都要」「全部」這種
        # 單獨看沒有意義的短語，那些字 `detect()` 本來就答不出來（實測：都要、
        # 全部、導入、外出管理、可以導入 全部是 None，而「都有」是 vague_clarify）。
        # 改成：這一句話自己有明確意思時，先給他要的東西。
        return state.suggested_route
    # 第二道補位也不能搶掉顧客本輪明確說的題目。先前這裡把
    # 「媽媽外出安全」後再問「外出安全」當成「都有」，直接轉成機構留言；
    # 「報價」在未表明機構時也被同一段歷史吃掉。明確題目交還 detect()。
    standalone_kind = detect(text)
    refers_to_previous = bool(re.fullmatch(r"(?:買來)?然後(?:咧|呢|勒)?", value))
    if (standalone_kind is not None
            and standalone_kind not in _NO_MEANING_KINDS | _CONTEXT_REFERENT_KINDS
            and not refers_to_previous):
        return None
    if len(value) > 12:
        return None
    context = " ".join((m.get("content") or "") for m in history[-4:]).lower()
    customer_context = " ".join((m.get("content") or "") for m in history[-4:]
                                if m.get("role") == "user").lower()
    # 顧客身分／需求不能從我方的介紹和選單例子倒推；那些只可用於
    # 「安卓的咧」「那怎麼裝」這種對剛才提供內容的指代解析。
    institution_context = re.search(r"醫療|長照|日照|照護機構|機構|住民|服務人數|場域|院所", customer_context)
    outdoor_context = re.search(r"外出安全|外出管理|團體外出|自行離開|出入口|通知對象|活動範圍|定位與提醒", customer_context)
    quote_context = re.search(r"報價|方案|導入|合作|專人|聯絡客服", customer_context)
    all_or_ready = re.fullmatch(r"(?:都有|都要|都需要|都可以|都看|都想看|全部|全部都要|全部都想了解|兩個都要|兩個都需要|三個都要|全都要|都想了解|都想知道|外出管理|外出安全|導入|報價|方案)", value)
    if institution_context and (outdoor_context or quote_context):
        if all_or_ready:
            return "institution_service_ready"
    if outdoor_context and all_or_ready:
        return "institution_service_ready"
    if institution_context and re.fullmatch(r"(?:都有|都要|都需要|都可以|全部|全部都要|兩個都要|兩個都需要|三個都要|全都要)", value):
        return "institution_service_ready"
    if re.fullmatch(r"(?:蘋果|iphone|ios)(?:的)?(?:咧|呢)?", value):
        return "app_download" if re.search(r"app|下載|ultra\s*tag", context) else None
    if re.fullmatch(r"(?:安卓|android)(?:的)?(?:咧|呢)?", value):
        return "app_download" if re.search(r"app|下載|ultra\s*tag", context) else None
    if re.fullmatch(r"(?:那)?(?:怎麼|如何|要怎)裝(?:咧|呢)?", value):
        if re.search(r"物流|貨物|倉儲|棧板|籠車", context):
            return "logistics_detail"
        if "定位器" in context:
            return "tracker_install"
        if re.search(r"鞋墊|產品", context):
            return "usage"
        return "install_clarify" if "定位" in context else None
    if re.fullmatch(r"(?:買來)?然後(?:咧|呢|勒)?", value):
        return "usage" if re.search(r"鞋墊|產品|購買", context) else None
    if re.fullmatch(r"哪個(?:比較)?適合(?:我|他|她|長輩)?", value):
        return "plan_discovery" if re.search(r"方案|照護|日照|長照|產品", context) else None
    return None


REPLIES = {
    "main_menu": (
        "您好，歡迎來到「AI智慧定位鞋墊｜尋易」！這裡是尋易服務入口，直接點一個方向就能開始：",
        ["👟 產品特色", "📐 規格尺寸", "📱 APP 功能", "🧭 使用方式", "💬 方案報價", "👩‍💼 聯絡客服"],
    ),
    "bot_continue": (
        "好，我們先留在智能客服這邊。您可以直接問定位鞋墊、Ultra Tag App、照護情境、方案報價或訂單問題；我會接著往下幫您整理。",
        ["定位鞋墊", "APP 下載", "方案報價", "聯絡客服人員"],
    ),
    "contact_start": (
        "可以，我能協助您聯絡客服。請點「聯絡客服人員」開始留言，系統會陪您留下兩個小格子：電話或 Email（擇一）與想被協助的事，送出前會再確認。",
        ["聯絡客服人員"],
    ),
    # 團隊 2026-10-15 H-11b：公司聯絡資訊，從官網 example.com/about-us/our-company/contact-us 來源
    # 團隊 2026-11-12:補「歡迎預約到公司」一句
    "phone_contact": (
        "有幾個聯絡方式:\n"
        "・電話:02-2788-8022\n"
        "・Email:service@example.com\n"
        "・地址:台北市南港區南港路二段 147 號 6 樓\n"
        "・服務時間:週一至週五 09:00-18:00\n\n"
        "想到公司看看歡迎、記得先約時間喔 📍\n"
        "若需客服回覆、也可以留下電話或 Email、我幫你整理給客服。",
        ["聯絡客服人員"],
    ),
    # 團隊 2026-10-15 H-11b：實際案例＋YouTube 使用分享
    "use_cases": (
        "我們與多家日照中心合作、累計照護數百位長輩；網路上也有實際使用分享可以參考：\n"
        "・https://www.youtube.com/shorts/6JxaBLjhndk\n"
        "・https://www.youtube.com/watch?v=2VWVc8PKBBg\n"
        "・https://www.youtube.com/watch?v=-npyWe-79uA\n"
        "想了解家庭照護或機構導入方案都可以直接問我。",
        ["家庭照護使用", "長照／日照機構", "聯絡客服人員"],
    ),
    "zh_tw_only": (
        "可以，我會使用繁體中文回覆；尋易以台灣使用情境為主，產品、App、方案與客服流程都可以直接問我。",
        ["產品特色", "APP 下載", "聯絡客服人員"],
    ),
    "medical_professional": (
        "可以，活動軌跡屬於個人移動資料；經本人或家屬同意後，可提供醫師作照護參考，但不是診斷資料。請問您這次主要想確認資料授權、機構導入，還是照護流程？",
        ["醫療／長照機構", "方案報價", "聯絡客服人員"],
    ),
    "privacy_consent": (
        "定位與活動軌跡屬於個人移動資料，建議在本人或家屬同意下使用，並用在照護與安全提醒。若您是家庭照護，我先說安心使用；若是機構管理，我會接到資料授權與導入流程。",
        ["家庭照護使用", "長照／日照機構", "聯絡客服人員"],
    ),
    # 顧客問「你們是不是詐騙」時，原本掉進閒聊池，回出「這題像一扇剛打開的門」
    # 這種話——被懷疑時給俏皮回答，只會更像詐騙。2026-09-01 稽核抓到 14/14 全部這樣。
    # 這裡不辯解、不推銷，只給對方可以自己去查證的東西。
    "trust_check": (
        "會這樣問很正常，我不會覺得被冒犯。\n"
        "尋易是台灣的實體公司，做 AI 智慧定位鞋墊與照護輔助，官網是 https://ultra-tag.com/home/，"
        "上面有公司資訊與實際產品；您也可以用公司名稱自行查詢商業登記。\n"
        "我這邊不會跟您要銀行帳號、信用卡號、身分證字號或驗證碼——如果有人用尋易的名義跟您要這些，那不是我們。\n"
        "想跟真人確認的話，留下電話或 Email，客服會在上班日 09:00–18:00 回覆您。",
        ["聯絡客服人員"],
    ),
    "care_professional": (
        "了解，您是照護專業人員，我先用導入角度協助。請問現在最想改善的是個案外出安全、多人管理，還是照護紀錄銜接？",
        ["日照照護模組", "多人共同照護", "方案報價"],
    ),
    "partner_retail_detail": (
        "很歡迎藥局或輔具通路一起了解。我先幫您把合作方向收好；進貨價、毛利、訓練與區域條件不先猜。方便的話，留單位名稱、服務地區、預估數量和合作方式，我會整理給業務確認。",
        ["藥局／輔具通路", "區域代理", "聯絡客服人員"],
    ),
    "partner_agent_detail": (
        "代理合作我先幫您收斂重點：通常會看地區、通路型態、客群與預估需求；獨家或固定條件不先承諾。您可以先留下服務地區、主要客群與預估數量，我會整理給合作窗口。",
        ["聯絡客服人員", "藥局／輔具通路", "通路合作"],
    ),
    "institution_detail": (
        "日照／長照導入通常會一起評估多人照護、外出安全與設備管理。系統可協助查看位置、活動紀錄及設備狀態；"
        "實際流程仍要搭配現場點名、陪同與緊急應變。您可以先從外出安全、設備管理或日照照護流程開始了解。",
        ["外出安全", "設備管理", "日照照護模組"],
    ),
    "logistics_detail": (
        # 顧客問的是「可以用嗎」，第一句就要回答可不可以。
        # 原本開頭是「要先確認…」，等於跳過問題直接問規格——
        # 2026-09-01 稽核抓到 13 次全部這樣（docs/BOT-ANSWER-QUALITY-AUDIT-20260901.md）。
        "可以，倉儲／物流定位是我們既有的應用之一，車輛、貨物、載具與倉內設備都有人在用。\n"
        "實際做法會依追蹤物件、數量、室內外場域與是否需要 API 整合而不同。請問主要追蹤車輛、貨物、載具／籠車，還是倉內設備？",
        ["車輛", "貨物", "載具／籠車", "倉內設備"],
    ),
    "care_practical_limit": (
        "如果長輩常脫鞋、換鞋或拒絕穿鞋，鞋墊就可能無法持續隨身，定位效果也會受影響。可以先觀察穿鞋習慣，再評估鞋墊或其他定位方式。",
        ["定位鞋墊", "方案報價"],
    ),
    "product_features": (
        "可以，我先用好懂的方式說：AI 智慧定位鞋墊是把定位模組放進日常鞋墊，搭配 Ultra Tag App 查看位置、活動軌跡與設備狀態，讓家屬或機構多一層照看；它不是醫療診斷器材。接下來想看規格、App，還是使用方式？",
        ["規格尺寸", "APP 功能", "使用方式"],
    ),
    # 2026-09-09 新增。圖文選單有「適用對象」這顆按鈕，但全站沒有一則答案在回
    # 「這東西適合誰用」——最接近的 `plan_discovery` 講的是方案怎麼分，不是誰適合。
    # 內容全部取自既有回覆已經說過的事（家庭照護的三個關注點見 family_plan、
    # 機構的三個關注點見 institution_detail、物流四個對象見 logistics_module、
    # 「不是醫療診斷器材」見 product_features），不新增任何產品宣稱。
    "audience": (
        "尋易目前主要用在三種場景 👥\n\n"
        "・居家／家庭照護：失智防走失、日常位置查看、多人共同照護\n"
        "・長照／日照機構：多人照護、外出安全、設備管理\n"
        "・物流定位：車輛、貨物、載具／籠車與倉內設備\n\n"
        "它是位置照護的輔助工具，不能取代陪伴與緊急應變，也不是醫療診斷器材。\n"
        "請問您比較接近哪一種？",
        ["家庭照護使用", "長照／日照機構", "物流定位系統", "👩‍💼 聯絡客服"],
    ),
    "sales_reputation": (
        "這樣問很合理。目前詢問度不錯，大家最常關心長輩外出安全、失智防走失、App 查看位置，以及日照／機構導入；我不會亂報實際銷量，避免給您不準的數字。若您在評估適不適合，我可以先陪您看家庭照護、日照機構或物流定位哪一種比較貼近。",
        ["家庭照護使用", "日照照護模組", "物流定位系統"],
    ),
    "battery": (
        "鞋墊使用低功耗定位模組，實際續航會依設備版本、使用頻率與環境而不同；是否需充電也請以您手上的設備版本說明為準。您可以告訴我型號或購買版本，我再幫您對照。",
        ["規格尺寸", "聯絡客服人員"],
    ),
    "accuracy": (
        "定位會受手機、藍牙／網路、室內外環境與遮蔽物影響，因此不承諾每次都精準到固定公尺。尋易適合作為照護輔助與方向判斷，緊急情況仍要同步聯絡家人或相關單位。",
        ["APP 功能", "使用方式"],
    ),
    "water_resistance": (
        "鞋墊有防潑水設計，但為了讓系統更長久，建議避免浸泡或直接水洗。清潔時可用柔性棉布沾清潔劑擦拭，或採乾洗方式；若明顯進水或異常，請聯絡客服。",
        ["聯絡客服人員"],
    ),
    "tracker_vs_insole": (
        "可以這樣理解：定位器是負責定位的設備，定位鞋墊是把定位模組整合到日常鞋墊裡，讓長輩不必另外攜帶。實際配置會依您購買的版本與方案為準。",
        ["定位鞋墊", "定位器安裝", "APP 功能"],
    ),
    "vague_clarify": (
        "可以，我先幫您縮小範圍。您想了解定位鞋墊、Ultra Tag App、服務方案，還是安裝／使用方式呢？",
        ["定位鞋墊", "APP 功能", "了解方案", "安裝方式"],
    ),
    "plan_discovery": (
        "可以，我先幫您把方案方向分清楚，不會一開始就丟一大串表格。請問這次比較像家庭照護、長照／日照機構、物流定位，還是通路／代理合作？",
        ["家庭照護使用", "長照／日照機構", "物流定位系統", "通路／代理合作"],
    ),
    "family_plan": (
        "了解，家庭照護通常不是只買一個設備，而是想替家人多留一層安心。尋易可以先從位置查看與外出提醒開始評估；請問您最在意失智防走失、日常位置查看，還是多人共同照護？",
        ["失智防走失", "日常位置查看", "多人共同照護"],
    ),
    "company": (
        "我們是 UTTEC 有創科技，專注於智慧定位與安全照護技術，主力服務是「AI 智慧定位鞋墊｜尋易」，搭配 Ultra Tag App 協助家屬與照護機構掌握位置及設備狀態。\n"
        "官網：https://ultra-tag.com/home/",
        ["👟 產品特色", "📱 APP 下載", "💬 方案報價"],
    ),
    "service_scope": (
        "您好，尋易主要提供「定位鞋墊＋Ultra Tag App＋雲端照護」這一套服務，協助家屬、日照／長照機構查看位置、活動軌跡與設備狀態，也可延伸到物流或通路合作需求。\n\n"
        "您可以先選一個最接近的方向，我會接著用比較好懂的方式幫您整理。",
        ["👟 產品特色", "📱 APP 功能", "💬 方案報價", "👩‍💼 聯絡客服"],
    ),
    "product": (
        # 2026-11-04 團隊：加「🛒 立即購買」按鈕——點下去走 quote_family，
        # 直接看到單價 NT$3,960 與康澄國際購買連結。
        "當然可以！主角就是「AI 智慧定位鞋墊｜尋易」👟\n\n"
        "它將定位模組整合進日常鞋墊，搭配 Ultra Tag（尋易）App 與雲端照護系統，"
        "協助家屬及照護機構查看位置、活動紀錄與設備狀態。\n\n"
        "官網：https://ultra-tag.com/home/\n\n"
        "接下來想了解長照 3.0／補助購買方案、日照照護模組，還是物流定位系統呢？",
        ["🛒 立即購買", "長照3.0／補助購買", "日照照護模組", "物流定位系統"],
    ),
    "care_plan": (
        "可以，我先幫您抓購買方向。長照 3.0 或各地補助並非每位使用者都能免費取得，會依資格、地區與當期辦法認定。請問目前已有長照資格，還是想先了解自費方案？",
        ["已有長照資格", "尚未申請", "先了解自費方案"],
    ),
    "daycare_module": (
        "日照照護模組主要把多人照護、外出安全與設備管理放在同一個流程裡。"
        "照護人員可依現場需要查看位置、活動紀錄與設備狀態；團體外出時可留意長輩是否離開活動範圍，"
        "平時也能確認設備是否正常。您可以先看外出安全、設備管理，或多人照護怎麼安排。",
        ["外出安全", "設備管理", "多人共同照護"],
    ),
    "logistics_module": (
        "物流定位要看追蹤對象與場域，我先不亂套方案。請問主要想看車輛、貨物、載具／籠車，還是倉內設備？您可以直接回我一個方向；若方便再補大約數量與室內／戶外情境，我就能整理得更準。",
        ["車輛", "貨物", "載具／籠車", "倉內設備"],
    ),
    "spec": (
        # 2026-11-04 團隊：續航給具體數字（一雙約一年半），不要再寫「依版本確認」糊弄過去。
        "鞋墊尺寸為 S（22～24 cm）、M（24.5～26 cm）、L（26.5～28 cm）；本產品可自行剪裁。"
        "採透氣網布、PU 支撐層與 EVA 止滑緩衝結構，並使用低功耗 BLE 定位模組。"
        "續航一雙大約一年半 🔋\n\n您還想看 APP 功能或使用步驟嗎？",
        ["📱 APP 功能", "🧭 使用方式", "👩‍💼 聯絡客服"],
    ),
    "app": (
        "Ultra Tag（尋易）App 是照護端的小幫手 📱\n可查看定位資訊、活動軌跡、設備狀態，"
        "也能搭配雲端系統管理照護情境。\n\n"
        "請依手機系統選擇下載：\n"
        "iOS：\nhttps://apps.apple.com/tw/app/ultratag/id6758644179\n\n"
        "Android：\nhttps://play.google.com/store/search?q=ultratag&c=apps&hl=zh_TW",
        ["🧭 使用方式", "💬 方案報價", "👩‍💼 聯絡客服"],
    ),
    "app_download": (
        "Ultra Tag App 下載連結 📱\n"
        "請依手機系統選擇：\n\n"
        "iOS：\nhttps://apps.apple.com/tw/app/ultratag/id6758644179\n\n"
        "Android：\nhttps://play.google.com/store/search?q=ultratag&c=apps&hl=zh_TW",
        ["🧭 使用方式", "👩‍💼 聯絡客服"],
    ),
    "install_clarify": (
        "沒問題，我先幫您對準方向 😊\n若是在問安裝，最常見有三條：鞋墊怎麼放、定位器怎麼安裝、Ultra Tag App 下載；您回一個關鍵字我就接著帶。",
        ["鞋墊安裝", "定位器安裝", "APP 下載"],
    ),
    "tracker_install": (
        "定位器的安裝方式會依設備版本不同。我先不亂教，避免害您越弄越卡；您可以看一下定位器上的型號文字，或描述目前卡住哪一步，我再帶您往下處理。",
        ["APP 下載", "👩‍💼 聯絡客服"],
    ),
    "usage": (
        "啟用可以先記成 4 步驟 🧭\n1. 將鞋墊平整放入鞋內\n2. 安裝 Ultra Tag（尋易）App\n"
        "3. 開啟藍牙並綁定設備\n4. 完成設定後開始使用\n\n若卡在哪一步，直接告訴我畫面或狀況就好。",
        ["📱 APP 功能", "👩‍💼 聯絡客服"],
    ),
    "quote": (
        # 2026-11-04 團隊：先分流自己購買／機構導入兩條路——
        # 自己購買給明確的單價與購買連結；機構則請留資訊、有專人聯繫。
        "請問是自己購買，還是機構要導入呢？",
        ["自己購買", "機構導入"],
    ),
    "app_help": (
        "先別急，我陪您逐步排除 📱\n請先確認網路、藍牙與定位權限已開啟，再重新啟動 App。若仍無法連線，您可以回我手機系統、畫面訊息與卡住步驟，我會接著判斷。",
        ["iPhone", "Android", "聯絡客服人員"],
    ),
    "commerce": (
        "我們目前還沒接線上商城喔 📋\n"
        "你是在別處買的嗎？經銷商（像維康藥局）或網購平台都可以。\n"
        "留 LINE 或電話給我、我請客服聯絡你協助處理。",
        ["聯絡客服人員"],
    ),
    "order_lookup": (
        "可以，我先幫您整理訂單查詢。為了保護資料，我不會直接猜訂單狀態；請準備訂單編號，以及 Email 或電話其中一項，再由客服協助確認。",
        ["聯絡客服人員", "配送", "付款"],
    ),
    "troubleshoot": (
        "收到，我陪您一步步排查 😊\n請問是鞋墊、定位器，還是 Ultra Tag App 不能使用？再告訴我看到的燈號或錯誤訊息，我會帶您往下確認。",
        ["鞋墊", "定位器", "APP", "聯絡客服人員"],
    ),
    "image_notice": (
        "圖片收到囉 📷 不過目前我還不能辨識圖片內容。請用文字描述畫面、錯誤訊息或產品型號，我就能繼續協助。",
        [],
    ),
    "partner": (
        # 「可以幫你們代售嗎」問的是可不可以，所以第一句先答可以、並說出既有的合作型態，
        # 再問細節。原本開頭只有「很歡迎聊合作需求」＋反問，顧客不知道到底收不收。
        "可以，我們有在跟藥局與輔具通路、醫療及長照機構、區域代理合作 🤝\n"
        "進貨價、毛利與區域條件會由業務依實際情況談，我不先亂猜。請問您比較接近哪一種？"
        "告訴我單位名稱、服務地區與預估需求，我會幫您整理給業務。",
        ["藥局／輔具通路", "醫療／長照機構", "區域代理"],
    ),
    "product_en": (
        "XunYi is a positioning insole for the Ultra Tag app. Families and care teams can check location, activity history, and device status. It is not a medical device.",
        [],
    ),
    "product_ja": (
        "「尋易」は Ultra Tag アプリと連携する位置確認インソールです。ご家族や介護スタッフが位置、移動履歴、端末状態を確認できます。医療診断機器ではなく、見守りを補助する製品です。",
        [],
    ),
    "shoe_fit": (
        "多數可取出原鞋墊、內部平整且空間足夠的包鞋都能使用；高跟鞋、涼鞋或鞋內太窄可能不適合。您可以告訴我鞋型與腳長，我再幫您判斷。",
        [],
    ),
    "care_fit": (
        "理解您是在替家人多想一層安心。尋易適合用於失智長輩的日常位置照護，但無法取代陪伴與防走失安排。請問長輩平常會固定穿同一雙鞋嗎？",
        [],
    ),
    "care_limit": (
        "不能取代家人或照護人員喔。尋易是位置查詢與安全提醒的輔助工具，仍需要日常陪伴、風險評估與緊急處理安排。",
        [],
    ),
    "where_clarify": (
        "我來幫您對焦 😊 請問您是在找購買地點、鞋墊／定位器的位置，還是 App 裡的功能入口呢？",
        ["購買地點", "鞋墊／定位器", "APP 功能"],
    ),
    "family_wandering": (
        "若主要擔心失智家人外出走失，尋易可作為位置查詢與安全照護的輔助工具，但不能取代陪伴與緊急應變。請問家人平常會固定穿同一雙鞋嗎？",
        [],
    ),
    "family_outdoor_all": (
        "好，您想看的我一起說，不讓您重選。替家人照看外出安全時，尋易鞋墊搭配 Ultra Tag App 可協助查看位置、活動軌跡與提醒通知；家人也能一起照看。它是多一層安心，不是保證不走失。下面幾個方向都能接著看。",
        ["失智防走失", "日常位置查看", "家庭照護使用"],
    ),
    "family_quote_ready": (
        "家庭方案我幫您接著看，不用從頭說。實際報價會依使用人數和照護安排由專人確認，我不亂報一個數字；若您願意，選聯絡客服人員、留下電話或 Email 加一句需求就好。想先了解功能，我也可以陪您繼續看。",
        ["聯絡客服人員", "家庭照護使用", "失智防走失"],
    ),
    "wandering_emergency": (
        "先別慌，現在請同步做三件事：立刻查看 Ultra Tag App 最近位置、聯絡家人或現場人員分頭確認，若有立即危險或失聯持續擴大，請報警或聯絡緊急單位。找到後我也能協助整理定位鞋墊的預防走失方案。",
        ["APP 功能", "失智防走失"],
    ),
    "care_emergency_limit": (
        "尋易能協助查看位置與照護提醒，但不能保證救援或找到人。若有立即危險，請同步查看 App 最近位置、聯絡家人現場確認，並視情況報警或聯絡緊急單位。",
        ["APP 功能", "失智防走失"],
    ),
    "family_location": (
        "日常位置查看會搭配尋易定位鞋墊與 Ultra Tag App 使用。實際顯示與更新情況會受設備、網路及環境影響。請問主要是家人自己查看，還是多人共同照護？",
        ["多人共同照護", "APP 功能"],
    ),
    "family_shared": (
        "多人共同照護的重點是「誰能看、誰會收到提醒、誰來管理」。功能會依實際 App 與方案設定為準；請問大約會有幾位家人一起照看？",
        [],
    ),
    "activity_history": (
        "Ultra Tag App／雲端照護系統可依方案查看活動軌跡或位置紀錄；實際欄位、保存時間與更新頻率會依設備版本與服務方案確認。請問是家庭照護查看，還是機構管理需求？",
        ["家庭照護使用", "長照／日照機構"],
    ),
    "medical_device": (
        "尋易是定位與照護輔助產品，不是醫療診斷或治療設備。若要搭配其他醫療器材，"
        "請依醫師、院所或該器材原廠指引；您也可以告訴我設備名稱與使用情境，"
        "我先說明尋易產品本身的功能與使用限制。",
        ["產品特色", "APP 功能", "使用方式"],
    ),
    "care_eligible": (
        "了解，您目前已有長照資格。補助是否適用仍會依縣市、核定項目與當期辦法確認；若您已在評估購買，也可以留下電話或 Email 與需求。請問想先看定位鞋墊，還是方案報價？",
        ["定位鞋墊", "方案報價"],
    ),
    "care_not_applied": (
        "若您說的「4988補助」是指長照補助／長照四包錢，最直接的申請方式是用手機或市話撥打 1966 長照專線，也可聯絡所在地照管中心、住院期間找出院準備銜接長照小組，或使用地方政府線上申請。\n\n"
        "申請流程是：①提出申請；②照管專員到府評估；③與個案管理員擬定照顧計畫；④由長照特約單位提供服務。經評估為長照需要等級 2–8 級後，會依需求與核定額度使用四大給付：照顧及專業服務、交通接送、輔具及居家無障礙改善、喘息服務。實際額度與自付比例會依失能等級、福利身分及地方規定核定，不宜先保證固定金額。\n\n"
        "官方申請說明：https://1966.gov.tw/ltc/cp-6533-70777-207.html\n"
        "您目前是尚未申請，還是已經評估過長照等級？",
        ["申請流程", "補助包含哪些服務", "已有長照等級"],
    ),
    "daycare_outdoor": (
        "日照外出安全會先確認每位長輩攜帶的設備是否正常，再透過位置與活動紀錄協助掌握團體外出狀況。"
        "若長輩自行離開或行動狀況不同，照護人員可依提醒通知及最近位置盡快確認；這是照護輔助，"
        "不能取代現場點名、陪同與緊急應變。您可以接著看團體外出流程、提醒通知或設備管理。",
        ["設備管理", "日照照護模組"],
    ),
    "institution_service_ready": (
        "外出安全的幾個方向可以一起看：團體外出前先確認設備狀態，途中透過位置與活動紀錄掌握狀況，"
        "若長輩自行離開或出現提醒通知，再依最近位置與現場流程確認。這是照護輔助，不能取代點名與陪同。"
        "您可以接著看設備管理或完整的日照照護流程。",
        ["設備管理", "日照照護模組", "外出安全"],
    ),
    "daycare_devices": (
        "設備管理我先幫您抓兩個重點：大約幾個裝置、單一據點還是多據點。知道這兩件事後，後面才好評估管理畫面、權限與通知方式。",
        [],
    ),
    "daycare_records": (
        "照護紀錄能提供哪些欄位、保存多久及能否匯出，會依實際系統版本與方案確認。我先問一個就好：您最需要位置事件、活動紀錄，還是設備狀態？",
        [],
    ),
    "logistics_vehicle": (
        "車輛定位要先確認車種、數量、行駛區域與更新頻率需求，再評估適合的設備與通訊方式。請問是公司車、配送車，還是接駁車？",
        [],
    ),
    "logistics_goods": (
        "貨物追蹤會依貨物類型、數量、運送範圍與回收方式設計。請問主要是箱件、棧板，還是高價設備？",
        [],
    ),
    "logistics_carrier": (
        "載具或籠車定位需要確認材質、數量、室內外移動範圍與是否重複回收使用，再評估安裝位置及管理方式。",
        [],
    ),
    "logistics_assets": (
        "倉內設備追蹤會先看倉庫面積、樓層隔間、設備數量與希望找到的精度，再規劃定位基礎設施。請問要追蹤的是工具、推車還是其他設備？",
        [],
    ),
    "quote_family": (
        # 2026-11-04 團隊：自己購買直接給單價與購買連結，不再反問需求情境。
        "定位鞋墊一雙 NT$3,960。\n\n"
        "可至康澄國際官網直接購買：\n"
        "https://www.kcwear.co/products/ai-%E6%99%BA%E6%85%A7%E5%AE%9A%E4%BD%8D%E9%9E%8B%E5%A2%8A"
        "?cbs=K91SyiEyJQrC_TrossqVYT9VCBIOGCRZAfcF0MqX9x4ahvkd5IUPrS2NxHiuCp8Po3Fb0egR",
        ["📱 APP 功能", "🧭 使用方式", "👩‍💼 聯絡客服"],
    ),
    "quote_institution": (
        # 2026-11-04 團隊：機構導入直接請顧客留資訊，由專人聯繫；不再反問日照／長照／醫療。
        "機構導入會由專人依場域與人數評估。請留下聯絡資訊，客服上線後會盡快回覆您：\n\n"
        "① 電話或 Email（必填，擇一即可）\n"
        "② 需要協助的事項（必填）",
        ["聯絡客服人員"],
    ),
    "ios_help": (
        "iPhone 請先確認已開啟藍牙、定位權限與網路，再重新開啟 Ultra Tag App。若仍有問題，請用文字告訴我畫面訊息與卡住的步驟。",
        ["APP 下載", "聯絡客服人員"],
    ),
    "android_help": (
        "Android 請先確認藍牙、定位權限與網路已開啟，並允許 Ultra Tag App 執行必要權限。若仍有問題，請告訴我手機品牌、系統版本與畫面訊息。",
        ["APP 下載", "聯絡客服人員"],
    ),
    "payment": (
        "付款方式會依實際購買通路而不同。請告訴我是在門市、代理商或其他管道購買，我再協助確認應詢問的窗口。",
        ["聯絡客服人員"],
    ),
    "invoice": (
        "發票開立方式會依購買通路及交易資料而定。若要查詢或更正發票，請準備購買日期與通路，再由客服協助確認。",
        ["聯絡客服人員"],
    ),
    "shipping": (
        "配送時間與方式會依購買通路、庫存及收件地區而不同。若要查特定訂單，請透過客服留言提供聯絡方式與訂單需求。",
        ["聯絡客服人員"],
    ),
    # 團隊 2026-11-08 Wave 4：order_tracking / pregnancy_use 新 intent
    "order_tracking": (
        "您可以到會員中心查訂單與物流進度。若查無或超過預計到貨時間、請提供訂單編號給客服：\n"
        "・電話：02-2788-8022（週一至週五 09:00-18:00）\n"
        "・Email：service@example.com\n"
        "我們會協助向物流業者查詢。",
        ["聯絡客服人員"],
    ),
    "pregnancy_use": (
        "尋易鞋墊是藍牙低功率裝置、一般使用沒有特別禁忌；但個別狀況如果不放心、建議先諮詢醫師。產品本身是定位鞋墊與 Ultra Tag App，不會接觸皮膚、也不會發送高功率訊號。",
        ["聯絡客服人員", "APP 功能"],
    ),
    "return_policy": (
        "退貨條件會依購買通路、商品狀態與交易規定確認；已剪裁商品可能影響退換。請先保留商品、包裝與購買憑證，再聯絡客服確認。",
        ["聯絡客服人員"],
    ),
    "troubleshoot_insole": (
        "鞋墊若無法使用，請先停止剪裁或拆解，並用文字告訴我是否已放入鞋內、是否完成 App 綁定，以及目前看到的異常狀況。",
        ["使用方式", "聯絡客服人員"],
    ),
    "troubleshoot_tracker": (
        "定位器異常時，請先確認設備型號、燈號、App 是否顯示已連線，以及最後正常使用時間；請把這些資訊用文字告訴我。",
        ["APP 功能", "聯絡客服人員"],
    ),
    "partner_retail": (
        "藥局或輔具通路合作，會先了解服務地區、現有客群、預估數量與希望的合作方式。請留下需求後，由合作窗口確認代售與支援內容。",
        ["聯絡客服人員"],
    ),
    # 2026-11-11 團隊：維康藥局 10 間實體販售（doc #1535 已入庫、含地址電話）、顧客問實體通路要給門市清單。
    # 無縣市先反問，有縣市後 bot 走 RAG 會自動列對應門市（線上實測「我在台北」已可正確答 7 間）。
    "offline_store_lookup": (
        "UT 智慧定位鞋墊在維康藥局體系有 10 間實體販售門市（多在雙北、鄰近醫院），"
        "顧客可到現場試用、諮詢、購買。請問您在哪個縣市呢？我依您的位置給您最近的幾間 🏪",
        ["台北市", "新北市", "其他縣市", "我要全部門市"],
    ),
    "partner_institution": (
        "收到，這比較像醫療／長照機構合作。這類通常會看場域、服務人數與外出照護流程；如果已有導入或報價意願，可以直接留下電話或 Email 與需求，我會先幫您整理好再給專人。",
        ["外出安全", "設備管理", "聯絡客服人員"],
    ),
    "purchase_location": (
        # 2026-11-04 團隊：購買直接導向康澄國際官網，不再反問縣市再轉交。
        "購買請至康澄國際官網：\n"
        "https://www.kcwear.co/products/ai-%E6%99%BA%E6%85%A7%E5%AE%9A%E4%BD%8D%E9%9E%8B%E5%A2%8A"
        "?cbs=K91SyiEyJQrC_TrossqVYT9VCBIOGCRZAfcF0MqX9x4ahvkd5IUPrS2NxHiuCp8Po3Fb0egR",
        ["📱 APP 功能", "🧭 使用方式", "👩‍💼 聯絡客服"],
    ),
    "product_location": (
        "若您是在問產品放置位置：鞋墊需平整放入合適的包鞋內；定位器安裝則依設備型號與使用場域而定。回「鞋墊」或「定位器」，我就沿著那條路帶您看。",
        ["鞋墊安裝", "定位器安裝"],
    ),
    # 團隊 2026-11-07 Wave 1：7 新 intent 罐頭（文案採自然口吻、再由 reply_rewriter 潤到「100% 像人話」）。
    # 保守事實紅線：不編保固期數字、不編資料保留天數、不編補助金額——都導客服或官方政策頁。
    "warranty": (
        "保固這樣算 📋\n\n"
        "鞋墊（有定位功能的電子款）\n"
        "・開封啟動後：1 年半\n"
        "・還沒開封啟動:3 年(從出廠起算)\n\n"
        "其他商品:全部 1 年半\n\n"
        "🔧 壞了怎麼辦：\n"
        "1. 先找你當初買的地方(經銷商或原店家)\n"
        "2. 記得帶原始購買的保證卡\n"
        "3. 不方便就留 LINE / 電話給我、我請客服聯絡你\n"
        "4. 也可以直接寄回總公司、我們幫你查保固時效\n\n"
        "・客服電話:02-2788-8022\n"
        "・Email:service@example.com",
        ["聯絡客服人員"],
    ),
    "privacy_data_safety": (
        "掃碼就能立刻用、我們不要你填任何個資 ✅\n"
        "鞋墊的位置資料只用在尋易服務、不會賣、不會給第三方。\n"
        "想停用或刪資料跟客服說一聲就好。\n"
        "完整政策：https://ultra-tag.com/privacy-policy/",
        ["聯絡客服人員"],
    ),
    "battery_lifespan": (
        "鞋墊的電池模組能用多久、會看使用頻率跟環境、不會每個人都一樣。"
        "如果發現電池不能充了或續航明顯下降，別煩惱——聯絡客服就可以安排檢修或更換：\n"
        "・電話：02-2788-8022\n"
        "不用擔心之後沒地方修。",
        ["聯絡客服人員"],
    ),
    "cleaning": (
        "鞋墊有防潑水設計、但不建議直接水洗或泡水，也不要放烘衣機或曬高溫。"
        "想清潔的話，用柔性棉布沾一點清潔劑擦一擦就好、或是拿去乾洗店乾洗。"
        "如果不小心進水或發現異常，聯絡客服檢查一下。",
        ["聯絡客服人員"],
    ),
    "monthly_fee": (
        "不用月費、也不用綁約——定位鞋墊一次購買就好，Ultra Tag App 下載跟使用都是免費的。"
        "如果您走的是長照 3.0 的租賃補助方案，那部分有政府規定的租金，不是我們額外收的月費。",
        ["家庭照護使用", "長照／日照機構"],
    ),
    "trust_proof": (
        "完全理解您會這樣問。UT 定位鞋墊通過 NCC 認證、也有多家日照中心實際導入；"
        "網路上有實際使用的影片可以參考：\n"
        "・https://www.youtube.com/shorts/6JxaBLjhndk\n"
        "・https://www.youtube.com/watch?v=2VWVc8PKBBg\n"
        "想跟客服詳細聊使用案例，也可以安排電話或 Email 進一步說明。",
        ["家庭照護使用", "聯絡客服人員"],
    ),
    "trial_refund": (
        "我們沒有一般意義的「試用期」，但康澄國際官網賣的產品有猶豫期——"
        "未拆封的產品在 7 天內可以退；一旦撕開封膜就視為已使用、沒辦法退了。"
        "如果您還在評估，建議先告訴我您擔心的點，我幫您釐清清楚再決定。",
        ["聯絡客服人員"],
    ),
    # 團隊 2026-11-12：海外販售口徑統一
    "overseas_sales": (
        "🌏 我們現在這些地方有賣:\n"
        "・台灣\n"
        "・香港\n"
        "・新加坡\n\n"
        "其他國家的話:\n"
        "・由總公司直接供貨\n"
        "・或部分網購平台推廣中\n\n"
        "想在其他國家買、留 LINE / 電話給我、我請客服聯絡你。\n\n"
        "未來會不會開新國家?要看有沒有適合的通路商接洽。",
        ["聯絡客服人員"],
    ),
    # 團隊 2026-11-12:長照 3.0 補助、1966 專線、維康藥局
    "long_term_care": (
        "🏥 長照這樣安排:\n\n"
        "【政府補助】\n"
        "長照 3.0 有一個補助專案(3 年 6 萬)\n"
        "細節打 1966 長照專線、免費諮詢專員\n\n"
        "【輔具清單】\n"
        "我們的鞋墊有進輔具專區、不過是「賣斷」、不是出租喔\n\n"
        "【大量批發 / 機構團購】\n"
        "留 LINE / 電話給我、我請客服聯絡你 📋\n\n"
        "【家庭照顧者】\n"
        "推薦兩條路:\n"
        "1. 打 1966 長照專線(免費、專員評估)\n"
        "2. 線上購物平台直接買\n\n"
        "【實體通路】\n"
        "目前可公開的:維康藥局",
        ["聯絡客服人員"],
    ),
    # 團隊 2026-11-12:商品非食物、老人小孩孕婦都可使用
    "product_universal_safety": (
        "可以用喔 ✅\n"
        "我們商品不是食物、本身很安全\n"
        "長者、小孩、孕婦都可以使用。",
        [],
    ),
    # 團隊 2026-11-20 override:加入新設備找不到按鈕
    # source: UltraTag APP 操作說明書 v4 §2.1 掃描連線
    # 有文本一定要用視覺 TAG (1️⃣2️⃣3️⃣4️⃣ + emoji 分區)
    "add_device_howto": (
        "📱 加入新設備這樣找\n\n"
        "1️⃣ 登入 APP 後進入「裝置」頁\n"
        "2️⃣ 右上角有一個「➕」按鈕\n"
        "   (有些版本在底部中央)\n"
        "3️⃣ 點「➕」→ 把鏡頭對準 UltraTag 上的 QR Code\n"
        "4️⃣ 系統自動識別、完成配對 ✅\n\n"
        "📦 找不到 QR Code?\n"
        "點掃描畫面底部「找不到 QR Code? 手動輸入」\n"
        "→ 填裝置背面的 MAC Address → 按「確定」\n\n"
        "🙋 還是卡住?\n"
        "留 LINE / 電話給我、我請客服陪你一起操作。",
        ["聯絡客服人員"],
    ),
    # 團隊 2026-11-20 override:未來產品預告
    "pet_tracker": (
        "🐕 寵物定位器還在開發中喔\n"
        "下一季度應該有機會上市、到時會第一時間公告。\n"
        "想收到通知的話、留 LINE 給我、上市我請客服聯絡你。",
        ["聯絡客服人員"],
    ),
    "kids_tracker": (
        "👶 小朋友定位器也在開發中喔\n"
        "會設計成「快速鞋扣」、好穿好脫、使用立即體驗。\n"
        "想收到上市通知、留 LINE 給我、客服會跟你聯絡。",
        ["聯絡客服人員"],
    ),
}


VOICE_LIKE_VARIANTS = {
    "product": (
        "當然可以！主角就是「AI 智慧定位鞋墊｜尋易」👟\n\n"
        "它把定位模組整合進日常鞋墊，搭配 Ultra Tag（尋易）App 與雲端照護系統，協助家屬及照護機構查看位置、活動紀錄與設備狀態。\n\n"
        "官網：https://ultra-tag.com/home/\n\n"
        "接下來想了解長照 3.0／補助購買方案、日照照護模組，還是物流定位系統呢？",
        "好，我先用白話介紹。尋易的核心是「AI 智慧定位鞋墊」：把定位功能放進日常鞋墊裡，再搭配 Ultra Tag App，讓家屬或照護單位多一層位置照護與設備狀態提醒。\n\n"
        "官網：https://ultra-tag.com/home/\n\n"
        "家庭照護、日照模組與物流定位是三條不同路線；可以直接回我最接近的那一條，我就接著往下帶。",
        "可以，我先幫您抓重點。尋易是 AI 智慧定位鞋墊，搭配 Ultra Tag App 使用，可協助查看位置、活動紀錄與設備狀態，適合家屬照護與機構管理做輔助。\n\n"
        "官網：https://ultra-tag.com/home/\n\n"
        "我先問一個就好：您比較想看長照補助、日照導入，還是物流定位？",
    ),
    "family_plan": (
        "了解，是家庭照護使用。這通常是想替家人多一層安心。請問您最在意的是失智防走失、日常位置查看，還是多人共同照護？",
        "好，我先幫您接住這個方向。家庭照護最常見是擔心走失、想看日常位置，或希望幾位家人一起照看。請問您現在最在意哪一件？",
        "我懂，家庭照護通常不是只看功能，而是替家人多一層安心。請問目前比較像失智防走失、日常位置查看，還是多人共同照護？",
    ),
    "family_outdoor_all": (
        "有，我把家人的外出安全一起整理給您：平常可看位置與活動軌跡，外出時留意提醒通知，家人也能一起照看。尋易是協助早一點知道狀況，不是保證不走失；您想看的幾個方向，下面都能直接點。",
        "好，外出安全這幾件事我一起接住，不再請您挑一次。鞋墊搭配 Ultra Tag App 可協助家人看位置、活動紀錄與提醒；若長輩真的失聯，仍要同步找人與求助。下面我把各個細節留給您接著看。",
        "我懂，替家人擔心外出安全，通常不會只想看單一功能。位置查看、活動軌跡和提醒通知我先一起說；這是照護輔助，不代替陪伴與緊急安排。想看哪個細節，直接按下面就好。",
    ),
    "family_quote_ready": (
        "您問家庭方案，我記得前面是在看家人的外出安全。報價要依使用人數和照護方式確認，我不想亂說；若想由專人接續，選聯絡客服、留電話或 Email 加需求就好。還想先看功能，我也接著陪您。",
        "家庭使用的報價我可以幫您接上，不讓您重講一遍。實際價格由客服依人數與照護安排確認；選聯絡客服、留電話或 Email 加一句需求即可。若您想先弄懂怎麼照看家人，我先說也可以。",
        "您是在替家人評估家庭方案，我先把外出安全這個需求記下。報價不能不看使用情境就亂報；若願意交給專人，選聯絡客服、留下電話或 Email 與需求就好。還有疑問，我先陪您問完。",
    ),
    "care_fit": (
        "理解您是在替家人多想一層安心。尋易適合用於失智長輩的日常位置照護，但無法取代陪伴與防走失安排。請問長輩平常會固定穿同一雙鞋嗎？",
        "我懂，會問這題通常是想替長輩多準備一道安心的安全網。尋易可作為日常位置照護輔助，但不能取代陪伴。請問長輩平常會固定穿同一雙鞋嗎？",
        "可以，我先幫您判斷適不適合，也讓您安心一點。若長輩願意固定穿鞋，定位鞋墊會比較有機會發揮照護輔助效果；如果常換鞋或脫鞋，就要一起評估其他安排。請問長輩平常會固定穿鞋嗎？",
    ),
    "family_wandering": (
        "若主要擔心失智家人外出走失，尋易可作為位置查詢與安全照護的輔助工具，但不能取代陪伴與緊急應變。請問家人平常會固定穿同一雙鞋嗎？",
        "我懂，家人走失風險會讓人很不安心。尋易可以協助日常位置查看與照護提醒，但緊急時仍要同步聯絡家人或相關單位。請問家人平常會固定穿同一雙鞋嗎？",
        "可以，我先從照護情境幫您看。若是擔心失智家人外出，定位鞋墊比較適合固定穿鞋的生活習慣；它是輔助工具，不是保證找人的設備。請問長輩平常鞋子固定嗎？",
    ),
    "care_plan": (
        "可以，我先幫您抓購買方向。長照 3.0 或各地補助並非每位使用者都能免費取得，會依資格、地區與當期辦法認定。請問目前已有長照資格，還是想先了解自費方案？",
        "好，補助這段我幫您說清楚一點。長照 3.0 或地方補助會看資格、地區與當期辦法，並非每位使用者都能免費取得。請問您現在是已有長照資格，還是先想看自費/導入方向？",
        "了解，您是在看購買與補助方向。長照 3.0 這類補助並非每位使用者都能免費取得，會依資格與縣市辦法確認。請問目前已有長照資格嗎？",
    ),
    "daycare_module": (
        "日照照護模組把多人照護、外出安全與設備管理放在同一個流程裡。照護人員可依現場需要查看位置、活動紀錄與設備狀態；您可以先看外出安全、設備管理，或多人照護怎麼安排。",
        "日照情境通常同時關心多人照護、外出安全與設備狀態。團體外出時，系統可協助查看位置、活動紀錄及設備狀態，讓照護人員較快發現需要確認的情況；接下來可先看外出流程或設備管理。",
        "日照模組不是只有單一定位功能，而是把位置查看、活動紀錄與設備狀態放進照護流程。團體外出與長輩自行離開是常見重點；您想先了解外出安全、多人照護，還是設備管理？",
    ),
    "institution_detail": (
        "日照／長照導入通常會一起看多人照護、外出安全與設備管理。系統可協助查看位置、活動紀錄及設備狀態；您可以先從外出流程、設備管理或照護人數開始了解。",
        "日照／長照場域會先盤點照護人數、團體外出流程與設備管理方式，再把位置查看、活動紀錄和提醒通知放進日常照護。您想先看外出安全還是設備管理？",
        "機構導入不只是一個定位功能，還要確認誰查看、何時收到提醒，以及設備如何管理。外出安全、多人照護和設備狀態都能分開說明；您想先看哪一項？",
    ),
    "institution_service_ready": (
        "您前面關心的外出安全可以一起看：團體外出前確認設備，途中查看位置與活動紀錄，遇到自行離開或提醒通知時再依現場流程確認。接下來可看設備管理或日照照護流程。",
        "外出安全包含團體外出、自行離開與提醒通知。系統提供位置、活動紀錄和設備狀態作為照護輔助，現場仍要點名與陪同；您可以接著比較設備管理或多人照護。",
        "外出安全可把團體外出、長輩自行離開與提醒通知放在同一套照護流程裡理解。先確認設備狀態，再看位置與活動紀錄；若出現提醒，依最近位置和現場分工處理。",
    ),
    "quote": (
        "請問是自己購買，還是機構要導入呢？",
        "方便先確認一下：是自己購買還是機構要導入？我依這個分支往下。",
        "請問您是自己購買，還是機構要導入呢？",
    ),
    "quote_institution": (
        # 三版都含「電話或 Email」「必填」「專人」三個關鍵詞，顧客拿到哪一版都知道該填什麼。
        "機構導入由專人聯繫。請留下 ① 電話或 Email（必填，擇一即可）② 需要協助的事項（必填），客服上線後會盡快回覆您。",
        "機構導入會由專人跟進。請留下 ① 電話或 Email（必填，擇一即可）② 需要協助的事項（必填），客服上線後會盡快回覆。",
        "機構導入請留下 ① 電話或 Email（必填，擇一即可）② 需要協助的事項（必填），有專人會接著聯繫。",
    ),
    "care_professional": (
        "了解，您是照護專業人員，我先用導入角度協助。請問現在最想改善的是個案外出安全、多人管理，還是照護紀錄銜接？",
        "好，我用照護專業的角度幫您整理。這類導入通常會看外出安全、多人管理和紀錄銜接。請問您現在最想先改善哪一項？",
        "收到，您比較像是在評估個案或機構導入。先不問一堆，我只確認一個重點：請問目前最痛的是外出安全、多人管理，還是照護紀錄？",
    ),
}

_VOICE_LIKE_CYCLES = {kind: itertools.cycle(texts) for kind, texts in VOICE_LIKE_VARIANTS.items()}


# 這份選單的答案（REPLIES）是 UT／尋易的內容——連「電池」「防水」「規格」這種
# 字面上沒提品牌的題目，講的也是 UT 的鞋墊。
#
# 2026-09-11 實測：tenant=default 與 60b-news 問「產品介紹」「核心特色」，回的是
# 「AI 智慧定位鞋墊｜尋易／Ultra Tag」。原因是網頁與 LINE 兩個入口對**所有品牌**
# 都跑同一份比對，只有 fit-notes 有覆寫、而且只覆寫一部分題目（Codex 異質討論指出
# 沒覆寫的題目一樣會落回 UT）。
#
# 規則（`serves`）：
#   選單的主人（MENU_OWNER_SLUGS）      全部照舊
#   其他品牌、這一題有自己的覆寫       用覆寫
#   其他品牌、轉真人類題目             照樣轉真人，但文字換成不提任何品牌的版本
#   其他品牌、其餘題目                 不走選單捷徑，交給這個品牌自己的知識庫與模型
# 「誰是主人」的唯一來源在 brand_profiles（MENU_OWNER_SLUGS／speaks_as_owner）。

_NEUTRAL_HANDOFF_REPLIES: dict[str, tuple[str, list[str]]] = {
    "medical_device": (
        "這項產品若涉及醫療器材、療效或特殊搭配，應以醫師、院所或相關原廠指引為準。"
        "我可以先說明公開功能與使用限制，但不會代替醫療或法規判定。",
        [],
    ),
}


def _owns_menu(tenant) -> bool:
    return speaks_as_owner(tenant)


def serves(kind: str | None, tenant=None) -> bool:
    """這個品牌能不能用這一題的選單捷徑。"""
    if not kind:
        return False
    if _owns_menu(tenant) or reply_override(kind, tenant):
        return True
    return kind in HANDOFF_MENU_KINDS


def detect_for(tenant, text: str, history: list[dict] | None = None) -> str | None:
    """`detect_contextual` → `detect`，再過一次 `serves`。網頁與 LINE 兩個入口都用這一支，
    不要各自組合——兩處各自維護的判斷一定會分岔。"""
    kind = (detect_contextual(text, history) if history is not None else None) or detect(text)
    # 泛用短句路由只知道「外出安全＋都有」，不知道是替家人還是機構。
    # 只在顧客自己曾表明家庭照護時，於 LINE/web 共用出口改成家庭答覆；
    # 我方範例提到日照，不能替顧客升格成機構需求。
    if history is not None and _owns_menu(tenant):
        state = derive_conversation_state(text, history)
        if state.role_guess == "family":
            value = _plain(text)
            if (kind == "institution_service_ready"
                    and re.fullmatch(r"都有|都要|都需要|都可以|都看|都想看|全部|全部都要|全部都想了解|兩個都要|三個都要|全都要", value)):
                kind = "family_outdoor_all"
            elif (kind in {"institution_service_ready", "quote", "plan_discovery"}
                  and re.fullmatch(r"方案|報價|想報價|方案報價", value)):
                kind = "family_quote_ready"
    return kind if serves(kind, tenant) else None


def response(kind: str, tenant=None) -> tuple[str, list[str]] | None:
    """這一題給這個品牌的答案。這個品牌不該用的題目回 None——**不偷偷回 UT 的內容**。"""
    override = reply_override(kind, tenant)
    if override:
        return override
    if not _owns_menu(tenant):
        if kind in _NEUTRAL_HANDOFF_REPLIES:
            return _NEUTRAL_HANDOFF_REPLIES[kind]
        if kind in HANDOFF_MENU_KINDS:
            return REPLIES[kind]
        return None
    text, options = REPLIES[kind]
    if kind in _VOICE_LIKE_CYCLES:
        text = next(_VOICE_LIKE_CYCLES[kind])
    if kind in BOT_FIRST_INTENTS:
        options = [
            option for option in options
            if not any(term in option for term in ("客服", "聯絡", "專人"))
        ]
    return text, options
