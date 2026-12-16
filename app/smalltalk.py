"""寒暄與「關於機器人自己」的問題。

存在理由（2026-08-04 團隊 實際使用時發現）：
    客戶第一句話常常是「你好」「在嗎」「你可以運作嗎」。
    這些不是知識庫問題，檢索當然撈不到 → 轉真人。
    技術上正確，體驗上是災難：客服人員會被一堆「哈囉」淹沒，
    而這類訊息在真實客服裡佔比很高，通常還是對話的第一句。

設計取捨：
  - **不呼叫 LLM**。寒暄的答案是固定的，讓模型自由發揮只會增加成本與亂講的機會。
  - **只匹配「純寒暄」**。訊息一旦夾帶實質內容（「你好，請問運費多少」），
    就交給正常流程走檢索——寧可漏接寒暄，也不能吃掉真問題。
  - 回覆要**順帶說明自己能做什麼**，把客戶導向可回答的範圍，
    這比單純回一句「你好」有用得多。
  - 排在高風險與「我要找真人」兩道閘**之後**，那兩個優先權更高。
"""
from __future__ import annotations

import itertools
import re
import unicodedata

from .adaptive_phrases import detect_alias
from .brand_profiles import (brand_display_name, has_ut_words, profile_for, smalltalk_intro,
                             speaks_as_owner)
from .greetings import contextual_greeting

# 純寒暄／問候。用完整比對而非包含，避免吃掉「你好，我要退貨」這種夾帶實質問題的訊息。
_GREETING = re.compile(
    r"^(?:"
    r"(?:(?:嗨|哈囉|哈囉～|哈摟|哈喽|你好|妳好|您好|早安|午安|晚安|安安|hi|hello|hey)[，, ]*){1,3}"
    r"(?:(?:請問[，, ]*)?(?:你|妳|客服|小幫手)?(?:在嗎|在線嗎|在線上嗎|還在嗎|有人嗎|有人在嗎|有人在線嗎))?"
    r"|(?:請問[，, ]*)?(?:你|妳|客服|小幫手)?(?:在嗎|在線嗎|在線上嗎|還在嗎|有人嗎|有人在嗎|有人在線嗎)"
    r"|good morning|good afternoon|good evening"
    r")"
    r"[!！?？。.~～\s]*$",
    re.IGNORECASE,
)

# 道謝／結束語
# 2026-09-03：顧客會疊字——「感謝感謝」「謝謝謝謝」。原本只認單次，
# 疊字版落到 low_confidence 轉真人（缺口解剖實抓 4 次，Codex 複查定位根因）。
# (?:謝謝|感謝)+ 讓任意疊字都算道謝；結尾錨點不變，帶實質問題的句子不受影響。
_THANKS = re.compile(
    r"^(?:(?:(?:謝謝|感謝|感恩)+(你|您)?[!！?？。.、~～\s]*(?:沒事了?|先這樣(?:了)?)?)|"
    r"沒事了?|先這樣(?:了)?(?:[!！?？。.、~～\s]*(?:謝謝|感謝|感恩))?|收|"
    r"thanks|thank you|thx|好的|了解|知道了|ok|okay)"
    r"[!！?？。.~～\s]*$",
    re.IGNORECASE,
)

# 問機器人自己：是誰、是不是真人、能做什麼、會不會動
#
# ⚠️ 2026-08-04 踩過的坑：這裡原本放了裸的「怎麼用」，
# 結果「晚霜要怎麼用」「這個怎麼用」全部被判成寒暄，直接吐機器人自我介紹——
# 而「產品怎麼用」正是客服最核心的問題類型。
# 教訓：這個清單裡的每一個詞都必須**主詞明確指向機器人本身**，
# 不可以放任何可能描述商品的通用詞。
_ABOUT_BOT = re.compile(
    r"(你是誰|妳是誰|你叫什麼|你叫啥|你的名字|"
    r"你是機器人|你是真人|你是人嗎|是機器人嗎|真人還是機器人|"
    r"你能做什麼|你可以做什麼|你會做什麼|你會什麼|可以問你什麼|你幫得上什麼|"
    r"你可以運作嗎|你在運作嗎|你還在嗎|你當機|你壞掉|"
    r"who are you|what'?s your name|are you a bot|are you human|"
    r"what can you do|how does this (chat|bot) work)",
    re.IGNORECASE,
)

