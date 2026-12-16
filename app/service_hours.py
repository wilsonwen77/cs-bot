"""人工客服營業時間模型；所有判斷固定使用台北時區。

設計理由（團隊 2026-09-02 指示「假設一個正常上班族客服」）：
機器人以前會說「幫您轉真人客服」，但夜裡、週末、國定假日其實沒有任何人
會接手。這個模組把「客服是一位正常上班族」寫成可設定的模型，讓對話端
能在非服務時間**改口說實話**，而不是讓顧客空等。

預設值＝台灣一般上班族作息：
  - 週一至週五（週六、週日不上班）
  - 09:00 上班、18:00 下班
  - 12:00–13:00 午休（真人會離開座位，這段不算在線）
  - 行政院行事曆的國定假日不上班（沿用既有 taiwan_calendar 快取）

所有欄位都存在 `tenants.settings` JSONB 的 `service_hours` 鍵底下，
**不寫死在字串裡**，也不需要資料庫遷移；沒設定的租戶自動吃預設值。
範例：
    {"service_hours": {
        "weekdays": [1, 2, 3, 4, 5],        # ISO：1=週一 … 7=週日
        "open": "09:00",
        "close": "18:00",
        "breaks": [["12:00", "13:00"]],     # 午休；可放多段，也可留空陣列
        "closed_dates": ["2026-12-31"],     # 品牌自訂的公休日
        "respect_public_holidays": true,
        "utc_offset_hours": 8
    }}
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

logger = logging.getLogger(__name__)

# 台灣自 1979 年起不使用日光節約時間；固定 UTC+8 可避免 Windows
# 未安裝 IANA tzdata 時整個客服 API 無法啟動。同理，租戶要調時區是給
# `utc_offset_hours` 數字，而不是 IANA 名稱——沒有 tzdata 也一定算得出來。
TAIPEI = timezone(timedelta(hours=8), name="Asia/Taipei")
PRESENCE_TTL_SECONDS = 30

TENANT_SETTINGS_KEY = "service_hours"

DEFAULT_SERVICE_HOURS: dict = {
    "weekdays": [1, 2, 3, 4, 5],
    "open": "09:00",
    "close": "18:00",
    "breaks": [["12:00", "13:00"]],
    "closed_dates": [],
    "respect_public_holidays": True,
    "utc_offset_hours": 8,
}

# 舊呼叫端沿用的常數（預設班表的上下班時間）。
OPEN_AT = time(9, 0)
CLOSE_AT = time(18, 0)

_WEEKDAY_NAMES = {1: "週一", 2: "週二", 3: "週三", 4: "週四",
                  5: "週五", 6: "週六", 7: "週日"}
# 往前找下一個上班時刻最多掃這麼多天。連假加上品牌公休不會超過兩週；
# 掃不到就代表這個班表根本沒有上班日，此時寧可不給時間點也不要瞎掰。
_LOOKAHEAD_DAYS = 30


def _parse_time(raw, fallback: time) -> time:
    """"09:00" → time(9, 0)。格式壞掉就退回預設，不讓爛設定變成「全天有人」。"""
    if isinstance(raw, str):
        parts = raw.strip().split(":")
        if len(parts) == 2 and all(p.strip().isdigit() for p in parts):
            hour, minute = int(parts[0]), int(parts[1])
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return time(hour, minute)
    if raw is not None:
        logger.warning("service_hours 時間設定無法解析（%r），沿用預設 %s", raw, fallback)
    return fallback


@dataclass(frozen=True)
class ServiceHours:
    """一位客服的班表。純資料 + 純函式，時間一律由外部傳入，方便測試。"""

    weekdays: tuple[int, ...]
    open_at: time
    close_at: time
    breaks: tuple[tuple[time, time], ...]
    closed_dates: frozenset[str]
    respect_public_holidays: bool
    tz: timezone

    # ---------------- 基本判斷 ----------------

    def is_working_day(self, day: date, holidays: dict | None = None) -> bool:
        if day.isoweekday() not in self.weekdays:
            return False
        if day.isoformat() in self.closed_dates:
            return False
        if self.respect_public_holidays and self._holiday_name(day, holidays):
            return False
        return True

    def windows(self, day: date, holidays: dict | None = None) -> list[tuple[time, time]]:
        """把 [上班, 下班) 依午休切成幾段實際在線的區間。"""
        if not self.is_working_day(day, holidays):
            return []
        segments = [(self.open_at, self.close_at)]
        for pause_start, pause_end in self.breaks:
            nxt: list[tuple[time, time]] = []
            for start, end in segments:
                if pause_end <= start or pause_start >= end:
                    nxt.append((start, end))
                    continue
                if start < pause_start:
                    nxt.append((start, pause_start))
                if pause_end < end:
                    nxt.append((pause_end, end))
            segments = nxt
        return [(s, e) for s, e in segments if s < e]

    def is_open(self, now: datetime | None = None) -> bool:
        local = self._local(now)
        clock = local.time().replace(tzinfo=None)
        return any(start <= clock < end for start, end in self.windows(local.date()))

    def next_open_at(self, now: datetime | None = None) -> datetime | None:
        """下一個真的有人在座位上的時刻；找不到回 None（不硬掰一個時間）。"""
        local = self._local(now)
        holidays = self._holiday_cache()
        for offset in range(_LOOKAHEAD_DAYS + 1):
            day = local.date() + timedelta(days=offset)
            for start, _end in self.windows(day, holidays):
                candidate = datetime.combine(day, start, tzinfo=self.tz)
                if candidate > local:
                    return candidate
        return None

    # ---------------- 對顧客的說法 ----------------

    def describe(self) -> str:
        days = _describe_weekdays(self.weekdays)
        if not days:
            return "目前未設定人工服務時間"
        text = f"{days} {_hhmm(self.open_at)}–{_hhmm(self.close_at)}"
        if self.breaks:
            pauses = "、".join(f"{_hhmm(s)}–{_hhmm(e)}" for s, e in self.breaks)
            text += f"（{pauses} 午休）"
        return text

    def next_open_text(self, now: datetime | None = None) -> str:
        target = self.next_open_at(now)
        if target is None:
            return ""
        local = self._local(now)
        delta_days = (target.date() - local.date()).days
        clock = _hhmm(target.time())
        if delta_days == 0:
            return f"今天 {clock}"
        if delta_days == 1:
            return f"明天 {clock}"
        return f"{target.month}/{target.day}（{_WEEKDAY_NAMES[target.isoweekday()]}）{clock}"

    # ---------------- 內部 ----------------

    def _local(self, now: datetime | None) -> datetime:
        if now is None:
            return _clock(self.tz)
        if now.tzinfo is None:
            # 沒帶時區的 datetime 視為台北當地時間；靜靜當成 UTC 會整整差八小時。
            return now.replace(tzinfo=self.tz)
        return now.astimezone(self.tz)

    def _holiday_cache(self) -> dict:
        if not self.respect_public_holidays:
            return {}
        return _holidays()

    def _holiday_name(self, day: date, holidays: dict | None) -> str | None:
        cache = self._holiday_cache() if holidays is None else holidays
        return cache.get(day.year, {}).get(day.isoformat())


def _clock(tz: timezone) -> datetime:
    """唯一取得「現在」的地方。

    通道層沒有辦法把時間參數傳到每一個角落，所以留一個接縫：測試要模擬
    半夜或假日，patch 這一個函式就好，不必去戳 datetime 模組。
    """
    return datetime.now(tz)


_HOLIDAY_MEMO: tuple[tuple, dict] = ((), {})


def _holidays() -> dict[int, dict[str, str]]:
    """國定假日快取。每則訊息都會判一次服務時間，不能每次重讀整份 JSON。"""
    global _HOLIDAY_MEMO
    try:
        from .taiwan_calendar import CACHE_PATH, load_cache
        stat = CACHE_PATH.stat()
        key = (stat.st_mtime_ns, stat.st_size)
        if _HOLIDAY_MEMO[0] == key:
            return _HOLIDAY_MEMO[1]
        loaded = load_cache()
        _HOLIDAY_MEMO = (key, loaded)
        return loaded
    except Exception:
        # 行事曆檔案缺失或壞掉時降級成「照常上班」，不讓整條客服流程掛掉。
        logger.debug("國定假日快取不可用，本次判斷不套用國定假日", exc_info=True)
        return {}


def _hhmm(value: time) -> str:
    return f"{value.hour:02d}:{value.minute:02d}"


def _describe_weekdays(weekdays: tuple[int, ...]) -> str:
    if not weekdays:
        return ""
    ordered = sorted(set(weekdays))
    if len(ordered) > 1 and ordered == list(range(ordered[0], ordered[-1] + 1)):
        return f"{_WEEKDAY_NAMES[ordered[0]]}至{_WEEKDAY_NAMES[ordered[-1]]}"
    return "、".join(_WEEKDAY_NAMES[d] for d in ordered)


def resolve_service_hours(tenant=None) -> ServiceHours:
    """把租戶設定疊在預設班表上。任何一格壞掉只退回那一格的預設值。"""
    raw = {}
    if tenant is not None:
        source = getattr(tenant, "settings", None)
        if isinstance(source, dict):
            candidate = source.get(TENANT_SETTINGS_KEY)
            if isinstance(candidate, dict):
                raw = candidate
            elif candidate is not None:
                logger.warning("租戶 %s 的 service_hours 設定不是物件，沿用預設班表",
                               getattr(tenant, "slug", "?"))

    weekdays = raw.get("weekdays", DEFAULT_SERVICE_HOURS["weekdays"])
    try:
        parsed_days = tuple(sorted({int(d) for d in weekdays if 1 <= int(d) <= 7}))
    except (TypeError, ValueError):
        logger.warning("service_hours.weekdays 設定無法解析（%r），沿用預設", weekdays)
        parsed_days = tuple(DEFAULT_SERVICE_HOURS["weekdays"])

    open_at = _parse_time(raw.get("open"), OPEN_AT)
    close_at = _parse_time(raw.get("close"), CLOSE_AT)
    if close_at <= open_at:
        logger.warning("service_hours 下班時間不晚於上班時間（%s→%s），沿用預設",
                       open_at, close_at)
        open_at, close_at = OPEN_AT, CLOSE_AT

    breaks: list[tuple[time, time]] = []
    raw_breaks = raw.get("breaks", DEFAULT_SERVICE_HOURS["breaks"])
    if isinstance(raw_breaks, (list, tuple)):
        for item in raw_breaks:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                start = _parse_time(item[0], time(12, 0))
                end = _parse_time(item[1], time(13, 0))
                if start < end:
                    breaks.append((start, end))
    else:
        logger.warning("service_hours.breaks 設定無法解析（%r），沿用預設", raw_breaks)
        breaks = [(time(12, 0), time(13, 0))]

    raw_closed = raw.get("closed_dates", [])
    if not isinstance(raw_closed, (list, tuple)):
        logger.warning("service_hours.closed_dates 設定無法解析（%r），視為沒有公休日", raw_closed)
        raw_closed = []
    closed = frozenset(str(d).strip() for d in raw_closed if str(d).strip())

    offset = raw.get("utc_offset_hours", DEFAULT_SERVICE_HOURS["utc_offset_hours"])
    try:
        offset = float(offset)
        tz = TAIPEI if offset == 8 else timezone(timedelta(hours=offset))
    except (TypeError, ValueError):
        logger.warning("service_hours.utc_offset_hours 設定無法解析（%r），沿用 UTC+8", offset)
        tz = TAIPEI

    return ServiceHours(
        weekdays=parsed_days,
        open_at=open_at,
        close_at=close_at,
        breaks=tuple(sorted(breaks)),
        closed_dates=closed,
        respect_public_holidays=bool(raw.get(
            "respect_public_holidays", DEFAULT_SERVICE_HOURS["respect_public_holidays"])),
        tz=tz,
    )


# ---------------- 對外 API ----------------

def is_human_service_open(now: datetime | None = None, tenant=None) -> bool:
    """該租戶此刻是否真的有人在上班（含午休、國定假日、品牌公休）。"""
    return resolve_service_hours(tenant).is_open(now)


def offline_notice(now: datetime | None = None, tenant=None) -> str:
    """非服務時間要對顧客講的實話：不假裝有人，並給出下一個上班時間點。"""
    hours = resolve_service_hours(tenant)
    when = hours.next_open_text(now)
    # 用「下一次服務時間：」帶出時間，「今天 13:00」和「9/7（週一）09:00」
    # 接在冒號後面都通順，不會出現「在 今天」這種卡住的斷句。
    tail = (f"下一次服務時間：{when}。客服上班後會回覆您。" if when
            else "目前沒有排定的服務時間，客服恢復服務後會回覆您。")
    return ("現在是非服務時間，客服人員不在線上。\n"
            f"人工服務時間：{hours.describe()}\n"
            f"{tail}")


def welcome_notice(now: datetime | None = None, tenant=None) -> str:
    """打招呼時要不要先講「現在只有智能客服」。服務時間內不加話。

    2026-09-09 團隊：「要告訴可能客人現在是下班時間，只有智能客服為大家服務。」

    在這之前，非服務時間這件事**只有在顧客主動要求真人時才會被說出來**
    （`offer_notice`）。單純來問問題的顧客，從頭到尾不會知道現在沒有人上班——
    他看到的每一則都掛著「目前狀態：智能客服」，但那句話沒有說**為什麼**，
    也沒有說真人**幾點回來**。等他真的需要人的時候才發現，那時已經晚了。

    為什麼不用 `offline_notice` 原文：那是三行、給「已經在要求真人」的人看的，
    接在招呼語前面會把歡迎詞壓下去。這裡只留最可行動的一句——
    現在誰在服務、下一次真人什麼時候在。班表細節等他真的要找人時再說。
    """
    hours = resolve_service_hours(tenant)
    if hours.is_open(now):
        return ""
    when = hours.next_open_text(now)
    tail = f"真人客服下一次服務時間是{when}。" if when else "真人客服恢復服務後會接手。"
    return f"現在是非服務時間，由智能客服為您服務。{tail}"


def offer_notice(now: datetime | None = None, tenant=None) -> str:
    """提議轉真人之前要不要先講實話：服務時間內不加話，非服務時間加一段。

    這裡只看班表、不看在線人數：提議階段還沒有工單，顧客要知道的是
    「現在到底有沒有人上班」，而不是「這一秒有幾個 session 在線」。
    """
    return "" if resolve_service_hours(tenant).is_open(now) else offline_notice(now, tenant)


def handoff_reply_notice(now: datetime | None = None, tenant=None) -> str:
    """工單成立後的回覆承諾。服務時間內照舊講法，非服務時間必須改口。"""
    hours = resolve_service_hours(tenant)
    if hours.is_open(now):
        return "客服人員看到後會接續處理"
    when = hours.next_open_text(now)
    if not when:
        return "現在是非服務時間，客服恢復服務後會回覆您"
    # 班表已在 offline_notice 講過一次，這裡只給最可行動的那個時間點。
    return f"現在是非服務時間，下一次服務時間：{when}，客服上班後會回覆您"


def summarize_service_status(online_agents: int = 0, busy_agents: int = 0,
                             now: datetime | None = None, tenant=None) -> dict:
    """把已過期心跳排除後的計數轉成顧客端契約。"""
    hours = resolve_service_hours(tenant)
    opened = hours.is_open(now)
    next_open = hours.next_open_at(now)
    return {
        "is_open": opened,
        "agent_online": opened and online_agents > 0,
        "agent_busy": opened and online_agents == 0 and busy_agents > 0,
        "online_agents": online_agents if opened else 0,
        "timezone": str(hours.tz),
        "hours": hours.describe(),
        # 顧客端要能直接顯示「下次幾點有人」，而不是只看到一句「非服務時間」。
        "next_open_at": next_open.isoformat() if next_open else "",
        "next_open_text": hours.next_open_text(now),
        "offline_notice": "" if opened else offline_notice(now, tenant),
    }


async def service_status(pool, tenant_id: int, now: datetime | None = None,
                         tenant=None) -> dict:
    """資料庫不可用時 fail closed，不讓顧客空等不存在的客服。"""
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT count(*) FILTER (WHERE status = 'online') AS online_agents,
                       count(*) FILTER (WHERE status = 'busy') AS busy_agents
                  FROM agent_presence
                 WHERE tenant_id = $1
                   AND last_seen_at >= NOW() - ($2 * INTERVAL '1 second')
                """, tenant_id, PRESENCE_TTL_SECONDS,
            )
        return summarize_service_status(
            int(row["online_agents"] or 0), int(row["busy_agents"] or 0), now, tenant
        )
    except Exception:
        return summarize_service_status(now=now, tenant=tenant)
