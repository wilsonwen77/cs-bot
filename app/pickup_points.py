"""代購點／取貨據點：回答「哪裡可以拿貨」「你們在哪」「離我最近的是哪一個」。

三種查詢，對應顧客真的會問的三種問法：

    list_points     「你們有哪些據點」          → 全部（照排序）
    search_points   「台中有嗎」「新光那家」    → 地區名／店名關鍵字
    nearest_points  （顧客直接傳一個位置訊息）  → 最近的 N 個

=========================================================== 距離：為什麼是 Haversine

`nearest_points` 用 Haversine 公式在 Python 裡算直線距離，**刻意不引入 PostGIS**。

理由：這個專案沒有 PostGIS，而為了一個「最近的三個點」的查詢去裝一個擴充套件，
代價是每一台開發機、測試庫與正式庫都得先裝好它才跑得起來——包括
tests/db_isolated_schema.py 那個用完就丟的 schema。一個查詢換整條部署鏈的
前置條件，不划算。

代價寫在這裡，因為總有一天會有人撞到：

  1. **直線不是路。** Haversine 算的是地球表面兩點的大圓距離。一條河、
     一條高速公路、一個單行道系統都不在它的計算裡。「最近的點」有可能
     實際上要繞 20 分鐘，而排第二近的走路 5 分鐘就到。顧客在市區尤其容易
     感覺得出來。
  2. **它是球面近似。** 地球是扁的，Haversine 當它是正球，誤差約 0.5%。
     在台灣的尺度（幾公里到幾百公里）這個誤差遠小於「直線 vs 實際路徑」
     的落差，所以不是這裡的主要問題。
  3. **沒有索引，是全掃。** 每次查詢會把該品牌所有有座標的據點讀進來算一遍。
     一個品牌幾十到幾百個點沒有問題（那是一次幾毫秒的算術）。

什麼時候這個取捨就不夠用了，換句話說什麼時候該換 PostGIS／earthdistance：

  * 單一品牌的據點成長到數千個，或要跨品牌做全域搜尋（那時全掃會變成瓶頸）；
  * 要回答「方圓 3 公里內有幾個」這種**半徑查詢**（需要空間索引才有意義）；
  * 顧客要看的是**車程／步行時間**而不是直線距離（那需要的其實不是 PostGIS，
    是路網服務，例如 Google Directions——這是另一個等級的決定，要花錢）。

在那之前，「直線最近的三個點，附地址與電話」已經回答了顧客真正在問的問題。

=========================================================== 營業時間：本刀的取捨

完整理由寫在 sql/038-pickup-points.sql 的欄位註解裡（那裡才是資料形狀的家）。
摘要：**hours_text 是主、hours(JSONB) 是選填的附加品**。

  * 顧客看到的營業時間永遠是 hours_text 那一句人寫的話；
  * 「現在有沒有開」由選填的 hours 回答，形狀完全沿用 app/service_hours.py
    （它已經處理過午休切段、國定假日、台北時區、設定壞掉退回預設）；
  * 沒填 hours 時 `is_open_now()` 回 **None＝不知道**，不猜。
    這是整段設計裡最重要的一行：對「現在有沒有開」這個問題，
    猜錯的代價是顧客白跑一趟，而「我不確定，這是他們的營業時間與電話」
    從來沒有害過任何人。

=========================================================== 接線位置

顧客傳位置訊息時要走到這裡。目前 app/channels/line_channel.py 收到非文字訊息
只回一句提示（`message_type != "text"` 那個分支，約 566–579 行，
`_non_text_notice`）。要接的話是在那個分支裡多一段：

    if message_type == "location":
        msg = event["message"]                      # 帶 latitude / longitude
        points = await nearest_points(pool, tenant.id,
                                      msg["latitude"], msg["longitude"])
        reply(token, format_points(points, with_distance=True), access_token)

那個檔案不屬於本刀，所以這裡只把函式做好、位置寫清楚。
"""
from __future__ import annotations

import json
import logging
import math
import re
from types import SimpleNamespace

from . import service_hours

logger = logging.getLogger(__name__)

# 平均地球半徑（IUGG 定義的 R1）。用公里，因為顧客看得懂的單位是公里。
EARTH_RADIUS_KM = 6371.0088