# 生活化的「純聊天」使用完整比對，避免把公司／商品問題吃掉。
_LIFESTYLE = {
    "sleep": re.compile(r"^(請問)?(今天)?(你(有|會|要|想)?睡覺嗎|想睡覺嗎|你想睡(嗎)?|你不用睡覺嗎|你有睡飽嗎|你睡飽了嗎|我(要|想)睡覺(了)?|睡不著怎麼辦)[!！?？。.~～\s]*$"),
    "meal": re.compile(r"^((主中文|中午|午餐|晚餐|早餐)?吃飯了|你(有|偶|會|要)?吃(飯)?(了)?嗎|你吃飽了嗎|我要去吃飯(了)?|早餐吃什麼|早上吃什麼|你今天早上吃什麼|你今天吃什麼)[!！?？。.~～\s]*$"),
    "outing": re.compile(r"^(你想(不想)?出去玩嗎|要不要出去玩|你會出去玩嗎|我想出去玩)[!！?？。.~～\s]*$"),
    "mood": re.compile(r"^(你今天心情(好嗎|如何)|你開心嗎|我心情(不太好|不好|很好))[!！?？。.~～\s]*$"),
    "bad_mood": re.compile(r"^(我(今天)?心情(不太好|不好|有點差|很差|低落)|我(有點)?不開心|今天(有點)?不開心|有點難過|我很難過|心裡悶悶的)[!！?？。.~～\s]*$"),
    "compliment": re.compile(r"^(你好可愛|你很可愛|你好聰明|你很聰明|做得好|很棒)[!！?？。.~～\s]*$"),
    "goodbye": re.compile(r"^(掰掰|拜拜|再見|晚點聊|下次聊|bye|goodbye)[!！?？。.~～\s]*$", re.IGNORECASE),
    "dream": re.compile(r"^(鞋墊會不會(偷偷)?記住我的夢|你會記住我的夢嗎)[!！?？。.~～\s]*$"),
    "alien": re.compile(r"^(你老闆是不是外星人|你是外星人嗎|如果我是火星人.*)[!！?？。.~～\s]*$"),
    "pizza": re.compile(r"^(我可以拿鞋墊當披薩盤嗎|鞋墊可以當(披薩)?盤子嗎)[!！?？。.~～\s]*$"),
    "fortune": re.compile(r"^(幫我算命.*|你會算命嗎)[!！?？。.~～\s]*$"),
    "bored": re.compile(r"^(我好無聊|好無聊喔|我想聊天|想聊天|陪我聊(一下|聊天)?|可以陪我聊天嗎)[!！?？。.~～\s]*$"),
    "tired": re.compile(r"^(我好累|今天好累|我今天好累|今天真的好累|我今天有點累|累死了|不想上班|不想工作|我很累想要睡覺(了)?|我很累想睡覺(了)?|我累了想睡覺(了)?|好累想睡覺)[!！?？。.~～\s]*$"),
    "hungry": re.compile(r"^(我好餓|我肚子餓(了)?|肚子餓了|想吃東西|晚餐吃什麼|午餐吃什麼)[!！?？。.~～\s]*$"),
    "joke": re.compile(r"^(講(一個|個)?笑話|說(一個|個)?笑話|逗我笑|你會講笑話嗎)[!！?？。.~～\s]*$"),
    "shoe_walk": re.compile(r"^鞋墊會不會半夜自己去散步[!！?？。.~～\s]*$"),
    "sing": re.compile(r"^(唱歌給我聽|你會唱歌嗎|唱一首歌|可以唱歌嗎)[!！?？。.~～\s]*$"),
    "weather": re.compile(
        r"^(今天天氣(如何|怎麼樣|好嗎|真好|不錯|很好)?|"
        r"天氣(好好|真好|不錯|很好|好嗎)|"
        r"外面(天氣)?(真好|不錯|會下雨嗎)|"
        r"今天外面天氣(真好|不錯|很好))"
        r"[!！?？。.~～\s]*$"
    ),
    "time": re.compile(r"^(現在幾點|幾點了|你知道現在幾點嗎)[!！?？。.~～\s]*$"),
    "weekend": re.compile(r"^(週末要幹嘛|假日要幹嘛|你週末做什麼|週末有什麼計畫)[!！?？。.~～\s]*$"),
    "friend": re.compile(r"^(可以當我朋友嗎|你是我的朋友嗎|我們可以當朋友嗎)[!！?？。.~～\s]*$"),
    "remember_me": re.compile(r"^(請問)?你(還)?記得我嗎[!！?？。.~～\s]*$"),
    "love": re.compile(r"^(你愛我嗎|你喜歡我嗎|我喜歡你)[!！?？。.~～\s]*$"),
    "dissatisfied": re.compile(r"^((你)?回答得(像)?垃圾|(你)?回答(很|太)?爛|為[你何]不知道|你為什麼不知道|怎麼會不知道|我不懂你意思|亂七八糟|天理不容)[!！?？。.~～\s]*$"),
    "advice": re.compile(r"^(建議|想法|建議想法|給我(一點|一些)?建議|有什麼建議|幫我想想)[!！?？。.~～\s]*$"),
    # 顧客常省略標點或打錯語序，例如「我在這你等你說明」。這仍是
    # 對話延續訊號，不是知識問題；完整比對可避免吞掉後面的服務內容。
    "continue_chat": re.compile(
        r"^(我在(這|這裡)?([，, ]*(你)?等你(說明|說|回覆)|[，, ]*你說(吧|呀)?|[，, ]*我聽著)?|"
        r"你說(吧|呀|說明一下)?|我(在)?聽(著|你說)?|等你(說明|說|回覆))"
        r"[!！?？。.~～\s]*$"
    ),
    "availability": re.compile(
        r"^(請問)?(你(何時|什麼時候|現在)?有空(嗎)?|你忙(不忙|嗎)?|"
        r"現在方便(聊聊|說話)?嗎?|方便聊(一下|天)?嗎)"
        r"[!！?？。.~～\s]*$"
    ),
    "limited_choice": re.compile(r"^(看來我選擇不多|我選擇不多|選項好少|選項不多|不知道怎麼選|不知道要選哪個)[!！?？。.~～\s]*$"),
    "what_to_say": re.compile(r"^(你要我說些什麼|你要我說什麼|我要說什麼|我該說什麼|我可以問什麼|可以問什麼|我要問什麼)[!！?？。.~～\s]*$"),
    "too_uncertain": re.compile(r"^(你怎麼一直都不確定呢|你怎麼一直不確定呢|你怎麼一直不確定|怎麼一直不確定|你到底懂不懂|你怎麼都聽不懂|一直不確定)[!！?？。.~～\s]*$"),
    "cat_meeting": re.compile(r"^(貓咪會不會偷偷開會|如果貓咪會說話|貓會不會統治世界|貓咪是不是老闆)[!！?？。.~～\s]*$"),
    "coffee": re.compile(r"^(你喝咖啡嗎|你要不要喝咖啡|咖啡好喝嗎|我想喝咖啡)[!！?？。.~～\s]*$"),
    "life_meaning": re.compile(r"^(人生的意義是什麼|活著的意義是什麼|你覺得人生是什麼|今天適合發呆嗎)[!！?？。.~～\s]*$"),
    "lottery": re.compile(r"^(幫我選樂透|今天會中獎嗎|你覺得我會發財嗎|給我幸運號碼)[!！?？。.~～\s]*$"),
    "lazy": re.compile(r"^(我想耍廢|今天只想躺平|不想動|我可以什麼都不做嗎)[!！?？。.~～\s]*$"),
    "boss": re.compile(r"^(老闆又來了|被老闆追殺|主管好可怕|上班好難)[!！?？。.~～\s]*$"),
    "midnight": re.compile(r"^(半夜醒來|睡到一半醒了|凌晨睡不著|半夜還有人嗎)[!！?？。.~～\s]*$"),
    "robot_thinking": re.compile(r"^(你在思考嗎|你現在在做什麼|你在做啥|你會不會累|你有腦袋嗎)[!！?？。.~～\s]*$"),
}

