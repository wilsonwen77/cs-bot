"""推薦類問題：先問需求，不要直接轉真人。

存在理由（2026-08-04 團隊 指出）：
    客戶說「隨便推薦一個好用的」，檢索必然撈不到——因為那不是一個有答案的問題，
    而是一個「還沒說完的需求」。直接轉真人等於把最有價值的銷售對話丟掉。

    業界做法（guided selling）是：先問用途 → 縮小範圍 → 再推薦。
    公開資料顯示這種引導式對話可帶來 15–30% 的轉換率提升。

設計取捨：
  - 分類清單放在 `tenants.settings.categories`，**不寫死在程式裡**。
    品牌會持續增加，每個品牌的分類不同——寫死就等於每加一個品牌要改一次程式。
  - 沒設定分類的品牌，這一層自動停用（回 None，照原本流程轉真人）。
  - 只問一次。客戶回答分類之後，那句話會帶著分類詞進正常檢索流程，
    這時就撈得到對應的商品頁了。
  - **不推薦具體商品**。這一層只負責問清楚需求，實際內容仍由檢索與生成負責，
    避免在沒有資料的情況下憑空推薦。
"""
from __future__ import annotations

import re

# 「請推薦」「有什麼好用的」「哪個適合我」這類還沒說清楚需求的訊息
_ASK_RECOMMEND = re.compile(
    r"(推薦|推荐|建議我|介紹一下有什麼|有什麼好用|哪一?個好|哪一?款好|"
    r"哪個適合|哪款適合|適合我|買什麼|該買哪|選哪個|怎麼選|"
    r"recommend|suggest|which one should|what should i (buy|get|use)|best for me)",
    re.IGNORECASE,
)

# 客戶已經講出具體需求或商品時，不要再問——直接走檢索
_ALREADY_SPECIFIC = re.compile(
    r"(成分|用法|怎麼用|價格|多少錢|規格|容量|保存|副作用|"
    r"ingredient|how to use|price|dosage)",
    re.IGNORECASE,
)

_QUESTION = {
    "zh-TW": ("好的，為了幫您找到最適合的，想先確認一下您主要想改善的是哪一塊呢？\n"
              "{options}\n"
              "告訴我方向，我再依官網資料為您說明。"),
    "en": ("Happy to help you find the right fit. Which area are you mainly "
           "looking to work on?\n{options}\n"
           "Let me know and I'll walk you through what's on the site."),
}


def wants_recommendation(message: str, categories: list[str]) -> bool:
    """訊息是否為「還沒說清楚需求的推薦請求」。"""
    if not categories:
        return False
    text = message.strip()
    if not _ASK_RECOMMEND.search(text):
        return False
    if _ALREADY_SPECIFIC.search(text):
        return False
    # 已經講出分類的就不用再問了，例如「推薦一款洗髮精」
    if any(c and c in text for c in categories):
        return False
    return True


def build_question(categories: list[str], lang: str) -> str:
    options = "\n".join(f"・{c}" for c in categories)
    template = _QUESTION.get(lang, _QUESTION["zh-TW"])
    return template.format(options=options)