# 一次最多回幾個點。位置訊息的回覆是要在手機上一眼看完的，
# 給十個點等於沒有回答「最近的是哪一個」。
DEFAULT_NEAREST = 3
# 列表與搜尋的上限。據點不是會員，一個品牌不會有上萬個；
# 這個數字是煞車而不是分頁——真的超過就代表該做搜尋而不是列全部。
MAX_ROWS = 200


class PickupPointError(ValueError):
    """查詢的前提不成立（座標不合法、關鍵字空白等）——當場退件。

    尤其是座標：靜靜把壞座標當成 (0, 0) 會回一組「離幾內亞灣最近」的據點，
    而那個答案看起來跟正確答案一樣理直氣壯。
    """


# --------------------------------------------------------------------- 距離

def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """兩點之間的大圓距離（公里）。純函式，不碰資料庫，方便單獨測。

    近似與限制見模組開頭；這裡只講一個實作細節：用 asin(sqrt(a)) 而不是
    acos，因為兩點很近時 acos 的浮點誤差會放大到公尺等級——而「很近」
    正是這個函式最常被問到的情境（同一條街上的兩個據點）。
    """
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = phi2 - phi1
    d_lambda = math.radians(lon2 - lon1)
    a = (math.sin(d_phi / 2) ** 2
         + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2)
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def _check_coords(latitude, longitude) -> tuple[float, float]:
    try:
        lat, lon = float(latitude), float(longitude)
    except (TypeError, ValueError) as exc:
        raise PickupPointError(f"座標不是數字：({latitude!r}, {longitude!r})。") from exc
    if math.isnan(lat) or math.isnan(lon):
        raise PickupPointError("座標是 NaN，算不出距離。")
    if not -90 <= lat <= 90 or not -180 <= lon <= 180:
        raise PickupPointError(
            f"座標超出範圍：({lat}, {lon})。緯度要在 ±90、經度要在 ±180。"
            "最常見的原因是經緯度寫反了。")
    return lat, lon


def rank_by_distance(points, latitude, longitude, *,
                     limit: int = DEFAULT_NEAREST) -> list[dict]:
    """把據點依離指定座標的距離排序，取前 N 個，每筆多一個 distance_km。

    純函式（不碰資料庫），所以「排序對不對」這件事驗得起來，不必先有一個
    資料庫和一組假資料。

    沒有座標的據點**直接跳過**而不是排到最後：它們不是「比較遠」，
    是「不知道多遠」，混在一個叫做「離你最近」的清單裡就是在騙人。
    這些點仍然出現在 list_points 與 search_points 裡。
    """
    if limit < 1:
        raise PickupPointError(f"limit 至少要 1，收到 {limit}。")
    origin_lat, origin_lon = _check_coords(latitude, longitude)
    ranked = []
    for point in points or ():
        lat, lon = point.get("latitude"), point.get("longitude")
        if lat is None or lon is None:
            continue
        item = dict(point)
        item["distance_km"] = haversine_km(origin_lat, origin_lon, float(lat), float(lon))
        ranked.append(item)
    # 距離相同時用 sort_order 再用 id 決勝：純粹按距離排的話，兩個同址據點
    # （同一棟樓的兩個櫃位）每次查詢的先後可能不一樣，而不穩定的順序
    # 會讓「顧客上次看到的第一個」跟這次不同。
    ranked.sort(key=lambda p: (p["distance_km"], p.get("sort_order", 0), p.get("id", 0)))
    return ranked[:limit]


# --------------------------------------------------------------- 現在有沒有開

def is_open_now(point: dict, now=None) -> bool | None:
    """這個據點現在開著嗎？沒有結構化班表就回 **None＝不知道**，絕不猜。

    班表的解析整份交給 app/service_hours.resolve_service_hours：那裡已經
    處理過午休切段、國定假日、台北時區，以及「某一格設定壞掉就只退回
    那一格的預設」。這裡只負責把據點的 hours 包成它認得的形狀。

    ⚠️ 沿用 service_hours 有一個內建的後果要知道：它對讀不懂的欄位是
    **退回預設值**（週一至五 09–18），而不是拒絕。對客服班表來說那是對的
    （總比整條客服流程掛掉好），對門市來說那代表一份亂填的 hours 會讓我們
    回答「現在有開」而其實沒有。所以真正的保護是上面那一句：
    hours 是 NULL 就回 None。有填 hours 就代表有人為它負責。
    """
    raw = point.get("hours")
    if isinstance(raw, str):
        # asyncpg 預設把 jsonb 讀成字串（同 app/broadcast.py 對 messages 的處理）。
        try:
            raw = json.loads(raw)
        except ValueError:
            logger.warning("據點 %s 的 hours 不是合法 JSON，視為沒有班表",
                           point.get("slug") or point.get("id"))
            return None
    if not isinstance(raw, dict) or not raw:
        return None
    shim = SimpleNamespace(settings={service_hours.TENANT_SETTINGS_KEY: raw},
                           slug=f"pickup:{point.get('slug') or point.get('id')}")
    return service_hours.resolve_service_hours(shim).is_open(now)