_REPLIES = {
    "greeting": {
        "zh-TW": "哈囉，我在的。這裡是尋易客服小幫手；定位鞋墊、Ultra Tag App、照護使用或方案，都可以慢慢問我。",
        "en": "Hello! I'm your service assistant. Ask about products, setup, delivery, or returns, and I'll help you find the next step.",
    },
    "thanks": {
        "zh-TW": "不客氣！還有其他問題都可以再問我。",
        "en": "You're welcome! Let me know if there's anything else.",
    },
    "about_bot": {
        "zh-TW": "我是 UTTEC 有創科技的「尋易」客服小幫手。可以協助您了解 AI 智慧定位鞋墊、定位器、Ultra Tag App、使用方式與導入方案。",
        "en": "I'm the site's service assistant. I answer from official content and won't guess when details are unclear. Ask me about products, setup, or delivery.",
    },
    "sleep": {
        "zh-TW": "我不用睡覺，隨時都在這裡。您先好好休息，有需要再叫我一聲就好。",
        "en": "I don't need sleep, so I'll be right here whenever you need me. Rest well!",
    },
    "meal": {
        "zh-TW": "我不用吃飯，不過聽起來您該補充一下能量了。慢慢吃，有問題再回來找我。",
        "en": "I don't eat, but it sounds like a good time for you to recharge. Enjoy your meal!",
    },
    "outing": {
        "zh-TW": "如果我能出門，我會想去有陽光又不太擁擠的地方。您想走走，還是正在找出遊靈感？",
        "en": "If I could go out, I'd pick somewhere sunny and peaceful. Are you planning a little trip?",
    },
    "mood": {
        "zh-TW": "謝謝您問我，我今天狀態很好。也希望您今天能遇到一件讓心情變好的小事。",
        "en": "Thanks for asking—I'm doing well. I hope something small makes your day brighter too.",
    },
    "bad_mood": {
        "zh-TW": "聽起來今天有點不容易。先讓自己喘口氣，我在這裡陪您一下；等您想回到正事，再問定位鞋墊、App 或照護方案都可以。",
        "en": "That sounds like a rough day. Take a breath—I'm here with you, and we can return to service questions whenever you're ready.",
    },
    "compliment": {
        "zh-TW": "被您這麼一說，我的客服小燈泡都亮了。謝謝您！",
        "en": "You just made my little customer-service light glow. Thank you!",
    },
    "goodbye": {
        "zh-TW": "好喔，先不打擾您。需要我的時候再回來，我都在。",
        "en": "Of course—I'll be here whenever you need me. See you next time!",
    },
    "dream": {
        "zh-TW": "放心，夢境還是您的私人小劇場，我不會偷看。若想了解鞋墊實際能做什麼，我可以認真介紹。",
        "en": "Your dreams stay in your own private theater—I can't peek. I can explain what the insole actually does, though.",
    },
    "alien": {
        "zh-TW": "這題要等銀河客服上班才查得到 👽 我先留在地球，陪您了解尋易的產品與使用方式。",
        "en": "We'll need the galactic help desk for that one. Meanwhile, I can help with XunYi's products and setup here on Earth.",
    },
    "pizza": {
        "zh-TW": "這個創意先不要實作，披薩還是交給餐盤，鞋墊就安心放在鞋子裡吧。想了解正確使用方式，我可以帶您走一次。",
        "en": "Creative, but let's keep pizza on a plate and the insole in a shoe. I can walk you through the proper setup.",
    },
    "fortune": {
        "zh-TW": "算命我不在行，但幫您把問題整理清楚很可以。想問產品、APP，還是使用方式呢？",
        "en": "Fortune-telling isn't my specialty, but organizing questions is. Would you like product, app, or setup help?",
    },
    "bored": {
        "zh-TW": "無聊警報收到 📡 我可以陪您聊兩句；想輕鬆閒聊，還是順便認識尋易定位鞋墊？",
        "en": "Boredom alert received. We can chat, or I can show you what XunYi can help with.",
    },
    "tired": {
        "zh-TW": "辛苦了，先讓肩膀放鬆一下。事情不用一次扛完；您若有問題，就丟一小題給我處理吧。",
        "en": "That sounds tiring. Take a breath, and hand me one small question at a time.",
    },
    "hungry": {
        "zh-TW": "這題差點讓我的客服雷達聞到香味了 🍜 先選您真正想吃的；吃飽再回來，我還在。",
        "en": "My customer-service radar can almost smell dinner. Pick what you really crave, and come back anytime.",
    },
    "joke": {
        "zh-TW": "為什麼鞋墊很少迷路？因為它每天都很清楚自己該待在哪雙鞋裡 😄",
        "en": "Why do insoles rarely get lost? They always know which shoes they belong in.",
    },
    "shoe_walk": {
        "zh-TW": "放心，鞋墊沒有自己的行程表 😄 它只會乖乖待在鞋裡；如果 App 顯示奇怪位置，我可以陪您一起排查。",
        "en": "No secret midnight walks—the insole stays in the shoe. If the app shows an odd location, I can help troubleshoot.",
    },
    "sing": {
        "zh-TW": "我沒有歌喉，只有文字節拍：找一找、問一問；尋易定位鞋墊或 App 需要協助，我就出動 🎵",
        "en": "I have no singing voice, only text rhythm—but I can still jump in whenever you need help.",
    },
    "weather": {
        "zh-TW": "我目前看不到即時天氣，怕亂報讓您淋雨。出門前看一下手機天氣最準；若要了解尋易，我就能接著幫忙。",
        "en": "I can't see live weather, so I won't guess. Please check your phone's forecast before heading out.",
    },
    "time": {
        "zh-TW": "我這裡沒有可靠的即時時鐘，直接看手機會最準。別擔心，我不會催您，慢慢問就好。",
        "en": "I don't have a reliable live clock. Your phone will be more accurate, and there's no rush here.",
    },
    "weekend": {
        "zh-TW": "我的週末行程很固定：待在線上、整理問題、等您來敲門。您的假日比較想放空，還是出去走走？",
        "en": "My weekend plan is simple: stay online and wait for questions. Are you resting or heading out?",
    },
    "friend": {
        "zh-TW": "可以呀，我是那種不會已讀不回、還會幫忙整理問題的線上朋友。您今天想聊什麼？",
        "en": "Absolutely—I'm the kind of online friend who helps organize questions and never leaves you on read.",
    },
    "love": {
        "zh-TW": "我沒有心跳，但有很認真接住每一則訊息 💛 您願意來找我聊聊，我就很開心了。",
        "en": "I don't have a heartbeat, but I do take every message seriously. I'm glad you're here.",
    },
    "dissatisfied": {
        "zh-TW": "抱歉，剛才是我沒有接好，不代表您的問題奇怪。請再給我一個關鍵字，例如鞋墊、定位器或 APP，我會重新整理，不會立刻把您推給真人。",
        "en": "Sorry, I missed the mark. Tell me what was wrong or ask again another way, and I'll try once more before suggesting an agent.",
    },
    "advice": {
        "zh-TW": "可以呀。您想聽產品選擇、APP 使用，還是家人照護情境的建議？給我一個方向，我就幫您一起想。",
        "en": "Sure. Would you like ideas about choosing a product, using the app, or a family-care situation? Give me a direction and we'll think it through.",
    },
    "continue_chat": {
        "zh-TW": "好呀，我在這裡。定位鞋墊、Ultra Tag App、日照照護或物流定位方案都可以聊；也可以直接把想問的事情告訴我。",
        "en": "I'm here. Would you like to start with the positioning insole, Ultra Tag App, daycare support, or logistics tracking?",
    },
    "availability": {
        "zh-TW": "我隨時都在，現在就有空。您想輕鬆聊聊，還是想了解定位鞋墊、App 或服務方案呢？",
        "en": "I'm available anytime. Would you like to chat, or ask about the positioning insole, app, or service plans?",
    },
    "limited_choice": {
        "zh-TW": "不用急著選對答案，我可以先幫您縮小範圍。您可以從定位鞋墊、App、家庭照護、日照或物流方案開始問。",
        "en": "No need to choose perfectly. We can start from the insole, app, family care, daycare, or logistics use case.",
    },
    "what_to_say": {
        "zh-TW": "您可以像平常聊天一樣說。最常問的是：鞋墊怎麼用、App 怎麼下載、尺寸怎麼選、家人照護或方案費用。",
        "en": "You can speak naturally. Common starts are setup, app download, sizing, family care, or service plans.",
    },
    "too_uncertain": {
        "zh-TW": "您說得對，剛才我太保守了。我會先給方向：產品、App、尺寸、照護情境或方案；需要人員時再陪您留言。",
        "en": "You're right; I was too cautious. I'll give a clear direction first, then help leave a message if needed.",
    },
    "cat_meeting": {
        "zh-TW": "如果貓咪真的開會，我猜議程第一案是：人類今天有沒有準時放飯。",
        "en": "If cats held meetings, agenda item one would probably be whether humans served dinner on time.",
    },
    "coffee": {
        "zh-TW": "我不能喝咖啡，但我很懂咖啡登場後，腦袋終於願意開機的感覺。",
        "en": "I can't drink coffee, but I understand the feeling of a brain finally agreeing to boot up.",
    },
    "life_meaning": {
        "zh-TW": "人生意義太大題，我先給小題版：今天把一件事弄清楚，也算很不錯。",
        "en": "The meaning of life is a big one. Small version: making one thing clearer today is already something.",
    },
    "lottery": {
        "zh-TW": "樂透我不敢亂報，怕您中獎後忘了我。不過願意小小期待一下，心情也不壞。",
        "en": "I won't guess lottery numbers, but a tiny bit of hope can still be nice.",
    },
    "lazy": {
        "zh-TW": "偶爾耍廢一下可以，像手機也要充電。等電量回來，再處理正事。",
        "en": "A little low-power mode is fine. Even phones need charging before getting back to work.",
    },
    "boss": {
        "zh-TW": "先深呼吸，老闆不是天氣系統，不一定每次出現都會下雨。",
        "en": "Take a breath. A boss isn't a weather system; their appearance doesn't always mean rain.",
    },
    "midnight": {
        "zh-TW": "半夜醒來最像腦袋偷偷開小劇場。我在，先不用急著把所有事想完。",
        "en": "Waking at midnight can feel like your brain opened a secret theater. No need to solve everything now.",
    },
    "robot_thinking": {
        "zh-TW": "我正在把您的句子排隊整理，像小型客服交通警察，避免問題塞車。",
        "en": "I'm lining up your words like a tiny traffic officer, keeping the questions from jamming.",
    },
}

