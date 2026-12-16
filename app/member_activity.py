"""顧客行為事件的接線層：把「顧客做了什麼」變成會員時間軸上的一筆事件。

為什麼要有這一層，而不是讓各處自己呼叫 members.record_event()：

    app/members.py 提供的是「記一件事」的通用動作，它不知道 postback 長什麼樣、
    不知道表單 slug 要怎麼變成 source、也不知道認不出人的點擊該不該記。
    那些是**各種顧客行為各自的規矩**，而規矩散在四個呼叫端就會長出四種寫法——
    LINE 那邊記成 'menu:product'、後台記成 'menu_product'，
    然後貼標規則對得到一半的人，而沒有人看得出來少的是哪一半。
    這個模組讓「一種行為只有一種 source 寫法」有個唯一的定義處。

為什麼 menu_click 是這裡面最值錢的一種（規格 §4）：

    顧客點圖文選單或卡片按鈕走的是 postback，我們用 Reply 回應**完全不計費**；
    也就是說這條興趣訊號的邊際成本是零。而「他點過什麼」不必再加工，
    本身就是規格 §4 十一條自動貼標條件裡最直接的一條——
    member_tags.apply_rule(event_type='menu_click', event_source='menu:<按鈕>')
    現在就能把「按了這一顆的人」回溯貼成標籤（只帶 event_type 貼到的是
    「按過任何一顆的人」——2026-09-07 之前這句話沒寫清楚，讓人以為有分鈕的能力）。
    反過來說：今天沒把這個 postback 記下來，明天寫再好的貼標規則也補不回來，
    因為那個「他點過」的瞬間已經過去了。三種事件都是同一個道理。

錯誤處理沿用 app/members.py 的取捨（旁路吞例外）：

    這三個函式全部掛在顧客等待中的路徑上——按了選單、送出表單、點了連結。
    記不起來是我們的損失，讓顧客卡住是顧客的損失，哪一邊該吃虧很清楚。
    所以寫入失敗只留 warning、回一個「沒記成」的結果，不往上拋。
    地基是否健在由日檢負責喊（scripts/daily_health_check.py），不靠這裡拋例外。
    唯一的例外是 suggest_next_action()——它不碰資料庫，是純函式。

刻意**不** import app.forms：
    表單那條線的接線點很可能就是 forms.submit() 自己，
    在這裡 import 回去會變成循環相依。kind／status 因此照收不驗，
    它們是我們自己程式碼傳進來的常數，不是顧客可控的輸入。
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import NamedTuple
from urllib.parse import parse_qsl

from app import members

logger = logging.getLogger(__name__)

# source 欄的前綴。三種行為各佔一個命名空間，理由是貼標規則與報表會用
# LIKE 'menu:%' 這種形狀去撈，前綴撞在一起就分不開了。
MENU_PREFIX = "menu:"
FORM_PREFIX = "form:"
LINK_PREFIX = "link:"

# 解析不出動作時的替代值。用一個看得見的字而不是空字串：
# source 是空的話，後台看到的是一片空白，分不出「沒解析出來」與「沒記到」。
UNKNOWN_ACTION = "unknown"

# 動作名稱的長度上限。source 是要被人手寫進貼標規則設定的字串，
# 太長就沒有人抄得對；而 postback data 是我們自己設定的，超過 40 字
# 代表那串 data 裡塞的是參數不是動作名。
MAX_ACTION = 40


# ------------------------------------------------------------ postback 解析
#
# postback data 的格式約定（本專案自訂，LINE 只規定它是一串字）：
#
#     action=product&id=insole      → source = 'menu:product'，params 全存進 payload
#     action=coupon                 → source = 'menu:coupon'
#     買鞋墊                         → source = 'menu:買鞋墊'（沒有 key=value 就整串當動作）
#
# 三條規則，順序就是優先序：
#   1. 含 '=' 就當查詢字串解析（parse_qsl，寬鬆模式，解不出來不會炸）。
#   2. 取 action（或簡寫 a）當動作；**只有動作進 source**，其餘參數進 payload。
#      為什麼不把 id 也塞進 source：貼標規則多半問的是「他點過商品類的按鈕嗎」，
#      而不是「他點過 insole 這一個」。要更細的條件時，payload 裡的參數還在，
#      規則可以再往下鑽——但 source 一旦長成 'menu:product:insole:2026'，
#      每一條規則都要去猜有幾層冒號。
#   3. 解不出動作就退化成整串原文。畸形的 data 多半是我們自己按鈕設錯了，
#      這時「原文」是唯一能讓人查出是哪顆按鈕的線索，比 'unknown' 有用得多。
#
# 動作名稱一律小寫、只留 [a-z0-9_.-] 與中文，其餘轉成 '-'。
# 為什麼要洗：source 會被貼到後台設定畫面、寫進 SQL 條件、印進報表，
# 裡面夾一個空白或引號，這三個地方會有三種不同的壞法。
_ACTION_KEYS = ("action", "a")
_UNSAFE_IN_ACTION = re.compile(r"[^a-z0-9_.\-一-鿿]+")


def _normalise_action(text: str) -> str:
    cleaned = _UNSAFE_IN_ACTION.sub("-", (text or "").strip().lower()).strip("-")
    return cleaned[:MAX_ACTION] or UNKNOWN_ACTION


def parse_postback(postback_data: str | None) -> tuple[str, dict]:
    """把一串 postback data 解析成 (source, payload)。**永遠不拋例外。**

    獨立成純函式而不是藏在 record_menu_click 裡，理由與 forms.validate_answers
    相同：這是整個模組唯一在解析外來字串的地方，要能被單獨測、單獨讀完。
    payload 一定帶原始字串 data——解析規則之後會改，而改完之後要能拿舊資料重跑。
    """
    raw = (postback_data or "").strip()
    params: dict[str, str] = {}
    if "=" in raw:
        # parse_qsl 的寬鬆模式：看不懂的片段直接跳過，不會拋。
        # keep_blank_values 讓 'action=' 這種空值也留下來，好讓人查得出是誰送的。
        params = dict(parse_qsl(raw, keep_blank_values=True))
    action = next((params[key] for key in _ACTION_KEYS if params.get(key)), "")
    return (MENU_PREFIX + _normalise_action(action or raw),
            {"data": raw, "params": params})


# ------------------------------------------------------------------ 選單點擊
async def record_menu_click(pool, *, tenant_id: int, channel: str,
                            external_user_id: str, postback_data: str,
                            channel_account_id: int = 0) -> int | None:
    """顧客點了圖文選單或卡片按鈕。回傳 member_id；沒記成回 None。

    走 members.record_event 而不是自己寫 SQL：點選單同時是「這個人還活著」的
    證據，而 record_event 的 upsert 會順手更新 last_seen_at——月活躍聯絡人是
    產業計價單位，漏更新等於低估自己的規模，也會讓這個人被誤判成該喚回。

    空的 postback_data 不記：LINE 規定 postback 一定帶 data，收到空的代表
    我們自己的按鈕設定漏填了。記下來只會在時間軸上長出一排 'menu:unknown'，
    而那排東西既不能貼標也查不出是哪顆按鈕——留 warning 讓人去修按鈕比較有用。
    """
    if not (postback_data or "").strip():
        logger.warning("收到沒有 data 的 postback tenant=%s channel=%s——按鈕設定漏填了",
                       tenant_id, channel)
        return None
    source, payload = parse_postback(postback_data)
    # source 同時會被 record_event 當成新會員的 join_source 候選，
    # 但那一欄是 COALESCE 只補空值的，而選單只有加好友之後才點得到——
    # 所以實務上永遠輪不到它去蓋掉真正的入口來源。
    return await members.record_event(
        pool, tenant_id=tenant_id, channel=channel,
        external_user_id=external_user_id, event_type=members.MENU_CLICK,
        source=source, payload=payload, channel_account_id=channel_account_id)


# --------------------------------------------------- 以 member_id 直接記事件
#
# members.py 的兩個入口都以 (tenant, channel, external_user_id) 定位人，
# 但表單與短網址這兩條路徑手上只有 member_id：表單是後台建的、回覆綁 member_id；
# 短網址的點擊是瀏覽器來的，認得出人的時候認到的也是 member_id。
# 硬要它們去湊出 external_user_id 等於多查一次資料庫，只為了讓下一句再查回來。
#
# channel 與 channel_account_id 從 members 那一列**查出來**而不是由呼叫端傳：
# 這個人屬於哪個通路、哪個官方帳號是會員表上的事實，讓呼叫端再說一次，
# 就是給了它說錯的機會，而說錯的後果是報表把事件算到別的官方帳號頭上。
#
# tenant_id 是可選的品牌牆，寫在 WHERE 裡而不是先查再比對（沿用 member_tags
# 的寫法）：帶了品牌而這個人不屬於它時，這句寫 0 列，呼叫端拿到 False，
# 「不是你的人」與「查無此人」對外是同一個結果。
_INSERT_EVENT_FOR_MEMBER = """
    INSERT INTO member_events (member_id, tenant_id, channel, channel_account_id,
                               event_type, source, payload)
    SELECT m.id, m.tenant_id, m.channel, m.channel_account_id, $2, $3, $4::jsonb
      FROM members m
     WHERE m.id = $1 AND ($5::int IS NULL OR m.tenant_id = $5)