# ------------------------------------------------- 班表：讓兩個欄位只有一份輸入
#
# sql/038 的取捨是「hours_text 是主、hours(JSONB) 是選填的附加品」，而它明白寫下
# 那個取捨的代價：**兩欄會漂移**——文字寫 09:00-18:00、JSONB 寫 10:00-19:00，
# 顧客看到的是前者，「現在有沒有開」算的是後者，而且沒有人會發現。
#
# 後台（app/admin_catalog.py）收掉這個代價的方式不是再加一條「請填一致」的規則，
# 而是**不給人漂移的機會**：表單只收一份班表，`hours_from_schedule` 把它變成
# JSONB，`describe_hours` 把同一份 JSONB 講成那句人看的話。兩欄同源，
# 寫進去的那一刻就一致，之後也沒有一個介面可以只改其中一欄。
#
# 「每週三公休，其餘另行公告」這種結構化裝不下的句子怎麼辦？只填 hours_text、
# hours 留 NULL。那時 `is_open_now` 回 None＝不知道——那是這份設計裡本來就備好的
# 安全值，不是缺漏。逼人為了填表而編一份不準的班表，才是真的有害。
#
# 已經漂移的舊資料（或從別的路徑寫進來的）不會自動被修好，交給 `hours_drift`
# 在後台當場講出來：安靜地幫人選一邊，等於替一個沒有人核可過的營業時間背書。

_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def _clock_text(value, what: str) -> str:
    text = str(value or "").strip()
    if not _HHMM_RE.match(text):
        raise PickupPointError(f"{what}要填 HH:MM 的 24 小時制時間，收到「{text}」。")
    return text


