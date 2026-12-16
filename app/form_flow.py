"""LINE 原生多輪收答：把後台建好的表單，一題一題在聊天室裡問完。純函式、不碰資料庫。

## 為什麼有這個檔

表單那條線後台做得很完整——建得出、加得了題、設得了完成貼標、開得了收件——
**顧客卻沒有任何地方可以填**。`forms.submit` 的唯一呼叫端是 `lottery.enter`，而它自己零呼叫端。
規格假設表單走 LIFF／MINI App，而 MINI App 是紅線，所以顧客端入口一直沒人做。

第三條路：LINE 原生的多輪收答。顧客按一顆按鈕（postback）開始，每一題用快速回覆
（quick reply）出選項，答完由既有的 `forms.submit` 落地——名額、候補、一人一筆、完成貼標
全部沿用，一個字都不重寫。同一條路同時解開三條線：表單、抽獎報名（`lottery.enter` 就是
在報名表單上留一筆）、生日收集（`birthdays.collect_from_form` 從回覆讀月／日題）。

## 形狀照 `app/handoff_flow.py`

`advance(questions, state, text) -> FormFlowResult(state, text, options, complete, cancelled)`，
狀態是一個可以序列化成 JSON 的 dict，由通道層存進每一段對話（store 的 `form_flow:` 前綴，
與 `handoff_flow:` 同一種存法）。這個檔案不 import 任何通道與資料庫：它是整個流程唯一
面對顧客輸入的地方，要能被單獨測、單獨讀完。

## 三件事這裡守

1. **每一題的答案都過 `forms._check_one`**，跟網頁送件走同一套驗證。答錯（單選給了不在
   清單裡的字、評分超出範圍、日期格式不對）→ 同一題重問、附拒絕理由，狀態不前進。
2. **取消就是取消。** 「取消填寫」在任何一題都有效，狀態清成 idle、答案丟掉，不落任何東西。
3. **沒答完的表單不能卡住兩週後的對話。** `handoff_flow` 沒有到期機制（實查：store 只存不清），
   這裡不重蹈：狀態帶 `started_at`，超過 `FLOW_TTL_SECONDS` 視為放棄，由通道層靜默清掉並記事件
   ——不然有人答到第三題就跑了，兩週後傳「你好」收到的是第四題。

## 快速回覆的限制

LINE 一則訊息最多 13 顆快速回覆，其中一顆要留給「取消填寫」（非必填題再留一顆「略過」）。
選項放不下時改成編號清單印在文字裡，答案接受「編號」或「選項全文」。
"""
from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field

from . import forms

# 顧客隨時可以說的話。跟 handoff_flow 一樣列成集合，通道層與測試用同一份。
CANCEL_TEXTS = frozenset({"取消填寫", "取消", "不填了", "先不填", "取消報名"})
SKIP_TEXTS = frozenset({"略過", "跳過", "先略過", "不填這題"})
DONE_TEXTS = frozenset({"完成選擇", "選好了", "完成"})
CANCEL_LABEL = "取消填寫"
SKIP_LABEL = "略過"
DONE_LABEL = "完成選擇"

# 沒答完視為放棄的時限。24 小時：一份問卷不會有人隔天才接著填第四題，
# 但同一個晚上被電話打斷、一小時後回來繼續是常有的事。
FLOW_TTL_SECONDS = 24 * 3600

# LINE 快速回覆上限 13 顆；扣掉「取消填寫」（必留）與「略過」（非必填題）之後給選項用。
MAX_QUICK_REPLIES = 13


@dataclass
class FormFlowResult:
    state: dict
    text: str
    options: list[str] = field(default_factory=list)
    complete: bool = False
    cancelled: bool = False


IDLE = {"step": "idle"}


def _now_iso(now: _dt.datetime | None) -> str:
    return (now or _dt.datetime.now(_dt.timezone.utc)).isoformat()


def is_expired(state: dict | None, now: _dt.datetime | None = None) -> bool:
    """沒答完超過時限＝放棄。`started_at` 讀不出來也算過期——壞掉的狀態不該卡住對話。"""
    if not state or state.get("step") != "answering":
        return False
    try:
        started = _dt.datetime.fromisoformat(str(state.get("started_at")))
    except (TypeError, ValueError):
        return True
    current = now or _dt.datetime.now(_dt.timezone.utc)
    if started.tzinfo is None:
        started = started.replace(tzinfo=_dt.timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=_dt.timezone.utc)
    return (current - started).total_seconds() > FLOW_TTL_SECONDS


def _choices(question) -> list[str]:
    options = question.get("options")
    return [str(o) for o in options] if isinstance(options, (list, tuple)) else []


def _rating_labels(question) -> list[str]:
    low, high = forms._rating_span(question)
    return [str(n) for n in range(low, high + 1)]


def _numbered(labels: list[str]) -> str:
    return "\n".join(f"{i}. {label}" for i, label in enumerate(labels, start=1))