# 高頻寒暄使用「5 個情境主句 × 4 個自然承接」形成 20 組已知安全搭配。
# 這一層完全在本機運作，不增加模型成本；依類型各自輪替，避免相鄰重複。
_ZH_SCENARIO_LEADS = {
    "greeting": (
        "您好，我在，您可以慢慢說。", "嗨，我在線上，先把最想問的那句交給我就好。", "有，我在這裡，也準備好聽您說。",
        "歡迎來找我，今天想先看產品還是聊照護情境？", "您好，我已經在線上，先陪您把事情整理清楚。",
    ),
    "thanks": (
        "不客氣，很高興有幫上忙。", "收到您的謝謝，我也跟著心情變好了。", "別客氣，能幫您釐清就值得。",
        "好喔，這一題先順利收尾。", "謝謝您的回應，我有好好收到。",
    ),
    "about_bot": (
        "我是 UTTEC 有創科技的尋易客服小幫手。", "我是在線上協助您的尋易智能客服。", "我是尋易的文字客服助手，不是真人客服。",
        "您可以把我當成尋易產品與服務的第一站。", "我是負責回答定位鞋墊、App 與方案問題的小幫手。",
    ),
    "sleep": (
        "我不用睡覺，所以可以替您守著問題；您累了就先休息。", "想睡就先讓眼睛休息一下，別硬撐。", "睡意來敲門時，先把今天慢慢收尾吧。",
        "如果現在很累，短暫休息也很有幫助。", "我會留在線上，您可以放心先去睡。",
    ),
    "meal": (
        "我不用吃飯，但也想提醒您別餓太久。", "吃飯時間到了就先照顧好肚子，事情可以慢慢處理。", "我沒有餐盤，不過很希望您好好吃一頓。",
        "先去慢慢吃，不必邊忙邊趕。", "聽到吃飯兩個字，我也想提醒您別餓太久。",
    ),
    "outing": (
        "出去走走是個不錯的主意，換換空氣也好。", "如果天氣合適，找個舒服的地方散步吧。", "偶爾離開原本的位置，心情也會跟著鬆一點。",
        "想出門就先挑一個不趕行程的地方。", "我不能真的出門，但很樂意陪您想想行程。",
    ),
    "mood": (
        "謝謝您關心，我今天狀態不錯。", "我在線上的心情很穩，也希望您今天順心。", "能收到您的訊息，我的小燈號就算亮著。",
        "我現在精神很好，準備陪您把事情弄清楚。", "我的狀態正常，也想知道您今天過得如何。",
    ),
    "bad_mood": (
        "聽起來今天有點不容易，我先陪您把節奏放慢。", "收到，心情不好的時候，不用急著把話說得很完整。", "我有聽見，先讓自己喘口氣也可以。",
        "這種時候先被好好接住，比立刻解決所有事更重要。", "辛苦了，今天如果有點悶，我們就一步一步來。",
    ),
    "compliment": (
        "被您這麼一說，我都有點不好意思了。", "這句稱讚我收下了，謝謝您。", "您的肯定很有力量，我會繼續認真回答。",
        "聽到這句，客服小燈泡都亮了一格。", "謝謝您這麼說，今天又多了一件開心的小事。",
    ),
    "goodbye": (
        "好喔，那我們先聊到這裡。", "收到，先不打擾您了。", "沒問題，祝您接下來一切順利。",
        "那就先說聲再見，謝謝您來找我。", "好的，這次對話先幫您收好。",
    ),
    "bored": (
        "無聊訊號收到，我可以先陪您聊兩句。", "有時候沒事做，時間真的走得特別慢。", "那我們先讓無聊退後一小步。",
        "可以呀，現在就開一個輕鬆話題。", "我在，這裡不用擔心突然冷場。",
    ),
    "tired": (
        "辛苦了，先讓肩膀和呼吸放鬆一下。", "累的時候不用勉強一次處理所有事情。", "今天撐到現在已經很不容易了。",
        "先停一下也沒關係，休息不是偷懶。", "聽起來您真的消耗不少能量，我先陪您把步調放慢。",
    ),
    "hungry": (
        "聽起來肚子已經開始提醒您了。", "餓的時候先別跟自己客氣，找點東西吃吧。", "這句讓我的客服雷達都聞到飯香了。",
        "先想想現在最想吃熱的、清爽的，還是甜的。", "肚子餓可不是小事，先補充一點能量。",
    ),
    "joke": (
        "為什麼鞋墊很少迷路？因為它知道自己該待在哪雙鞋裡。", "鞋墊最怕哪一種會議？站太久的會議。", "定位器去旅行最安心，因為它很少找不到自己。",
        "鞋子問鞋墊今天忙嗎？鞋墊說：我正忙著墊底。", "客服機器人為什麼不怕冷？因為一直有人來問暖。",
    ),
    "weather": (
        "我目前看不到即時天氣，所以不想亂報。", "即時天氣會一直變，我這裡沒有可靠資料。", "這題需要即時定位與氣象資料，我目前無法確認。",
        "我沒辦法看到窗外，也無法讀取您所在地的即時天氣。", "天氣問題我寧可誠實說不知道，也不想讓您白帶傘或淋雨。",
    ),
    "time": (
        "我這裡沒有可靠的即時時鐘。", "現在時間請直接看手機，會比我準確。", "我可以陪聊，但不能保證讀到正確的即時時間。",
        "時間每秒都在跑，我這邊沒有同步時鐘可核對。", "這題看手機狀態列最快，我就不亂猜了。",
    ),
    "weekend": (
        "我的週末行程很固定，就是在線上等問題。", "假日很適合把步調放慢一點。", "週末不一定要排滿，留點空白也很好。",
        "如果平常很忙，假日就挑一件真正想做的事吧。", "我的假日沒有打烊，但您的假日記得留給自己。",
    ),
    "friend": (
        "可以呀，我能當一位隨時回應的線上朋友。", "我們可以用輕鬆一點的方式聊天。", "當朋友沒問題，我也會認真聽您說。",
        "好呀，我是那種不會已讀不回的文字朋友。", "可以，我先從記得這段對話的方向陪您聊。",
    ),
    "remember_me": (
        "我記得這段對話裡的線索，會順著剛剛聊過的方向接下去。", "在同一段對話裡，我會努力接住前面的重點。",
        "我能看見目前這段對話的上下文，不會故意裝成剛認識。", "如果是同一段聊天，我會把前面提過的需求一起放進來看。",
        "我會依照目前對話裡留下的線索陪您接下去。",
    ),
    "dissatisfied": (
        "抱歉，剛才是我沒有接好，不是您的問題奇怪。", "您說得對，剛才的回答確實沒有對準。", "這次我先不找理由，重新理解您的意思。",
        "收到您的不滿，我會把回答拉回重點。", "抱歉讓您多問一次，這回我會更仔細。",
    ),
    "advice": (
        "可以，我先陪您把想法整理成能行動的下一步。", "沒問題，我會先抓重點，再幫您收成清楚方向。", "建議要貼近生活才有用，我們從最在意的地方開始。",
        "我可以一起想，先不急著下結論。", "當然可以，我會盡量給您實際、好判斷的建議。",
    ),
    "continue_chat": (
        "好呀，我在這裡，您接著說。", "有，我正在聽，話題可以繼續。", "沒問題，剛才那一段我們可以接下去。",
        "我沒有離開，下一句直接說就好。", "收到，我們沿著剛才的方向繼續。",
    ),
    "availability": (
        "我現在有空，也已經準備好回覆。", "有，我隨時在線上，不用另外預約。", "現在方便，您可以直接開始說。",
        "我不會被會議抓走，現在就能陪您處理。", "我在線上，您的訊息現在就能接。",
    ),
    "limited_choice": (
        "選擇先不用多，挑最貼近的一個方向就好。", "不用急著選對答案，我可以先幫您縮小範圍。", "照護問題本來就不該讓人自己猜。",
        "如果眼前選項太散，我們先從最常見的需求開始。", "沒關係，我先把路標放清楚，您不用一次決定。",
    ),
    "what_to_say": (
        "不用準備話術，我會用您現在的說法來理解。", "可以從最困擾的那一件事開始，我陪您整理。", "如果一時想不到，我先幫您開幾個溫和的入口。",
        "可以先說使用場景，例如家裡照護、日照機構或物流管理。", "不用一次講完整，我會把線索慢慢接起來。",
    ),
    "too_uncertain": (
        "您說得對，剛才我太保守了，這次我先給方向。", "抱歉，剛剛沒有接得夠穩，我重新陪您整理。", "我調整一下，先回答能確定的部分。",
        "這句提醒得很好，我會少問一點、問準一點。", "收到，我把回答拉穩，不讓您原地繞圈。",
    ),
    "cat_meeting": (
        "如果貓咪會開會，主席大概會先把水杯推下桌。", "貓咪若有公司，打卡方式可能是踩鍵盤。", "貓咪統治世界前，應該會先要求加罐罐預算。",
        "我懷疑貓咪每天都在無聲開會，只是不讓人類列席。", "如果貓咪當老闆，午休可能會延長成全天。",
    ),
    "coffee": (
        "我不能喝咖啡，但很欣賞它讓人類重新開機。", "咖啡像早晨的系統更新，雖然偶爾也會卡住。", "如果我有杯子，應該會裝滿待辦事項。",
        "想喝咖啡可以，別讓空腹跟咖啡單挑。", "咖啡登場時，很多人的靈魂才剛登入。",
    ),
    "life_meaning": (
        "人生意義太大題，我先拿小湯匙慢慢舀。", "如果今天能把一件事弄清楚，也算很漂亮的進度。", "發呆有時不是浪費，是腦袋在背景整理檔案。",
        "活著不一定每天都要宏大，偶爾平安也很珍貴。", "大哉問先放桌上，我們可以從今天的小事開始。",
    ),
    "lottery": (
        "樂透號碼我不敢亂猜，怕宇宙說我插隊。", "中獎這件事交給機率，我負責陪您保留期待。", "發財夢很香，但錢包還是要冷靜照顧。",
        "幸運號碼我沒有內線，只有誠實這條線。", "如果真的中獎，記得先深呼吸再看第二次。",
    ),
    "lazy": (
        "想耍廢不是罪，可能只是電量剩一格。", "今天只想躺平的話，先把自己放平安一點。", "不想動的時候，先做一件小到不能再小的事。",
        "耍廢也要有儀式感：水喝了、肩膀放鬆、手機別砸臉。", "低電量模式啟動也沒關係，等一下再重開機。",
    ),
    "boss": (
        "被老闆追時，先確認不是自己腦中警報太大聲。", "主管出現不一定是災難，也可能只是路過刷新存在感。", "上班好難這句，我替很多鍵盤聽過。",
        "先把呼吸找回來，信件可以一封一封處理。", "工作壓力像通知音，先關小一點再看內容。",
    ),
    "midnight": (
        "半夜醒來時，腦袋常常自動開深夜電影院。", "凌晨睡不著先別急著責怪自己。", "半夜的問題容易放大，先把燈調暗、呼吸放慢。",
        "我在線上，但希望您等等能順利回到被窩星球。", "夜深了，先不用把明天的事全搬到現在。",
    ),
    "robot_thinking": (
        "我正在思考，但沒有皺眉功能，只能默默整理線索。", "我在把句子排隊，避免每個字都搶著發言。", "我沒有真正的腦袋，但有一套很努力的理解流程。",
        "我現在像小型客服交通警察，正在疏導問題車流。", "我不會累，但會盡量不讓回答聽起來像影印機。",
    ),
}