def _hours_dict(raw):
    """把 hours 欄位化成 dict；不是班表就回 None。

    asyncpg 沒註冊 jsonb codec 時讀回來的是字串（同 is_open_now 的處理）。
    這裡刻意不共用 is_open_now 裡那一段：那一支是顧客路徑上的函式，
    本刀的規矩是不改既有函式的行為，寧可多這六行。
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    return raw if isinstance(raw, dict) and raw else None


def hours_from_schedule(*, weekdays, open_at, close_at,
                        break_start=None, break_end=None,
                        respect_public_holidays: bool = True,
                        utc_offset_hours: int = 8) -> dict:
    """後台表單的一組輸入 → app/service_hours.py 認得的班表。

    驗不過就當場退件，**不做「看不懂就用預設」**。這一點跟 service_hours 自己的
    態度相反是刻意的：那個模組對讀不懂的欄位退回預設值（週一至五 09–18），
    因為客服班表壞掉時「照預設跑」總比整條客服流程掛掉好。門市不是這樣——
    一份亂填的班表會讓我們回答顧客「現在有開」，而他撲了個空。
    所以壞掉的輸入要在**有人按下存檔的那一刻**被擋下來，那時候還有人改得動。
    """
    try:
        days = sorted({int(day) for day in (weekdays or ())})
    except (TypeError, ValueError) as exc:
        raise PickupPointError(f"營業日收到看不懂的值：{weekdays!r}。") from exc
    if not days or days[0] < 1 or days[-1] > 7:
        raise PickupPointError("營業日至少要選一天，而且只能是週一（1）到週日（7）。")

    opens = _clock_text(open_at, "開始營業時間")
    closes = _clock_text(close_at, "打烊時間")
    if opens >= closes:
        # 字串比對就夠了：HH:MM 的字典序等於時間序。
        raise PickupPointError(
            f"打烊時間（{closes}）要晚於開始營業時間（{opens}）。"
            "跨夜營業的據點請改用純文字填營業時間，這個班表格式表達不了跨夜。")

    hours = {"weekdays": days, "open": opens, "close": closes, "breaks": [],
             "closed_dates": [],
             "respect_public_holidays": bool(respect_public_holidays),
             "utc_offset_hours": int(utc_offset_hours)}

    if str(break_start or "").strip() or str(break_end or "").strip():
        start = _clock_text(break_start, "休息開始時間")
        end = _clock_text(break_end, "休息結束時間")
        if not opens <= start < end <= closes:
            raise PickupPointError(
                f"休息時間（{start}–{end}）要落在營業時間（{opens}–{closes}）之內，"
                "而且開始要早於結束。")
        hours["breaks"] = [[start, end]]
    return hours


def schedule_fields(hours) -> dict:
    """把班表拆回後台表單上的那幾格；沒有班表就給一組預設值。

    存在的理由是「表單的欄位長相」這件事只該有一份定義。放在這裡而不是後台，
    是因為它必須跟 `hours_from_schedule` 對稱——一個拆、一個組，兩者放在
    同一個檔案裡，改了一邊漏改另一邊就會當場看出來。

    預設值刻意是週一至五 09:00–18:00 而不是空白：空白的表單會讓大部分人
    直接跳去用純文字，於是「現在有沒有開」永遠答不出來——而那正是
    這兩個欄位存在的理由。
    """
    raw = _hours_dict(hours) or {}
    days = raw.get("weekdays")
    if not isinstance(days, (list, tuple)) or not days:
        days = [1, 2, 3, 4, 5]
    breaks = raw.get("breaks")
    first = breaks[0] if isinstance(breaks, (list, tuple)) and breaks else ()
    if not isinstance(first, (list, tuple)) or len(first) < 2:
        first = ()

    def _text(value, fallback: str) -> str:
        return value if isinstance(value, str) and value.strip() else fallback

    return {
        "weekdays": [int(d) for d in days if isinstance(d, int)] or [1, 2, 3, 4, 5],
        "open": _text(raw.get("open"), "09:00"),
        "close": _text(raw.get("close"), "18:00"),
        "break_start": str(first[0]) if first else "",
        "break_end": str(first[1]) if first else "",
    }


def describe_hours(hours) -> str:
    """同一份結構化班表，講成要印給顧客看的那一句話。沒有班表回空字串。

    走 `service_hours.ServiceHours.describe()` 而不自己排版：那句話的長相
    （「週一至週五 09:00–18:00（12:00–13:00 午休）」）在客服時間那一側
    已經給顧客看了很久，同一個系統的兩個地方長得不一樣，只會讓人以為
    那是兩套東西。順帶一提，這也保證了 hours_text 與 hours 產生自同一份輸入。
    """
    raw = _hours_dict(hours)
    if raw is None:
        return ""
    shim = SimpleNamespace(settings={service_hours.TENANT_SETTINGS_KEY: raw},
                           slug="pickup:describe")
    return service_hours.resolve_service_hours(shim).describe()


def hours_drift(point: dict) -> str:
    """兩欄講的不是同一件事時，回一句警告；沒得比就回空字串。

    比對用「完全相等」而不是「差不多就好」：後台唯一會同時寫兩欄的路徑是
    `hours_from_schedule` ＋ `describe_hours`，它們產生的字必然一模一樣。
    所以「不相等」的意思很精確——**這兩欄不是同一次輸入產生的**，
    而那正是要講出來的事。

    只有 hours_text（純文字模式）不算漂移：那是設計裡合法的填法，
    此時 `is_open_now` 回「不知道」，沒有任何人被誤導。
    這裡也刻意不自動改寫任何一欄：安靜地幫人選一邊，等於替一個
    沒有人核可過的營業時間背書。要改，得由看得懂的人按下存檔。
    """
    text = (point.get("hours_text") or "").strip()
    generated = describe_hours(point.get("hours"))
    if not text or not generated or text == generated:
        return ""
    return (f"營業時間兩欄對不起來：顧客看到的是「{text}」，"
            f"而「現在有沒有開」是照「{generated}」算的。"
            "請重新存一次這個據點，讓兩欄回到同一份輸入。")


# --------------------------------------------------------------------- 顯示

def describe_point(point: dict, *, with_distance: bool = False) -> str:
    """一個據點的純文字說法。營業時間永遠印 hours_text 那一句人寫的話。

    刻意不在這裡把 is_open_now 的結果印出來：那是一個會過期的事實
    （顧客可能十分鐘後才看到訊息，也可能截圖轉給朋友），而地址與電話不會。
    要不要說「現在營業中」是回覆那一端當下的決定，不是這個格式化函式的。
    """
    lines = [(point.get("name") or "").strip()]
    if with_distance and point.get("distance_km") is not None:
        # 一位小數就夠了：0.8 公里與 0.83 公里對「要不要走過去」是同一個決定，
        # 而多出來的位數只是在假裝這個直線距離很精確（它不是，見模組開頭）。
        lines[0] += f"（約 {point['distance_km']:.1f} 公里）"
    if point.get("address"):
        lines.append(f"地址：{point['address']}")
    if point.get("phone"):
        lines.append(f"電話：{point['phone']}")
    if point.get("hours_text"):
        lines.append(f"營業時間：{point['hours_text']}")
    if point.get("note"):
        lines.append(str(point["note"]))
    return "\n".join(line for line in lines if line)


def format_points(points, *, with_distance: bool = False, empty_notice: str = "") -> str:
    """一組據點的純文字說法，中間空一行隔開。

    沒有據點時回一句實話而不是空字串：空字串送出去是一則空白訊息，
    顧客只會以為系統壞了（而且那還花掉一則額度）。
    """
    items = list(points or ())
    if not items:
        return empty_notice or "目前查不到可以取貨的據點，這邊幫您轉客服確認。"
    return "\n\n".join(describe_point(p, with_distance=with_distance) for p in items)


# --------------------------------------------------------------------- 資料層

# 每一句 SQL 自己帶 tenant_id 等值，不靠呼叫端記得帶（規矩見 app/segments.py
# 開頭）。據點會被印在訊息裡送給顧客，把隔壁品牌的地址與電話唸出去，
# 是同時得罪兩家客戶的一種錯。
_COLUMNS = ("id, tenant_id, slug, name, address, phone, hours_text, hours, "
            "latitude, longitude, note, sort_order, is_active")


def _clamp(limit: int) -> int:
    if limit < 1:
        raise PickupPointError(f"limit 至少要 1，收到 {limit}。")
    return min(limit, MAX_ROWS)


async def list_points(pool, tenant_id: int, *, include_inactive: bool = False,
                      limit: int = MAX_ROWS) -> list[dict]:
    """這個品牌的據點，照排序。預設只給啟用中的——
    停業的據點被列出來，顧客會白跑一趟。"""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""SELECT {_COLUMNS}
                  FROM pickup_points
                 WHERE tenant_id = $1
                   AND ($2 OR is_active)
                 ORDER BY sort_order, id
                 LIMIT $3""",
            tenant_id, include_inactive, _clamp(limit))
    return [dict(row) for row in rows]