def prompt_for(question: dict, index: int, total: int, picks: list[str] | None = None) -> tuple[str, list[str]]:
    """出一題：回 (文字, 快速回覆)。選項放不下快速回覆時印成編號清單。"""
    kind = question["kind"]
    head = f"第 {index + 1}／{total} 題：{question['prompt']}"
    extra_slots = 1 + (0 if question.get("required") else 1)   # 取消 (+ 略過)
    room = MAX_QUICK_REPLIES - extra_slots
    quick: list[str] = []
    hint = ""

    if kind in forms.CHOICE_KINDS:
        labels = _choices(question)
        if kind == forms.MULTI:
            room -= 1   # 「完成選擇」也要一顆
            chosen = f"\n目前已選：{'、'.join(picks)}" if picks else ""
            hint = f"（可以選好幾個，選完請按「{DONE_LABEL}」）{chosen}"
        if len(labels) <= room:
            quick = list(labels)
        else:
            hint += "\n請回覆選項的編號：\n" + _numbered(labels)
        if kind == forms.MULTI:
            quick.append(DONE_LABEL)
    elif kind == forms.RATING:
        labels = _rating_labels(question)
        low, high = forms._rating_span(question)
        hint = f"（請給 {low} 到 {high} 分）"
        if len(labels) <= room:
            quick = labels
    elif kind == forms.DATE:
        hint = "（請用 YYYY-MM-DD，例如 2026-10-01）"
    elif kind == forms.TIME:
        hint = "（請用 HH:MM，例如 14:30）"

    if not question.get("required"):
        quick.append(SKIP_LABEL)
    quick.append(CANCEL_LABEL)
    return (head + (f"\n{hint}" if hint else "")), quick


def start(form: dict, questions: list[dict], *, member_id: int,
          now: _dt.datetime | None = None, lottery_id: int | None = None) -> FormFlowResult:
    """開始填一份表單。`member_id` 在這裡就要有（通道層先 ensure_member），
    不然顧客答完五題才發現沒有會員列、五題白答。"""
    if not questions:
        return FormFlowResult(dict(IDLE), "這份表單還沒有題目，暫時不開放填寫。")
    state = {
        "step": "answering", "form_id": form["id"], "slug": form["slug"],
        "title": form.get("title") or form["slug"], "member_id": member_id,
        "idx": 0, "answers": {}, "picks": [], "started_at": _now_iso(now),
    }
    if lottery_id is not None:
        state["lottery_id"] = lottery_id
    text, options = prompt_for(questions[0], 0, len(questions))
    return FormFlowResult(
        state, f"開始填「{state['title']}」，共 {len(questions)} 題。隨時可以按「{CANCEL_LABEL}」。\n\n{text}",
        options)


def _resolve_choice(labels: list[str], text: str) -> str:
    """顧客回的可能是選項全文，也可能是編號（選項太多印成清單時）。"""
    if text in labels:
        return text
    if text.isdigit() and 1 <= int(text) <= len(labels):
        return labels[int(text) - 1]
    return text   # 交給 _check_one 去拒絕，錯誤訊息會說「沒有這個選項」


def advance(questions: list[dict], state: dict, answer: str) -> FormFlowResult:
    """收一句回答，回下一題或完成。狀態只在答案通過驗證時才前進。"""
    text = (answer or "").strip()
    if state.get("step") != "answering":
        return FormFlowResult(dict(IDLE), "目前沒有進行中的表單。")
    total = len(questions)
    idx = int(state.get("idx", 0))
    if idx >= total:
        return FormFlowResult({**state, "step": "complete"}, "已經全部答完。", complete=True)
    question = questions[idx]

    if text in CANCEL_TEXTS:
        return FormFlowResult(dict(IDLE), f"好，這份「{state.get('title', '')}」先不填了，剛才的答案沒有送出。",
                              cancelled=True)

    picks = list(state.get("picks") or [])
    kind = question["kind"]

    if text in SKIP_TEXTS:
        if question.get("required"):
            re_text, options = prompt_for(question, idx, total, picks)
            return FormFlowResult(state, f"這一題是必填的，麻煩回答一下。\n\n{re_text}", options)
        return _step_forward(questions, state, idx, value=None)

    if kind == forms.MULTI:
        labels = _choices(question)
        if text in DONE_TEXTS:
            if not picks and question.get("required"):
                re_text, options = prompt_for(question, idx, total, picks)
                return FormFlowResult(state, f"還沒選任何一項。\n\n{re_text}", options)
            return _step_forward(questions, state, idx, value=picks)
        chosen = _resolve_choice(labels, text)
        if chosen not in labels:
            re_text, options = prompt_for(question, idx, total, picks)
            return FormFlowResult(state, f"沒有「{text}」這個選項。\n\n{re_text}", options)
        # 再按一次同一項＝取消勾選；不這樣做的話按錯只能整份取消重來。
        picks = [p for p in picks if p != chosen] if chosen in picks else picks + [chosen]
        re_text, options = prompt_for(question, idx, total, picks)
        return FormFlowResult({**state, "picks": picks}, re_text, options)

    value: object = _resolve_choice(_choices(question), text) if kind == forms.SINGLE else text
    return _step_forward(questions, state, idx, value=value)


def _step_forward(questions: list[dict], state: dict, idx: int, *, value) -> FormFlowResult:
    """驗這一題、存答案、出下一題（或完成）。驗不過就同一題重問，狀態不動。"""
    question = questions[idx]
    total = len(questions)
    answers = dict(state.get("answers") or {})
    if value is not None:
        try:
            answers[str(question["id"])] = forms._check_one(question, value)
        except forms.AnswerRejected as exc:
            re_text, options = prompt_for(question, idx, total, list(state.get("picks") or []))
            return FormFlowResult(state, f"{exc}\n\n{re_text}", options)
    next_state = {**state, "idx": idx + 1, "answers": answers, "picks": []}
    if idx + 1 >= total:
        return FormFlowResult({**next_state, "step": "complete"},
                              "全部答完了，正在幫您送出…", complete=True)
    text, options = prompt_for(questions[idx + 1], idx + 1, total)
    return FormFlowResult(next_state, text, options)