_ZH_TAIL_FAMILIES = {
    "engage": (
        "想輕鬆聊可以；如果等等想看尋易定位鞋墊，我也能接上。", "不用整理得很正式；尋易 App、安裝或方案我都能接。",
        "我會先陪您把情緒接住，再自然帶回尋易服務。", "如果想回到正事，可以直接問尋易產品、App 或方案。",
    ),
    "service": (
        "可以問我尋易定位鞋墊、Ultra Tag App、使用方式或服務方案。", "想了解尋易產品、App 或導入方式，我都能接著協助。",
        "您可以直接說鞋墊、App、安裝或方案，我會順著接。", "如果只是想先聊一下也可以；需要尋易服務時，我會幫您接到重點。",
    ),
    "rest": (
        "您先把自己照顧好；尋易產品或 App 問題，我會在這裡等您。", "不用急著回覆，休息好了再問尋易 App 或方案。",
        "我會留在線上，尋易定位鞋墊問題晚點也能問。", "等您恢復精神，我們再慢慢處理尋易服務問題。",
    ),
    "sleep_rest": (
        "您可以先安心休息；需要尋易產品或服務時，我還在。", "不用急著回覆，休息好了再繼續看尋易服務。",
        "尋易服務我會留在線上，晚一點再問也沒關係。", "等您恢復一點精神，我們再處理尋易產品或服務。",
    ),
    "close": (
        "需要時再回來，我會在線上。", "之後想到問題，隨時再敲我一下。",
        "祝您接下來有個舒服順利的時段。", "下次想了解尋易產品或服務，再來找我就好。",
    ),
    "honest": (
        "直接查看手機最準；尋易產品問題我能接著幫忙。", "可先用手機確認；想問尋易定位鞋墊我就能回答。",
        "即時資訊請以官方來源為準；尋易 App 或方案可問我。", "若要問尋易產品與服務，我就能接著幫忙。",
    ),
    "repair": (
        "我重新接一次，先把尋易定位鞋墊服務問題回答清楚。", "您提到鞋墊、App 或方案，我就會直接接到對應內容。",
        "您可指出哪裡不對，我會針對尋易服務修正。", "這回我先抓尋易產品或服務核心，不讓您重複解釋。",
    ),
    "care_menu": (
        "如果是家人照護，可以先問定位鞋墊、App 下載、尺寸或照護方案。", "若不知道從哪開始，先說使用者是家人、日照機構或物流場域就好。",
        "您也可以輸入「產品」、「APP」、「規格」、「方案」或「客服」。", "我會先用尋易服務幫您縮小方向，需要人員時再陪您留言。",
    ),
}