async def get_point(pool, tenant_id: int, slug: str) -> dict | None:
    """單一據點。查不到回 None，讓呼叫端自己決定要說什麼
    （理由同 product_cards.get_product）。"""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT {_COLUMNS} FROM pickup_points WHERE tenant_id = $1 AND slug = $2",
            tenant_id, (slug or "").strip())
    return dict(row) if row else None


def _like_pattern(keyword: str) -> str:
    """把顧客打的字變成安全的 ILIKE 樣式。

    `%` 與 `_` 在 LIKE 裡是萬用字元。顧客打一個 `%`（在中文輸入法裡不難
    誤觸）會match到全部據點，而那看起來像功能正常。`\\` 要先跳脫，
    否則它自己會把後面那個字元的跳脫吃掉。
    """
    cleaned = (keyword or "").strip()
    if not cleaned:
        raise PickupPointError(
            "搜尋關鍵字是空的。空關鍵字會對到全部據點，而呼叫端多半以為它有在篩選。")
    for char in ("\\", "%", "_"):
        cleaned = cleaned.replace(char, f"\\{char}")
    return f"%{cleaned}%"


async def search_points(pool, tenant_id: int, keyword: str, *,
                        include_inactive: bool = False,
                        limit: int = MAX_ROWS) -> list[dict]:
    """依關鍵字找據點：地區名、路名、店名都吃同一句。

    為什麼名稱與地址一起比對，而不是分成兩個參數：顧客問「台中有嗎」時，
    「台中」可能在店名裡（台中旗艦店），也可能只在地址裡（台中市西屯區）。
    要求呼叫端先判斷這個字是地名還是店名，等於把猜測外包出去。
    """
    pattern = _like_pattern(keyword)
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""SELECT {_COLUMNS}
                  FROM pickup_points
                 WHERE tenant_id = $1
                   AND ($2 OR is_active)
                   AND (name ILIKE $3 ESCAPE '\\' OR address ILIKE $3 ESCAPE '\\')
                 ORDER BY sort_order, id
                 LIMIT $4""",
            tenant_id, include_inactive, pattern, _clamp(limit))
    return [dict(row) for row in rows]


async def nearest_points(pool, tenant_id: int, latitude, longitude, *,
                         limit: int = DEFAULT_NEAREST) -> list[dict]:
    """離這個座標最近的 N 個據點（顧客傳位置訊息時要走的那條路）。

    先驗座標再查資料庫：座標壞掉時我們要的是一個說得清楚的錯誤，
    而不是白跑一趟查詢再回一組離幾內亞灣最近的據點。

    排序在 Python 做而不是在 SQL：這樣「怎麼算距離」只有 `haversine_km`
    一份實作，測得到；寫成 SQL 就會變成資料庫裡一段沒有測試的三角函數，
    而且與這裡的版本遲早會漂移。代價是全掃（見模組開頭第 3 點）。
    """
    _check_coords(latitude, longitude)
    # 只撈有座標的：沒有座標的點不參與排名（理由見 rank_by_distance），
    # 在 SQL 就濾掉可以少讀一批用不到的列。
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""SELECT {_COLUMNS}
                  FROM pickup_points
                 WHERE tenant_id = $1
                   AND is_active
                   AND latitude IS NOT NULL
                   AND longitude IS NOT NULL
                 ORDER BY sort_order, id
                 LIMIT $2""",
            tenant_id, MAX_ROWS)
    return rank_by_distance([dict(row) for row in rows], latitude, longitude, limit=limit)


