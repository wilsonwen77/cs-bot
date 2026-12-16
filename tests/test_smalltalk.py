"""寒暄層判定測試。

這份測試的重點**不是**「寒暄有沒有被認出來」，而是
**「真問題有沒有被誤判成寒暄」**——後者才會出事。

2026-08-04 的實例：`_ABOUT_BOT` 裡放了裸的「怎麼用」，
結果客戶問「晚霜要怎麼用」被回了機器人自我介紹。
「產品怎麼用」是客服最核心的問題類型，被吃掉等於客服廢掉一半。

所以下面 MUST_PASS_THROUGH（必須放行）那一組，比 SMALLTALK 那組重要得多。

執行：.venv/Scripts/python.exe tests/test_smalltalk.py
"""
from __future__ import annotations

import pathlib
import re
import sys
import unittest

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # 找得到 venv_guard

# 直接執行不會載入 conftest.py，用錯直譯器的攔截沒機會跑（理由見 venv_guard）。
import venv_guard  # noqa: E402

venv_guard.refuse_foreign_interpreter()

if __name__ != "__main__":
    raise unittest.SkipTest("legacy executable smoke; run directly as tests/test_smalltalk.py")

from app import smalltalk  # noqa: E402

# 這些應該被判定為寒暄（回固定話術，不呼叫 LLM、不轉真人）
SMALLTALK = [
    ("你好", "greeting"), ("嗨", "greeting"), ("哈囉", "greeting"),
    ("在嗎", "greeting"), ("有人在嗎", "greeting"),
    ("哈囉哈囉你在線上嗎", "greeting"), ("哈囉你在線上嗎", "greeting"),
    ("有人在線嗎", "greeting"), ("客服還在嗎", "greeting"),
    ("你好請問有人在嗎？", "greeting"), ("您好，請問有人在嗎", "greeting"),
    ("哈囉 有人在嗎", "greeting"), ("請問在嗎？", "greeting"),
    ("hi", "greeting"), ("Hello!", "greeting"), ("hey", "greeting"),
    ("ＨＩ", "greeting"), ("Ｈｅｌｌｏ！", "greeting"),
    ("謝謝", "thanks"), ("感謝", "thanks"), ("thanks", "thanks"),
    ("好的", "thanks"), ("了解", "thanks"),
    ("你是誰", "about_bot"), ("你叫什麼名字", "about_bot"),
    ("你叫啥名字？", "about_bot"), ("你是機器人嗎", "about_bot"),
    ("你能做什麼", "about_bot"), ("請問你可以運作嗎？", "about_bot"),
    ("who are you", "about_bot"), ("are you a bot?", "about_bot"),
    ("what can you do", "about_bot"),
    ("請問你有睡覺嗎？", "sleep"), ("今天想睡覺嗎？", "sleep"),
    ("我要睡覺", "sleep"), ("我想睡覺", "sleep"), ("你想睡？", "sleep"),
    ("你有睡飽嗎", "sleep"),
    ("你有吃飯嗎", "meal"), ("你吃了嗎", "meal"), ("你偶吃飯嗎？", "meal"),
    ("主中文吃飯了", "meal"), ("你今天早上吃什麼", "meal"), ("早餐吃什麼", "meal"), ("你想出去玩嗎？", "outing"),
    ("你今天心情好嗎", "mood"), ("你好可愛", "compliment"),
    ("晚點聊", "goodbye"),
    ("我好無聊", "bored"), ("我想聊天", "bored"), ("今天好累", "tired"), ("我今天好累", "tired"), ("我很累想要睡覺了", "tired"),
    ("我肚子餓", "hungry"),
    ("晚餐吃什麼", "hungry"), ("講一個笑話", "joke"),
    ("你會唱歌嗎", "sing"), ("今天天氣如何", "weather"), ("今天天氣", "weather"),
    ("現在幾點", "time"), ("週末要幹嘛", "weekend"),
    ("可以當我朋友嗎", "friend"), ("請問你記得我嗎？", "remember_me"), ("你喜歡我嗎", "love"),
    ("建議想法", "advice"), ("給我一些建議", "advice"),
    ("為你不知道？", "dissatisfied"), ("你為什麼不知道", "dissatisfied"),
    ("請問你何時有空？", "availability"), ("你什麼時候有空", "availability"),
    ("你現在有空嗎", "availability"), ("你忙嗎", "availability"),
    ("現在方便聊聊嗎", "availability"), ("方便聊一下嗎", "availability"),
    ("看來我選擇不多", "limited_choice"), ("不知道怎麼選", "limited_choice"),
    ("你要我說些什麼", "what_to_say"), ("你要我說什麼", "what_to_say"),
    ("我可以問什麼", "what_to_say"),
    ("你怎麼一直都不確定呢", "too_uncertain"), ("你怎麼一直不確定呢", "too_uncertain"), ("你到底懂不懂", "too_uncertain"),
    ("貓咪會不會偷偷開會", "cat_meeting"), ("如果貓咪會說話", "cat_meeting"),
    ("你喝咖啡嗎", "coffee"), ("我想喝咖啡", "coffee"),
    ("人生的意義是什麼", "life_meaning"), ("今天適合發呆嗎", "life_meaning"),
    ("幫我選樂透", "lottery"), ("今天會中獎嗎", "lottery"),
    ("我想耍廢", "lazy"), ("今天只想躺平", "lazy"),
    ("老闆又來了", "boss"), ("上班好難", "boss"),
    ("半夜醒來", "midnight"), ("凌晨睡不著", "midnight"),
    ("你在思考嗎", "robot_thinking"), ("你現在在做什麼", "robot_thinking"),
]