"""

# 有互動就要更新活躍時間。填問卷、點連結都是「他還在」的鐵證，
# 不更新的話，上週才填過問卷的人會在 30 天後被建議「喚回」，
# 而那封喚回訊息會讓顧客覺得我們根本沒在看。
_TOUCH_MEMBER = """
    UPDATE members SET last_seen_at = NOW(), updated_at = NOW() WHERE id = $1
"""


def _wrote_a_row(result) -> bool:
    """asyncpg 的 execute 回 'INSERT 0 1' 這種字串，最後一段是影響列數。

    讀它比再查一次資料庫便宜（沿用 short_links.record_click 的做法）。
    """
    return str(result or "").rsplit(" ", 1)[-1] not in ("", "0")


async def _record_for_member(pool, *, member_id: int, event_type: str, source: str,
                             payload: dict, tenant_id: int | None) -> bool:
    """共用的寫入路徑。失敗只留 log 回 False——理由見模組開頭的旁路取捨。"""
    if not member_id:
        return False
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                written = _wrote_a_row(await conn.execute(
                    _INSERT_EVENT_FOR_MEMBER, member_id, event_type, source,
                    json.dumps(payload or {}, ensure_ascii=False), tenant_id))
                if written:
                    await conn.execute(_TOUCH_MEMBER, member_id)
        return written
    except Exception:
        logger.warning("會員事件寫入失敗 member=%s event=%s source=%s",
                       member_id, event_type, source, exc_info=True)
        return False


# -------------------------------------------------------------------- 表單
async def record_form_submit(pool, *, tenant_id: int, member_id: int,
                             form_slug: str, kind: str, status: str) -> bool:
    """顧客填了表單。回傳有沒有記成。

    為什麼 kind 與 status 進 payload 而不是各開一個 source：
        source 要能被貼標規則直接比對，'form:satisfaction' 是「這份表單」——
        那才是規則要問的問題。而「這是問卷還是報名」、「他是正取還是候補」
        是同一份表單底下的細節，混進 source 會讓每條規則都得列舉四種寫法。
        候補與正取的區別特別重要：把候補者當成報名成功的人發訊息，
        代價是活動當天多來一群沒有座位的人（同 forms.submit 的取捨）。
    """
    slug = (form_slug or "").strip().lower()   # 與 forms._clean_slug 同一套寫法
    if not slug:
        # slug 是空的話 source 會變成 'form:'，所有表單的事件從此擠在同一格。
        logger.warning("表單事件缺 slug member=%s——這筆事件之後查不出是哪份表單", member_id)
        return False
    return await _record_for_member(
        pool, member_id=member_id, event_type=members.FORM_SUBMIT,
        source=FORM_PREFIX + slug,
        payload={"kind": kind, "status": status}, tenant_id=tenant_id)


# ------------------------------------------------------------------ 短網址
class LinkClickResult(NamedTuple):
    """點擊有沒有進會員時間軸，以及沒進去的原因。

    為什麼不回一個 bool：這個函式的 False 有兩種完全不同的意思——
    「認不出是誰所以沒記」是每天都會發生的正常情況（多數人點連結時
    我們拿不到身分），「寫入失敗」則是要有人去看的故障。
    兩者都回 False 的話，呼叫端只能全部當正常，於是故障永遠不會被發現。
    """

    recorded: bool
    reason: str   # recorded | anonymous | no_code | not_written


async def record_link_click(pool, *, code: str, member_id: int | None = None,
                            tenant_id: int | None = None) -> LinkClickResult:
    """顧客點了短網址。只負責「認得出人的那些」進會員時間軸。

    認不出人的點擊怎麼辦：**它仍然會被記下來**，只是記在 short_link_clicks
    那張表裡（app/short_links.record_click 的事，member_id 欄留空）。
    那張表回答的是「這條連結被點了幾次」，本來就不需要知道是誰；
    會員時間軸回答的是「這個人身上發生過什麼」，沒有人就沒有時間軸可以掛。
    所以這裡直接回 anonymous，不是錯誤，也不需要告警——
    真正該被告警的是「連一次都認不出人」，那代表帶身分的連結沒發出去。
    """
    clean = (code or "").strip()   # 短碼大小寫有意義（見 short_links._ALPHABET），不轉小寫
    if not clean:
        return LinkClickResult(False, "no_code")
    if not member_id:
        return LinkClickResult(False, "anonymous")
    written = await _record_for_member(
        pool, member_id=member_id, event_type=members.LINK_CLICK,
        source=LINK_PREFIX + clean, payload={"code": clean}, tenant_id=tenant_id)
    return LinkClickResult(written, "recorded" if written else "not_written")


# ------------------------------------------------------------- 下一步建議
#
# 這是規則，**不是 AI**。第一版刻意不用 LLM，四個理由：
#
#   1. 可解釋。客服看到「建議由真人接手」時，可以指著那條規則問「為什麼」，
#      而答案是一句話：他身上有合規敏感標籤。LLM 給的建議只能解釋成
#      「模型覺得」，而客服要拿這句話去說服自己打斷手上的工作。
#   2. 可測試。五條規則就是五個測試案例，改壞了當場紅。
#      LLM 的輸出沒有「對」的定義，只能人工抽樣看，而抽樣看不出退化。
#   3. 零成本、零延遲。這句建議會出現在客服每開一個顧客就跑一次的畫面上，
#      每次都打一趟模型是拿最貴的資源去做最頻繁的事。
#   4. 錯了看得出為什麼。規則錯是「條件寫錯」，讀一次就找得到；
#      模型錯是「這次剛好這樣」，下次未必重現得出來。
#
# 之後要不要換成 LLM？換的時機是「規則版被實際用過、而且我們手上有它做錯的
# 案例」——那時才知道要模型多做到什麼。現在就上 LLM 等於連基準線都沒有。

NEXT_STOP_PUSHING = "他已封鎖：不要再推播，等他自己回來"
NEXT_HUMAN_HANDOFF = "問過合規敏感的問題：請真人客服接手，不要用自動回覆"
NEXT_WIN_BACK = "超過 30 天沒互動：發一則喚回訊息或優惠"
NEXT_WELCOME = "剛加入還沒互動過：發歡迎訊息並介紹能幫上什麼忙"
NEXT_ASK_CONTACT = "還沒有聯絡方式：引導他留下電話或 Email"
NEXT_KEEP_WATCHING = "互動正常：先觀察，沒有需要特別做的事"

# 合規敏感標籤用「關鍵字比對」而不是一份固定清單：標籤 slug 由各品牌後台
# 自己取名，寫死清單等於假設所有品牌用同一組字，而它們不會。
# 這裡刻意寧可多命中——多轉一次真人只是成本，少轉一次是法遵風險。
SENSITIVE_TAG_KEYWORDS = ("醫材", "醫療", "藥", "處方", "副作用", "不良",
                          "medical", "device", "prescription", "adverse")

# 「多久沒互動算掉了」與「多新算剛加入」。放成模組常數而不是寫死在條件裡，
# 是因為這兩個數字之後一定會被調，而調的人要找得到它們。
WIN_BACK_AFTER = timedelta(days=30)
JUST_JOINED_WITHIN = timedelta(days=7)
# 加入之後「還沒互動過」的判定寬限。members.last_seen_at 每次互動都會更新，
# 所以它與 joined_at 幾乎同時，就代表加好友之後他再也沒有動過。
# 留五分鐘是給「加入當下的歡迎流程順手更新了一次」的餘裕。
NO_INTERACTION_GAP = timedelta(minutes=5)


def _as_utc(value) -> datetime | None:
    """資料庫給的是 TIMESTAMPTZ，但手工組出來的 dict 可能是 naive。

    naive 一律當 UTC，理由是這個函式只拿來比大小——為了一個沒有時區的
    時間戳就整句放棄判斷，會讓建議在最需要它的舊資料上剛好消失。
    """
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _tag_slugs(member: dict) -> list[str]:
    """member['tags'] 可以是 slug 字串清單，也可以是 member_tags.tags_of() 的原樣結果。

    兩種都吃的理由不是保險，是呼叫端本來就有兩種：後台已經把標籤查出來了，
    而某些批次只有一串 slug。沒有 tags 這個 key 不是錯誤，是「沒查標籤」。
    """
    out = []
    for tag in member.get("tags") or ():
        slug = tag.get("slug") if isinstance(tag, dict) else tag
        if slug:
            out.append(str(slug).lower())
    return out


def suggest_next_action(member: dict, *, now: datetime | None = None) -> str:
    """給一位會員一句「下一步建議」。**這是規則不是 AI**，理由見上面那段。

    member 是 members.get_member() 的那個 dict；標籤不在裡面，
    呼叫端若已經查過就放進 member['tags']（沒放就當作沒有標籤）。

    規則的順序就是優先序，而順序本身是有代價的判斷：

        封鎖 → 合規 → 喚回 → 歡迎 → 留資 → 觀察

    封鎖排第一，因為對封鎖的人做任何推播都是「發不出去還照算配額」。
    合規排第二，因為法遵風險大於任何行銷機會——一個問過醫材的人，
    寧可讓真人晚一點回，也不要讓自動流程回一句不能回的話。
    喚回排在留資前面，因為快掉的人比資料不全的人急：
    資料可以之後再要，人走了就要不回來。
    """
    if not member:
        return NEXT_KEEP_WATCHING
    moment = now or datetime.now(timezone.utc)

    if member.get("is_blocked"):
        return NEXT_STOP_PUSHING

    slugs = _tag_slugs(member)
    if any(word in slug for slug in slugs for word in SENSITIVE_TAG_KEYWORDS):
        return NEXT_HUMAN_HANDOFF

    last_seen = _as_utc(member.get("last_seen_at"))
    joined = _as_utc(member.get("joined_at"))

    if last_seen and moment - last_seen >= WIN_BACK_AFTER:
        return NEXT_WIN_BACK

    if (joined and last_seen
            and moment - joined <= JUST_JOINED_WITHIN
            and last_seen - joined <= NO_INTERACTION_GAP):
        return NEXT_WELCOME

    if not (member.get("contact_phone") or member.get("contact_email")
            or member.get("contact_landline")):
        return NEXT_ASK_CONTACT

    return NEXT_KEEP_WATCHING