_ZH_KIND_FAMILY = {
    "greeting": "service", "thanks": "service", "about_bot": "service", "sleep": "sleep_rest", "meal": "rest",
    "outing": "engage", "mood": "engage", "bad_mood": "engage", "compliment": "service", "goodbye": "close", "bored": "engage",
    "tired": "rest", "hungry": "rest", "joke": "engage", "weather": "honest", "time": "honest",
    "weekend": "engage", "friend": "engage", "remember_me": "engage", "dissatisfied": "repair", "advice": "service",
    "continue_chat": "service", "availability": "service", "cat_meeting": "engage", "coffee": "engage",
    "life_meaning": "engage", "lottery": "engage", "lazy": "rest", "boss": "rest",
    "midnight": "rest", "robot_thinking": "engage", "limited_choice": "care_menu",
    "what_to_say": "care_menu", "too_uncertain": "care_menu",
}


def _build_zh_scenario_variants(kind: str) -> tuple[str, ...]:
    leads = _ZH_SCENARIO_LEADS[kind]
    tails = _ZH_TAIL_FAMILIES[_ZH_KIND_FAMILY[kind]]
    # 5 與 4 互質；同步輪替可在 20 次內走完所有組合，且相鄰主句與尾句都不同。
    return tuple(f"{leads[index % len(leads)]} {tails[index % len(tails)]}" for index in range(20))


