"""Bounded fuzzy matching for common customer-service entry intents."""
from __future__ import annotations

from difflib import SequenceMatcher


SEEDS = {
    "product": (
        "我想知道你們的商品", "可以介紹你們的產品嗎", "你們有什麼商品", "你們主要賣什麼",
    ),
    "company": (
        "介紹一下你們公司", "你們公司是做什麼的", "想了解你們公司",
    ),
    "plan_discovery": (
        "我想知道你們的方案", "想了解有哪些方案", "介紹一下服務方案",
    ),
    "app_download": (
        "app要去哪裡下載", "我要下載ultratag", "手機app怎麼下載",
    ),
    "install_clarify": (
        "這個要怎麼安裝", "請問要安裝在哪裡", "不知道怎麼裝",
    ),
    "usage": (
        "這個東西怎麼使用", "鞋墊要怎麼用", "請問使用方式",
    ),
}

PROTECTED = (
    "多少錢", "價格", "訂單", "退款", "退貨", "配送", "到貨", "發票", "付款",
    "補助", "資格", "隱私", "個資", "故障", "壞了", "不能用", "錯誤", "危險",
    "自殺", "走失", "醫療", "保固", "代理", "客訴", "真人", "客服人員",
)


def fuzzy_basic_intent(value: str, threshold: float = 0.74, margin: float = 0.07) -> str | None:
    """Return a basic intent only when one seed family wins clearly.

    Inputs with protected business/safety words stay in their dedicated flow.
    """
    if not 4 <= len(value) <= 24 or any(word in value for word in PROTECTED):
        return None
    scores = []
    for kind, seeds in SEEDS.items():
        score = max(SequenceMatcher(None, value, seed).ratio() for seed in seeds)
        scores.append((score, kind))
    scores.sort(reverse=True)
    best_score, best_kind = scores[0]
    runner_up = scores[1][0]
    if best_score < threshold or best_score - runner_up < margin:
        return None
    return best_kind
