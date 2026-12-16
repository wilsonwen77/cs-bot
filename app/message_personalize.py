"""把組好的訊息變成「對這一個人說的話」，並在送出之前先問一句該不該送。

三件事，都是純函式，都不碰資料庫（資料由呼叫端查好餵進來）：

    render()             把訊息裡的 {{變數}} 換成這個人的資料
    with_quick_replies() 在訊息底部掛一排快速回覆按鈕
    should_skip()        這個人現在該不該被打擾（單日／每週上限、深夜不打擾）

這一層刻意疊在 `app/line_messages.py` 之上而不是寫進去：組裝管的是
「這個形狀 LINE 收不收」，個人化管的是「這句話對這個人通不通順」。
兩者的失敗模式完全不同——前者送出去會被拒收，後者會被照常送出，
然後顧客看到「您好，{{會員姓名}}」。後者比較丟臉，也比較難在測試環境發現。

為什麼快速回覆值得單獨做一個函式：
    顧客點了快速回覆，等於顧客主動說了一句話，我們就能用 Reply API 回覆，
    而 Reply 不計費、不吃那 200 則額度（docs/LINE-MESSAGE-QUOTA-RULES-20260904.md）。
    所以快速回覆不只是介面糖，它是把「我們花錢推播」轉成「顧客先開口、
    我們免費回覆」的開關。每一則主動推播都應該想一下能不能掛上它。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from .line_messages import (
    ALT_TEXT_MAX,
    LABEL_MAX,
    MAX_TEXT_CHARS,
    TEMPLATE_TEXT_MAX,
    TEMPLATE_TITLE_MAX,
)
from .service_hours import TAIPEI

# 這些上限直接引用 line_messages 的常數，不重抄一份數字：
# 抄一份的下場是哪天 LINE 改規則時只改到一邊，而漏掉的那一邊要等被拒收才知道。

# 快速回覆是 LINE 的另一組限制，line_messages 沒有，所以定義在這裡。
QUICK_REPLY_MAX = 13          # 一則訊息最多 13 顆
QUICK_REPLY_TEXT_MAX = 300    # message action 代顧客送出的那句話

# postback 的 displayText 與 message action 的 text 共用同一個上限。
ACTION_TEXT_MAX = 300


class PersonalizeError(ValueError):
    """個人化／快速回覆／疲勞參數有問題——當場退件。

    沿用 line_messages 的態度：不自動截斷、不安靜略過。
    這裡多一層理由——變數寫錯是「人打錯字」，而打錯字的人正在等回饋；
    安靜略過等於讓他把錯字發給幾千個人之後才從客訴知道。
    """


@dataclass(frozen=True)
class _Variable:
    """一個可用變數：去哪裡拿值、拿不到時說什麼。"""

    keys: tuple[str, ...]   # 依序找的 context 鍵（中文變數名 ＋ members 欄位名）
    fallback: str           # 查無資料時的替代說法


# 支援的變數。規格 §6 還列了會員等級、點數餘額、最近購買商品等，
# 那些欄位現在資料庫裡沒有——列上去只會讓所有人都拿到 fallback，
# 看起來有支援其實沒有，比直接說「還不支援」更糟。等有資料再加。
VARIABLES: dict[str, _Variable] = {
    # fallback「您」：查無姓名時最常見的兩種做法都是錯的——
    #   留空字串會變成「您好，！」這種斷句，一眼就看得出是系統壞了；
    #   留 {{會員姓名}} 原文則是直接把程式碼漏給顧客看。
    # 「您」是唯一一個放進任何句型都還通順的替代：
    #   「{{會員姓名}}您好」→「您好」、「親愛的{{會員姓名}}」→「親愛的您」。
    "會員姓名": _Variable(keys=("會員姓名", "display_name"), fallback="您"),
    # 品牌查不到通常是呼叫端漏傳，但推播不該因此停擺；「我們」在
    # 「感謝您支持{{品牌名稱}}」這類句子裡是通的。
    "品牌名稱": _Variable(keys=("品牌名稱", "brand_name"), fallback="我們"),
    "加入來源": _Variable(keys=("加入來源", "join_source"), fallback="官方帳號"),
}

_PLACEHOLDER = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")

# 代入「您」之後可能疊字：「{{會員姓名}}您好」→「您您好」。
# 只在真的用了 fallback 時才收，避免去動人家原本就寫好的字。
_DOUBLED_HONORIFIC = re.compile("您{2,}")

# 暱稱是顧客自己設定的，可以塞換行、也可以塞一長串空白。
# 換行進到 template 的 title 會把版面撐爛，所以所有代入值一律壓成單行。
_WHITESPACE = re.compile(r"\s+")


def _value_for(name: str, context: dict) -> tuple[str, bool]:
    """回傳 (要代入的字, 是否用了 fallback)。

    空字串與只有空白的值一律視同查無資料——資料庫裡的 '' 和 NULL
    對顧客來說是同一件事：我們不知道他叫什麼。
    """
    spec = VARIABLES[name]
    for key in spec.keys:
        raw = context.get(key)
        if raw is None:
            continue
        text = _WHITESPACE.sub(" ", str(raw)).strip()
        if text:
            return text, False
    return spec.fallback, True


def _fill(raw: str, context: dict) -> tuple[str, list[tuple[str, str, str]], bool]:
    """把一段字裡的變數換掉。回傳 (結果, [(變數名, 原樣, 代入值)], 是否用過 fallback)。

    用過哪些變數要記下來，是為了超長時說得出「是誰撐爆的」——
    只說「標題太長」的錯誤訊息，等於要人自己一個一個試。
    """
    used: list[tuple[str, str, str]] = []
    used_fallback = False

    def replace(match: re.Match) -> str:
        nonlocal used_fallback
        name = match.group(1)
        if name not in VARIABLES:
            raise PersonalizeError(
                f"沒有這個變數：{match.group(0)}。"
                f"目前可用的是 {'、'.join('{{' + k + '}}' for k in VARIABLES)}。")
        value, fallback = _value_for(name, context)
        used_fallback = used_fallback or fallback
        used.append((name, match.group(0), value))
        return value

    return _PLACEHOLDER.sub(replace, raw), used, used_fallback


def _field(raw, limit: int, what: str, context: dict):
    """個人化一個文字欄位，並重新檢查長度。

    為什麼一定要「代入後」再量一次：草稿在編輯器裡看起來明明是合法的
    （「{{會員姓名}}」是六個字），代進「王小明」變九個字就爆了 40 字的標題上限。
    這是最典型的「測試環境全綠、正式發送才炸」——因為測試用的假名字都很短。
    """
    if not isinstance(raw, str):
        return raw
    text, used, used_fallback = _fill(raw, context)
    if used_fallback:
        text = _DOUBLED_HONORIFIC.sub("您", text)
    if len(text) > limit:
        raise PersonalizeError(_too_long_message(what, text, limit, used))
    return text


def _too_long_message(what: str, text: str, limit: int, used: list) -> str:
    if not used:
        return f"{what}有 {len(text)} 個字，超過 {limit} 字上限。"
    # 撐最多的那個變數才是要改的地方；列出代入值，人才知道要縮誰。
    name, placeholder, value = max(used, key=lambda item: len(item[2]) - len(item[1]))
    grew = len(value) - len(placeholder)
    return (f"{what}個人化之後有 {len(text)} 個字，超過 {limit} 字上限："
            f"{placeholder} 代入「{value}」比變數本身多了 {grew} 個字。"
            "草稿看起來沒問題是正常的，長度要用真實資料量才準。")


def _render_action(action: dict, what: str, context: dict) -> dict:
    """按鈕。label 要個人化，uri／data 不要。

    網址與 postback data 刻意不代入變數：那是機器讀的欄位，
    讓顧客資料決定「連到哪裡」或「觸發什麼」，是把資料當程式碼用。
    """
    out = dict(action)
    if "label" in out:
        out["label"] = _field(out["label"], LABEL_MAX, f"{what}的按鈕文字", context)
    for key in ("text", "displayText"):
        if key in out:
            out[key] = _field(out[key], ACTION_TEXT_MAX, f"{what}的按鈕回話", context)
    return out


def _render_template(template: dict, context: dict) -> dict:
    out = dict(template)
    if "columns" in out and isinstance(out["columns"], list):
        # 輪播：每一張都要走一遍。漏掉其中一張，顧客就會在第三張卡片上
        # 看到 {{會員姓名}}——而預覽通常只看第一張。
        columns = []
        for index, column in enumerate(out["columns"], start=1):
            columns.append(_render_column(column, f"輪播第 {index} 張", context))
        out["columns"] = columns
        return out
    return _render_column(out, "圖文框", context)


def _render_column(column: dict, what: str, context: dict) -> dict:
    out = dict(column)
    if "title" in out:
        out["title"] = _field(out["title"], TEMPLATE_TITLE_MAX, f"{what}標題", context)
    if "text" in out:
        out["text"] = _field(out["text"], TEMPLATE_TEXT_MAX, f"{what}內文", context)
    if isinstance(out.get("actions"), list):
        out["actions"] = [_render_action(a, what, context) for a in out["actions"]]
    if isinstance(out.get("defaultAction"), dict):
        out["defaultAction"] = _render_action(out["defaultAction"], what, context)
    return out


def render(message, context: dict | None = None):
    """把訊息（或訊息清單）裡的 {{變數}} 全部換掉，回傳新的物件。

    永遠回傳新的 dict，不改原本那份：同一份草稿要發給幾千個人，
    就地修改的話第二個人拿到的會是第一個人的名字。
    """
    context = context or {}
    if isinstance(message, list):
        return [render(item, context) for item in message]
    if not isinstance(message, dict):
        raise PersonalizeError(f"訊息要是 dict 或 dict 的清單，收到 {type(message).__name__}。")

    out = dict(message)
    kind = out.get("type")
    if kind == "text":
        out["text"] = _field(out.get("text", ""), MAX_TEXT_CHARS, "訊息內容", context)
    elif kind == "template":
        # altText 是通知列看到的字，也要個人化；它跟卡片裡的標題常常是同一句，
        # 只換卡片不換通知，顧客會在通知列看到 {{會員姓名}}。
        if "altText" in out:
            out["altText"] = _field(out["altText"], ALT_TEXT_MAX, "通知文字", context)
        if isinstance(out.get("template"), dict):
            out["template"] = _render_template(out["template"], context)
    # image／video／sticker 沒有文字欄位，網址不代入（理由見 _render_action）。

    if isinstance(out.get("quickReply"), dict):
        items = out["quickReply"].get("items")
        if isinstance(items, list):
            out["quickReply"] = {"items": [
                {**item, "action": _render_action(item["action"], "快速回覆", context)}
                if isinstance(item.get("action"), dict) else item
                for item in items]}
    return out


def _quick_reply_action(reply: dict) -> dict:
    label = reply.get("label", "")
    if not isinstance(label, str) or not label.strip():
        raise PersonalizeError("快速回覆每一顆都要有文字，沒有文字的按鈕顧客看不到。")
    label = label.strip()
    if len(label) > LABEL_MAX:
        raise PersonalizeError(
            f"快速回覆「{label}」有 {len(label)} 個字，最多 {LABEL_MAX} 個字。")
    if reply.get("data"):
        # postback：點下去只回到 webhook，顧客那頭不會出現一句話。
        # displayText 補上去，聊天室裡才看得出他剛剛按了什麼。
        return {"type": "postback", "label": label,
                "data": str(reply["data"])[:300],
                "displayText": reply.get("text") or label}
    text = reply.get("text") or label
    if len(text) > QUICK_REPLY_TEXT_MAX:
        raise PersonalizeError(
            f"快速回覆「{label}」代送出的字有 {len(text)} 個，"
            f"最多 {QUICK_REPLY_TEXT_MAX} 個。")
    return {"type": "message", "label": label, "text": text}


def with_quick_replies(message, replies: list[dict]):
    """在訊息底部加一排快速回覆。回傳新的物件，原本那份不動。

    每一項是 {"label": "看方案", "text": "看方案"}（顧客替他說這句話）
    或 {"label": "我要諮詢", "data": "action=consult"}（回到 webhook，不留字）。

    傳進來的是清單時只掛在最後一則上：LINE 只會顯示最後一個 message object
    的 quickReply，掛在前面那則等於白掛——而且沒有任何錯誤訊息會告訴你。
    """
    if not replies:
        raise PersonalizeError("沒有給任何快速回覆選項。")
    if len(replies) > QUICK_REPLY_MAX:
        raise PersonalizeError(
            f"快速回覆最多 {QUICK_REPLY_MAX} 顆，收到 {len(replies)} 顆。"
            "留最重要的幾顆就好，選項太多等於沒有選項。")
    block = {"items": [{"type": "action", "action": _quick_reply_action(r)} for r in replies]}

    if isinstance(message, list):
        if not message:
            raise PersonalizeError("沒有訊息可以掛快速回覆。")
        return [*(dict(m) for m in message[:-1]), {**message[-1], "quickReply": block}]
    if not isinstance(message, dict):
        raise PersonalizeError(f"訊息要是 dict 或 dict 的清單，收到 {type(message).__name__}。")
    return {**message, "quickReply": block}


# ---------------- 接觸頻率控制（規格 §7） ----------------

# 預設不打擾時段。21:00–08:00 不是通用值，是 UT 照護場景的真實需求：
# 使用者多半是長輩或長輩的家人，晚上九點之後的推播叫醒的是睡著的人。
DEFAULT_QUIET_HOURS = (21, 8)

DAY_WINDOW = timedelta(days=1)
WEEK_WINDOW = timedelta(days=7)


def _as_taipei(value: datetime) -> datetime:
    """沒帶時區的一律當台北時間，與 app/service_hours.py 同一個約定。

    靜靜當成 UTC 會整整差八小時——剛好足夠把「深夜不打擾」變成
    「只在深夜發」，而且測試環境不會發現，因為那裡沒有真人在睡覺。
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=TAIPEI)
    return value.astimezone(TAIPEI)


