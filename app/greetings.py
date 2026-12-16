"""Asia/Taipei 時段與臺灣節日招呼；不影響真人客服服務時間。"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from .taiwan_calendar import cached_holiday

TAIPEI = timezone(timedelta(hours=8), name="Asia/Taipei")

# 農曆節日由行政院人事行政總處年度辦公日曆校對；年度自動任務負責續補。
YEARLY_HOLIDAYS = {
    2026: {
        date(2026, 2, 16): "除夕",
        date(2026, 2, 17): "春節",
        date(2026, 6, 19): "端午節",
        date(2026, 9, 25): "中秋節",
    },
    2027: {
        date(2027, 2, 5): "除夕",
        date(2027, 2, 6): "春節",
        date(2027, 6, 9): "端午節",
        date(2027, 9, 15): "中秋節",
    },
}

FIXED_HOLIDAYS = {
    (1, 1): "元旦", (2, 28): "和平紀念日", (4, 4): "兒童節",
    (5, 1): "勞動節", (8, 8): "父親節", (9, 28): "教師節",
    (10, 10): "國慶日", (10, 25): "臺灣光復紀念日", (12, 25): "行憲紀念日",
}

HOLIDAY_MESSAGES = {
    "除夕": "除夕平安，祝您今晚團聚暖暖、心也安安 🧧",
    "春節": "新年快樂！祝您新的一年平安順心、好事一路發生 🧧",
    "母親節": "母親節快樂，祝每一份照顧與牽掛都被溫柔接住 💐",
    "父親節": "父親節快樂，祝爸爸與家人健康平安、天天安心 💛",
    "端午節": "端午安康，祝您與家人平安順心 🍃",
    "中秋節": "中秋愉快，祝您與家人團圓安心、月圓心也暖 🌕",
}


def holiday_name(day: date) -> str | None:
    # 臺灣母親節：五月第二個星期日。
    if day.month == 5 and day.weekday() == 6 and 8 <= day.day <= 14:
        return "母親節"
    return cached_holiday(day) or YEARLY_HOLIDAYS.get(day.year, {}).get(day) or FIXED_HOLIDAYS.get((day.month, day.day))


def period_greeting(now: datetime | None = None) -> str:
    current = now.astimezone(TAIPEI) if now else datetime.now(TAIPEI)
    hour = current.hour
    if 5 <= hour < 11:
        return "早安！今天先慢慢來，我在這裡陪您把需要的事整理好 ☀️"
    if 11 <= hour < 14:
        return "午安！如果剛好在忙午餐，也可以把問題先交給我 🍱"
    if 14 <= hour < 18:
        return "下午好！我在線上，陪您把照護或產品問題一件件理清楚 ☕"
    if 18 <= hour < 22:
        return "晚上好！一天辛苦了，現在可以慢慢說，我陪您一起看 🌙"
    if hour >= 22:
        return "夜深了還在線上，辛苦了；問題不用急，我陪您慢慢整理 🍜"
    return "這個時間還醒著不容易，先放輕一點說，我在這裡 🌟"


def contextual_greeting(now: datetime | None = None) -> str:
    current = now.astimezone(TAIPEI) if now else datetime.now(TAIPEI)
    holiday = holiday_name(current.date())
    holiday_text = HOLIDAY_MESSAGES.get(holiday, f"今天是{holiday}，祝您假日愉快 🎈" if holiday else "")
    if not holiday_text:
        return period_greeting(current)
    # 節日句已帶一個情境表情；時段句移除尾端表情，避免同一回答堆疊圖示。
    period = period_greeting(current).rsplit(" ", 1)[0]
    return f"{holiday_text}\n{period}"