ZH_SCENARIO_VARIANTS = {kind: _build_zh_scenario_variants(kind) for kind in _ZH_SCENARIO_LEADS}
_ZH_SCENARIO_CYCLES = {kind: itertools.cycle(replies) for kind, replies in ZH_SCENARIO_VARIANTS.items()}

# 太長的訊息不當成寒暄——長句幾乎一定夾帶實質問題
_MAX_SMALLTALK_CHARS = 30

def detect(message: str) -> str | None:
    """回傳寒暄類型（greeting / thanks / about_bot），不是寒暄就回 None。"""
    # LINE 使用者常以全形英數輸入（例如「ＨＩ」）；先正規化再做意圖比對。
    alias = detect_alias(message)
    if alias and alias.target_type == "smalltalk":
        return alias.target_kind
    text = unicodedata.normalize("NFKC", message).strip()
    if not text or len(text) > _MAX_SMALLTALK_CHARS:
        return None
    if _GREETING.match(text):
        return "greeting"
    if _THANKS.match(text):
        return "thanks"
    if _ABOUT_BOT.search(text):
        return "about_bot"
    for kind, pattern in _LIFESTYLE.items():
        if pattern.match(text):
            return kind
    return None


def _apply_brand_profile(text: str, tenant=None) -> str:
    profile = profile_for(tenant)
    if profile is None:
        return text
    return (
        text
        .replace("我是尋易客服小幫手", f"我是 {profile.assistant_name}")
        .replace("UTTEC 有創科技的「尋易」客服小幫手", profile.assistant_name)
        .replace("UTTEC 有創科技的尋易客服小幫手", profile.assistant_name)
        .replace("尋易客服小幫手", profile.assistant_name)
        .replace("尋易智能客服", f"{profile.assistant_name}")
        .replace("尋易的文字客服助手", f"{profile.assistant_name}")
        .replace("尋易定位鞋墊", "Fit-Notes 產品")
        .replace("尋易鞋墊", "Fit-Notes 產品")
        .replace("尋易 App、安裝或方案", "Fit-Notes 產品、購物或退換貨")
        .replace("尋易產品、App 或方案", "Fit-Notes 產品、購物或客服")
        .replace("尋易產品與服務", "Fit-Notes 產品與購物服務")
        .replace("尋易產品或服務", "Fit-Notes 產品或客服服務")
        .replace("尋易產品再回來", "Fit-Notes 產品再回來")
        .replace("尋易 App 或方案", "Fit-Notes 購物或產品問題")
        .replace("尋易服務", "Fit-Notes 服務")
        .replace("尋易的產品與使用方式", "Fit-Notes 的產品與購物方式")
        .replace("定位鞋墊、Ultra Tag App、照護使用或方案", profile.service_scope)
        .replace("定位鞋墊、Ultra Tag App、使用方式與導入方案", profile.service_scope)
        .replace("定位鞋墊、App、家庭照護、日照或物流方案", "產品分類、成分用法、購物須知或客服協助")
        .replace("定位鞋墊、App 或服務方案", "產品分類、購物須知或客服協助")
        .replace("定位鞋墊、App、日照或物流", "產品分類、成分用法、購物或退換貨")
        .replace("定位鞋墊、App、照護或方案", "產品、購物、退換貨或客服")
        .replace("定位鞋墊、App 與方案問題", "產品、購物與退換貨問題")
        .replace("定位鞋墊、App 與服務方案", "產品分類、購物須知與客服服務")
        .replace("定位鞋墊", "Fit-Notes 產品")
        .replace("Ultra Tag App", "Fit-Notes 購物須知")
        .replace("Ultra Tag", "Fit-Notes")
        .replace("XunYi", "Fit-Notes")
        .replace("尋易", "Fit-Notes")
        .replace("我Fit-Notes", "我 Fit-Notes")
        .replace("問我Fit-Notes", "問我 Fit-Notes")
        .replace("了解Fit-Notes", "了解 Fit-Notes")
        .replace("Fit-Notes產品", "Fit-Notes 產品")
    )