async def upsert_point(pool, *, tenant_id: int, slug: str, name: str, address: str,
                       phone: str | None = None, hours_text: str | None = None,
                       hours: dict | None = None, latitude=None, longitude=None,
                       note: str | None = None, sort_order: int = 100,
                       is_active: bool = True) -> int:
    """新增或更新一個據點，回傳 id。

    座標在寫入前先驗一次（兩個都給才驗）：sql/038 有 CHECK 兜底，但
    資料庫的錯誤訊息是英文的約束名稱，而這裡答得出「多半是經緯度寫反了」。
    """
    slug = (slug or "").strip()
    if not slug:
        raise PickupPointError("據點要有代號（slug）。")
    if not (name or "").strip():
        raise PickupPointError("據點要有名字。")
    if not (address or "").strip():
        raise PickupPointError(
            "據點要有地址。顧客拿著地址自己找得到，拿著座標不行。")
    if (latitude is None) != (longitude is None):
        raise PickupPointError(
            "經緯度要嘛都給、要嘛都不給。只有一半的座標會被當成 (0, 0)，"
            "那個點離所有人都一樣遠。")
    if latitude is not None:
        latitude, longitude = _check_coords(latitude, longitude)

    async with pool.acquire() as conn:
        return await conn.fetchval(
            """INSERT INTO pickup_points
                      (tenant_id, slug, name, address, phone, hours_text, hours,
                       latitude, longitude, note, sort_order, is_active)
               VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8, $9, $10, $11, $12)
               ON CONFLICT (tenant_id, slug) DO UPDATE
                  SET name = EXCLUDED.name, address = EXCLUDED.address,
                      phone = EXCLUDED.phone, hours_text = EXCLUDED.hours_text,
                      hours = EXCLUDED.hours, latitude = EXCLUDED.latitude,
                      longitude = EXCLUDED.longitude, note = EXCLUDED.note,
                      sort_order = EXCLUDED.sort_order, is_active = EXCLUDED.is_active,
                      updated_at = NOW()
                WHERE pickup_points.tenant_id = $1
               RETURNING id""",
            tenant_id, slug, name.strip(), address.strip(),
            (phone or "").strip() or None, (hours_text or "").strip() or None,
            json.dumps(hours, ensure_ascii=False) if hours else None,
            latitude, longitude, (note or "").strip() or None, sort_order, is_active)


async def set_active(pool, tenant_id: int, slug: str, is_active: bool) -> bool:
    """啟用／停業。回傳有沒有真的動到一列（理由同 product_cards.set_active）。"""
    async with pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE pickup_points SET is_active = $3, updated_at = NOW()"
            " WHERE tenant_id = $1 AND slug = $2",
            tenant_id, (slug or "").strip(), is_active)
    return result.rsplit(" ", 1)[-1] != "0"