def _in_quiet_hours(local: datetime, quiet_hours) -> bool:
    start, end = quiet_hours
    hour = local.hour
    if start == end:
        raise PersonalizeError(
            f"不打擾時段的起訖不能相同（{start} 點到 {end} 點），"
            "要整天不發請直接把上限設成 0。")
    if start > end:                      # 跨午夜，例如 21 → 8
        return hour >= start or hour < end
    return start <= hour < end


def should_skip(last_contacts, now: datetime | None = None, *,
                max_per_day: int = 1, max_per_week: int = 3,
                quiet_hours=DEFAULT_QUIET_HOURS) -> tuple[bool, str]:
    """這個人現在該不該被跳過。回傳 (要不要跳過, 人看得懂的理由)。

    `last_contacts` 是這個人最近被**主動推播**的時間（呼叫端從 member_events 查），
    不含他自己來說話、也不含我們的 Reply——那些不是打擾，是回應。

    為什麼用「最近 24 小時／最近 7 天」而不是曆日與曆週：
        曆日會在午夜歸零，所以 23:59 發一則、00:01 再發一則，兩則都合法。
        現在有深夜不打擾擋著看似不會發生，但 quiet_hours 是呼叫端可以關掉的參數，
        而疲勞控制不該「要靠另一個開關沒被關掉才正確」。
        曆週同理：週日發三則、週一再發三則，五天內六則卻沒有違規。

    這個函式保護的其實是官方帳號本身：被封鎖沒有補救辦法，
    重新加回來要顧客自己動手，而他不會。少發一則的代價遠小於被封鎖。
    """
    if max_per_day < 0 or max_per_week < 0:
        raise PersonalizeError("接觸上限不能是負數。")
    local_now = _as_taipei(now or datetime.now(TAIPEI))
    stamps = [_as_taipei(t) for t in (last_contacts or []) if isinstance(t, datetime)]
    # 邊界：剛好滿 24 小時的那一則算「已經過去了」，不再計入。
    # 要選一邊，選對顧客有利、也讓「一天一則」真的能天天發得出來的那一邊。
    in_day = sum(1 for t in stamps if local_now - t < DAY_WINDOW)
    in_week = sum(1 for t in stamps if local_now - t < WEEK_WINDOW)

    # 先看次數再看時段：次數用完是「今天別想了」，深夜只是「等天亮」。
    # 先講前者，呼叫端才不會誤以為等幾小時就能補發。
    if in_day >= max_per_day:
        return True, (f"最近 24 小時內已經主動推播 {in_day} 則，"
                      f"單日上限是 {max_per_day} 則。")
    if in_week >= max_per_week:
        return True, (f"最近 7 天內已經主動推播 {in_week} 則，"
                      f"每週上限是 {max_per_week} 則。")
    if quiet_hours and _in_quiet_hours(local_now, quiet_hours):
        start, end = quiet_hours
        return True, (f"現在是台北時間 {local_now:%H:%M}，"
                      f"落在 {start:02d}:00–{end:02d}:00 的不打擾時段。")
    return False, (f"可以發：最近 24 小時 {in_day} 則、最近 7 天 {in_week} 則，"
                   "也不在不打擾時段。")