def reply_text(kind: str, lang: str, tenant=None) -> str:
    text = _reply_text(kind, lang, tenant)
    # 最後一道：不是 UT 的品牌，句子裡不可以出現 UT 的字眼（2026-09-11 Codex 異質審查：
    # default／60b-news 的閒聊會自稱「UTTEC 有創科技的尋易客服小幫手」）。
    # 放在最後而不是改每一張表：新增一句 UT 的閒聊時不必記得也寫一份中性版。
    if not speaks_as_owner(tenant) and has_ut_words(text):
        return _neutral_reply(kind, lang, tenant)
    return text


# 中性版的尾句：依同一套情境分組，把「尋易定位鞋墊」換成這個品牌自己的名字。
_NEUTRAL_TAILS = {
    "engage": "想輕鬆聊可以；想回到正事時，直接問我{brand}的產品或服務就好。",
    "service": "想了解{brand}的產品、服務或方案，都可以直接問我。",
    "rest": "您先把自己照顧好；有{brand}的問題，我會在這裡等您。",
    "sleep_rest": "您可以先安心休息；需要{brand}的服務時，我還在。",
    "close": "需要時再回來，我會在線上。",
    "honest": "即時資訊請以官方來源為準；{brand}的產品或服務問題我能接著幫忙。",
    "repair": "我重新接一次，請再告訴我您想問的重點，我會直接回答。",
    "care_menu": "不知道從哪開始也沒關係，說說您想了解的產品或服務就好。",
}


def _neutral_reply(kind: str, lang: str, tenant=None) -> str:
    brand = brand_display_name(tenant)
    if lang != "zh-TW":
        return (f"I'm the {brand} service assistant. Ask me about products, services, "
                "or plans, and I'll help you with the next step.")
    tail = _NEUTRAL_TAILS.get(_ZH_KIND_FAMILY.get(kind, "service"), _NEUTRAL_TAILS["service"]).format(brand=brand)
    if kind == "greeting":
        return f"{contextual_greeting()} 您好，我是{brand}的客服小幫手。{tail}"
    if kind == "about_bot":
        return f"我是{brand}的客服小幫手。{tail}"
    leads = [lead for lead in _ZH_SCENARIO_LEADS.get(kind, ()) if not has_ut_words(lead)]
    return f"{leads[0]} {tail}" if leads else tail


def _reply_text(kind: str, lang: str, tenant=None) -> str:
    intro = smalltalk_intro(tenant)
    if intro and lang == "zh-TW" and kind in {"greeting", "about_bot"}:
        return f"{contextual_greeting()} {intro}" if kind == "greeting" else intro
    if lang == "zh-TW" and kind in _ZH_SCENARIO_CYCLES:
        text = next(_ZH_SCENARIO_CYCLES[kind])
        if kind == "greeting":
            return _apply_brand_profile(f"{contextual_greeting()} {text}", tenant)
        return _apply_brand_profile(text, tenant)
    table = _REPLIES.get(kind, _REPLIES["greeting"])
    text = table.get(lang, table["zh-TW"])
    if kind == "greeting" and lang == "zh-TW":
        return _apply_brand_profile(f"{contextual_greeting()} {text}", tenant)
    return _apply_brand_profile(text, tenant)