# 🔴 這些**絕對不可以**被寒暄層攔截——它們是真正的客服問題。
# 任何一題被吃掉，就代表客戶問了核心問題卻拿到罐頭自我介紹。
MUST_PASS_THROUGH = [
    "晚霜要怎麼用",            # 2026-08-04 實際踩到的那題
    "這個怎麼用",
    "洗髮精怎麼用",
    "益生菌怎麼吃",
    "面膜多久敷一次",
    "怎麼退貨",
    "運費多少",
    "你們有實體店面嗎",
    "你們的產品有做動物實驗嗎",
    "你好，請問運費多少",       # 寒暄開頭但夾帶真問題
    "你好請問有人在嗎，鞋墊怎麼安裝",
    "您好，請問有人在嗎？我要查訂單",
    "謝謝，那保固多久",         # 道謝開頭但夾帶真問題
    "我要退款",                 # 高風險，必須走高風險閘門
    "Sève 洗髮精有什麼功效",
    "你們最貴的產品多少錢",
    "隨便推薦我一個好用的",     # 應走引導式推薦，不是寒暄
    "how do I return an item?",
    "what is NoctiRenew?",
    "測試一下這個乳霜好不好用",  # 含「測試」但明顯是產品問題
    "你們公司員工會睡覺嗎",
    "這個商品適合出去玩用嗎",
    "謝謝，請介紹一下公司",
    "客服人員何時有空",
    "醫師什麼時候有空",
    "你們何時有空安裝",
    "請問明天下午方便預約嗎",
    "不知道怎麼選日照方案",
    "我可以問什麼補助",
    "你要我說什麼才能知道鞋墊尺寸",
    "你怎麼一直不確定我的訂單狀態",
]

passed = failed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✅ {name}")
    else:
        failed += 1
        print(f"  ❌ {name} {detail}")


print("\n【寒暄應被認出】")
for text, expect in SMALLTALK:
    got = smalltalk.detect(text)
    check(f"「{text}」→ {expect}", got == expect, f"(實際 {got})")

print("\n【🔴 真問題必須放行——這組比上面重要】")
for text in MUST_PASS_THROUGH:
    got = smalltalk.detect(text)
    check(f"「{text}」不被攔截", got is None, f"(被誤判成 {got})")

print("\n【回覆內容】")
for kind in ("greeting", "thanks", "about_bot", "sleep", "meal", "outing",
             "mood", "compliment", "goodbye", "bored", "tired", "hungry",
             "joke", "sing", "weather", "time", "weekend", "friend", "love", "advice",
             "dissatisfied", "continue_chat", "availability", "cat_meeting", "coffee",
             "life_meaning", "lottery", "lazy", "boss", "midnight", "robot_thinking",
             "limited_choice", "what_to_say", "too_uncertain"):
    for lang in ("zh-TW", "en"):
        text = smalltalk.reply_text(kind, lang)
        check(f"{kind}/{lang} 有回覆且不超過 150 字", bool(text) and len(text) <= 150)
        if lang == "zh-TW":
            forbidden = ("请", "为", "这", "会", "联", "资", "讯", "里", "后")
            check(f"{kind}/{lang} 不含常見簡體字", not any(c in text for c in forbidden), text)

print("\n【高頻情境回覆池】")
emoji_re = re.compile("[\U0001F1E6-\U0001F1FF\U0001F300-\U0001FAFF\u2600-\u27BF]")
check("至少 20 種高頻情境有變化池", len(smalltalk.ZH_SCENARIO_VARIANTS) >= 20)
for kind, variants in smalltalk.ZH_SCENARIO_VARIANTS.items():
    check(f"{kind} 至少 20 組且內容唯一", len(variants) >= 20 and len(variants) == len(set(variants)))
    check(f"{kind} 全池符合 150 字、單一表情與繁中限制", all(
        len(text) <= 150
        and len(emoji_re.findall(text)) <= 1
        and not any(char in text for char in ("请", "为", "这", "会", "联", "资", "讯", "里", "后"))
        for text in variants
    ))
    consecutive = [smalltalk.reply_text(kind, "zh-TW") for _ in range(len(variants) + 2)]
    check(f"{kind} 相鄰回答不重複", all(a != b for a, b in zip(consecutive, consecutive[1:])))
    first_sentences = [text.split("。", 1)[0] for text in variants[:5]]
    trailing_sentences = [text.split("。", 1)[1] for text in variants[:5]]
    check(f"{kind} 前五組主句與承接都混搭", len(set(first_sentences)) == 5 and len(set(trailing_sentences)) == 4)

print("\n【截圖問題回歸測試】")
uncertain_terms = (
    "抓您的語氣", "抓您的语气", "再多說一點", "再補半句", "腦中第一個想到", "一直不確定",
    "標準問法", "罐頭答案", "對到尋易服務", "猜系統想聽什麼", "客服模式", "陪聊模式",
)
for text, expect in (
    ("看來我選擇不多", "limited_choice"),
    ("你要我說些什麼", "what_to_say"),
    ("我很累想要睡覺了", "tired"),
    ("你怎麼一直都不確定呢", "too_uncertain"),
):
    got = smalltalk.detect(text)
    reply = smalltalk.reply_text(got or "", "zh-TW") if got else ""
    check(f"「{text}」命中 {expect}", got == expect, f"(實際 {got})")
    check(f"「{text}」回覆不再不確定", bool(reply) and not any(term in reply for term in uncertain_terms), reply)

print("\n" + "=" * 60)
print(f"寒暄層測試結果：{passed} 通過，{failed} 失敗")
if failed:
    print("⛔ 有真問題被寒暄層吃掉，或寒暄判定失效。")
print("=" * 60)
sys.exit(1 if failed else 0)
