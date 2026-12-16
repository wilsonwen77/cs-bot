"""LINE 通道。

三個必須處理對的地方：
  1. Webhook 要「立刻」回 200，否則 LINE 會判定逾時並重送。
     完整跑一輪 RAG 要 3–8 秒，所以一律丟背景任務處理。
  2. Reply token 只能用一次、約一分鐘失效。超時就只能改用 push message——
     那是要付費的，而 reply message 免費。所以背景任務要有時限保護。
  3. 簽章驗證不能省，否則任何人都能偽造請求打你的 LLM 帳單。
  4. 驗簽通過還不夠——同一個合法請求被重送時必須認得出來，否則攔截到一次
     就能無限重放，每次都燒一輪 RAG＋LLM（見 _seen_events）。
"""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import re
import time
from uuid import uuid4

import httpx
from fastapi import APIRouter, Header, HTTPException, Request

from .. import form_flow, forms, inflight, lottery, member_activity, members, quick_replies, response_delay, smalltalk
# 商品卡與取貨據點：兩個模組本來就做好了，只是這個通道一次都沒有呼叫過它們，
# 於是顧客問「有什麼產品」「哪裡可以拿貨」時，它們對顧客而言等於不存在。
from .. import decision_policy, line_messages, pickup_points, product_cards, reply_rewriter
from ..chat_core import detect_lang, safe_casual_fallback
from ..config import settings
from ..handoff_flow import (
    CONSENT_SEND_TEXTS,
    EMAIL_RE,
    PHONE_RE,
    advance,
    classify_active_flow_input,
    contact_summary,
    is_expired,
    offer,
    paused_flow_answer,
    start_contact_flow,
)
from ..greetings import contextual_greeting
from ..brand_profiles import brand_safe_reply, speaks_as_owner
from ..line_menu import (
    HANDOFF_MENU_KINDS,
    detect as detect_menu,
    detect_contextual as detect_contextual_menu,
    detect_for as detect_menu_for,
    response as menu_response,
)
from ..handoff_notifications import notify_contact_completed_safely
from ..service_hours import handoff_reply_notice, offer_notice, service_status, welcome_notice

logger = logging.getLogger(__name__)
router = APIRouter()

LINE_API = "https://api.line.me/v2/bot"
LINE_DATA_API = "https://api-data.line.me/v2/bot"

WELCOME_TEXT = """您好，歡迎來到「AI 智慧定位鞋墊｜尋易」👋

我是尋易客服小幫手，今天先陪您把事情弄清楚：想了解鞋墊、App、照護情境、尺寸規格或導入方案，都可以直接問。

如果您正在替家人、住民或團隊找一個安心的定位方式，也可以先說現在最擔心哪件事；我會順著幫您整理。"""

WELCOME_OPTIONS = ["👟 產品特色", "📐 規格尺寸", "📱 APP 功能", "🧭 使用方式", "💬 方案報價", "👩‍💼 聯絡客服"]

LINE_STATUS_BOT = "目前狀態：智能客服"
LINE_STATUS_WAITING_HUMAN = "目前狀態：等待人工客服接手"
LINE_STATUS_HUMAN_FORM = "目前狀態：人工客服留言流程"
LINE_STATUS_HUMAN_OPEN = "目前狀態：人工客服處理中"

LINE_WAITING_AGENT_STEP = "line_waiting_agent"
LINE_SUPPORT_WAITING_TEXT = (
    "我先幫您看一下現在有沒有客服人員能接手，請稍等一下。\n"
    "等待進度：▱▱▱ 0/30 秒\n"
    "等待期間我會每 10 秒跟您說一次進度；如果 30 秒內還沒接上，"
    "我會陪您先留兩個小格子：聯絡方式和需求重點，不讓您白等。"
)
LINE_SUPPORT_PROGRESS_TEXTS = (
    "等待進度：▰▱▱ 10/30 秒\n我還在幫您看客服狀態，先陪您等一下下。",
    "等待進度：▰▰▱ 20/30 秒\n我再確認一下。若您趕時間，也可以直接輸入「先留下資料」。",
)
LINE_SUPPORT_BUSY_PREFIX = (
    "等待進度：▰▰▰ 30/30 秒\n"
    "目前客服可能暫時忙線，我先陪您把需求留好。\n"
    "不用寫長篇，留下電話或 Email（擇一即可），再加上想被協助的事就可以。"
)
LINE_SUPPORT_COMMANDS = {
    "聯絡客服",
    "聯絡客服人員",
    "人工客服",
    "轉人工",
    "轉人工客服",
    "請轉人工",
    "請轉人工客服",
    "確認聯絡客服",
}

RETURN_TO_BOT_COMMANDS = {
    "繼續問智能客服",
    "回智能客服",
    "回自動客服",
    "自動客服",
    "智能客服",
    "選單",
    "開始",
    "功能選單",
    "menu",
    "Menu",
}


async def _refresh_memory_if_supported(store, conversation_id: int) -> None:
    refresh = getattr(store, "refresh_conversation_memory", None)
    if refresh:
        await refresh(conversation_id)


async def _context_history(store, conversation_id: int, limit: int = 12) -> list[dict]:
    getter = getattr(store, "get_context_history", None)
    if getter:
        return await getter(conversation_id, limit=limit)
    return await store.get_history(conversation_id, limit=limit)


async def _active_handoff_flow(store, conversation_id: int) -> dict | None:
    """讀到手邊留言流程；過期就靜默清成 idle，對顧客當成沒有（不解釋過期）。

    選 (a) 真的寫回 idle，不選 (b)「只在讀取時當成沒有」：
    `get_handoff_flow` 只取最新一列；若留下過期的 contact_bundle 不清掉，
    任何沒走這支 helper 的路徑（後台、除錯、未來新呼叫點）仍會以為流程活著，
    也無法用 step==idle 分辨「從未開始」與「已過期放棄」。form_flow 同一套
    （通道層靜默清掉），這裡對齊。
    """
    flow = await store.get_handoff_flow(conversation_id)
    if is_expired(flow):
        await store.set_handoff_flow(conversation_id, {"step": "idle"})
        return None
    return flow


def welcome_message(tenant=None) -> tuple[str, list[str]]:
    """加好友、回到智能客服、叫出選單時說的那一段。

    **品牌一定要傳進來。** 在這之前這支不收參數，於是四個品牌的新好友
    都收到同一句「AI 智慧定位鞋墊｜尋易」——資料查對了品牌，話卻說錯品牌。
    那是 2026-09-05 異質審查點出來的，而它一直沒被發現，
    是因為只有一個品牌有真實顧客。

    參數留 None 的預設值不是為了方便，是為了讓舊呼叫端不會在
    「顧客加好友」這條路上炸掉——真的沒傳的時候退回模組常數，
    行為與改動前一致。下面那條測試會擋住新的無品牌呼叫端。
    """
    text = tenant.welcome_text if tenant is not None else WELCOME_TEXT
    options = list(tenant.welcome_options) if tenant is not None else WELCOME_OPTIONS.copy()
    # 非服務時間先講一句實話（2026-09-09 團隊）。服務時間內 `welcome_notice`
    # 回空字串，這一段完全不出現——歡迎詞在上班時間一個字都沒變。
    #
    # 位置在招呼語與品牌歡迎詞之間：它是「現在的狀況」，比品牌介紹更急，
    # 但不該搶在「您好」前面——那會讓第一句話變成壞消息。
    notice = welcome_notice(tenant=tenant)
    body = f"{contextual_greeting()}\n\n{notice}\n\n{text}" if notice else \
        f"{contextual_greeting()}\n\n{text}"
    return _with_line_status(body, LINE_STATUS_BOT), options


def _with_line_status(text: str, status: str) -> str:
    # 2026-11-04 團隊：顧客端不要看到「目前狀態：人工客服留言流程」這條標籤——
    # 對顧客沒用、只是噪訊。其他狀態暫時保留；若再追加再擴充這張清單。
    hidden_statuses = {LINE_STATUS_HUMAN_FORM}
    if status in hidden_statuses:
        # 歷史訊息來源帶這條前綴時一併剝掉，統一乾淨輸出。
        for prefix in (
            f"{LINE_STATUS_HUMAN_FORM}\n\n",
        ):
            if text.startswith(prefix):
                return text[len(prefix):]
        return text
    if text.startswith("目前狀態："):
        return text
    return f"{status}\n\n{text}"


def _compact_command(text: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", text).lower()


def _is_support_command(text: str) -> bool:
    return _compact_command(text) in LINE_SUPPORT_COMMANDS


def _is_return_to_bot_command(text: str) -> bool:
    return text.strip() in RETURN_TO_BOT_COMMANDS


def _public_sources(sources: list[str]) -> list[str]:
    """顧客只看得到公開網頁；qa:// 與內部檔名不得外洩。"""
    return [url for url in sources if url.lower().startswith(("https://", "http://"))]


def verify_signature(body: bytes, signature: str, channel_secret: str) -> bool:
    """LINE 的 X-Line-Signature 驗證：HMAC-SHA256 + Base64。

    多租戶下 channel_secret 由呼叫端從該品牌的通道設定取得——
    絕不可用全域預設值，否則 A 品牌的簽章能打進 B 品牌。
    """
    if not channel_secret or not signature:
        return False
    mac = hmac.new(channel_secret.encode("utf-8"), body, hashlib.sha256).digest()
    expected = base64.b64encode(mac).decode("utf-8")
    return hmac.compare_digest(expected, signature)


# 重放防護：驗簽只證明「這份 body 是 LINE 簽的」，不證明「這是第一次送來」。
# 任何人只要攔到一次合法請求（日誌外洩、中間代理），就能原封不動重送到爛，
# 每次都跑完整 RAG＋LLM，既燒帳單也把重複訊息塞進顧客的對話紀錄。
# 這裡用「事件唯一鍵 + 時間戳」的記憶體字典擋掉，不引資料表也不引外部套件。
#
# 順帶處理 LINE 官方的重送機制：官方在我們逾時或回非 200 時會合法重送同一事件，
# 事件鍵不變，所以同一份去重也會把那種重複處理擋掉——結果正確（顧客只被回一次），
# 這是刻意保留的副作用，不是巧合。
#
# 為什麼不會誤傷真顧客：去重鍵取自 LINE 產生的 webhookEventId／message.id，
# 每則訊息各自不同。顧客連打兩句一模一樣的話會拿到兩個不同的 id，照常各處理一次。
_EVENT_TTL_SECONDS = 600      # 10 分鐘，蓋得住 LINE 官方重送區間，也讓重放窗口夠短
_EVENT_CACHE_MAX = 5000       # 與 web_channel._chat_hits 同量級；上限存在的理由是記憶體不能無限長
_seen_events: dict[str, float] = {}


def _event_key(destination: str, event: dict) -> str | None:
    """取事件唯一鍵；取不到就回 None（放行）。

    以 destination 開頭做前綴，避免不同品牌的鍵互相干擾。
    退路順序：webhookEventId（LINE 每個事件都有，重送時不變）→
    message.id + timestamp（舊版 payload 或測試環境的保險）。
    兩者都沒有時回 None：寧可多處理一次，也不要因為缺欄位就把合法訊息吃掉。
    """
    event_id = str(event.get("webhookEventId") or "").strip()
    if event_id:
        return f"{destination}:{event_id}"
    message = event.get("message")
    message_id = str((message or {}).get("id") or "").strip() if isinstance(message, dict) else ""
    if message_id:
        return f"{destination}:{message_id}:{event.get('timestamp')}"
    return None


def _join_source(event: dict) -> str | None:
    """從加好友事件取出來源參數。

    LINE 的加好友網址可以帶 `?liff.state=` 或在 postback 帶 data，但真正通用的是
    **加好友時的 follow 事件不帶來源**——來源要靠「不同入口用不同 LINE 帳號或
    不同 rich menu」來區分，或靠顧客第一句話裡的活動碼。
    這裡先取 LINE 官方會給的欄位，取不到就回 None；階段 A 建入口時會決定
    實際的來源標記方式（那是產品決定，不是這一層的事）。
    """
    source = event.get("source") or {}
    # follow 事件在部分情境會帶 `deliveryContext` 或自訂 query，先留鉤子。
    for key in ("followSource", "joinSource"):
        value = str(event.get(key) or "").strip()
        if value:
            return value[:200]
    value = str(source.get("followSource") or "").strip()
    return value[:200] if value else None


async def _record_member_event(app, tenant, event: dict, event_type: str,
                               account_id: int = 0) -> None:
    """把 LINE 事件記進會員檔案與事件流。

    掛成獨立 task 而不是擋在回覆前面：顧客的回覆不該等我們寫完統計。
    members.record_event 自己吞例外，所以這裡不需要再包一層 try。

    帶上事件的真實發生時間：背景任務誰先寫完不代表誰先發生，而封鎖旗標
    的正確性靠的是事件時間而不是寫入時間（Codex 審查 Major 4）。
    """
    pool = getattr(app.state, "pool", None)
    if pool is None:
        return
    user_id = str((event.get("source") or {}).get("userId") or "").strip()
    if not user_id:
        return
    await members.record_event(
        pool, tenant_id=tenant.id, channel="line", external_user_id=user_id,
        event_type=event_type, source=_join_source(event),
        occurred_at=_event_time(event), channel_account_id=account_id,
        payload={"webhook_event_id": event.get("webhookEventId") or ""})


async def _record_menu_click(app, tenant, event: dict, account_id: int) -> None:
    """把 postback 記成會員的興趣訊號。

    掛成獨立 task：顧客按下按鈕之後該看到的是回應，不是等我們寫完統計。
    member_activity.record_menu_click 自己吞例外，這裡不必再包一層。
    """
    pool = getattr(app.state, "pool", None)
    if pool is None:
        return
    user_id = str((event.get("source") or {}).get("userId") or "").strip()
    if not user_id:
        return
    await member_activity.record_menu_click(
        pool, tenant_id=tenant.id, channel="line", external_user_id=user_id,
        postback_data=str((event.get("postback") or {}).get("data") or ""),
        channel_account_id=account_id)


# ------------------------------------------------------------ 表單多輪收答
#
# 顧客端填表單的唯一入口（2026-09-07 之前沒有任何一個）。按鈕的 postback data 帶
# `action=form&form=<slug>`（抽獎：`action=lottery&lottery=<slug>`）就開始一題一題問，
# 狀態機在 app/form_flow.py（純函式），落地走既有的 forms.submit／lottery.enter，
# 名額、候補、一人一筆、完成貼標全部沿用。全程 Reply，沒有任何 push。
FORM_ACTION = "form"
LOTTERY_ACTION = "lottery"
FORM_ABANDON_EVENT = "form_abandon"

# 品牌牆寫在 WHERE 裡：別家品牌的 slug 從這個帳號按進來，得到的是「找不到」，
# 跟「沒這份表單」同一句話——不告訴對方隔壁有什麼。
_FORM_BY_SLUG = """
    SELECT id, tenant_id, slug, title, kind, status, opens_at, closes_at, capacity,
           completion_tag_slug, NOW() AS db_now
      FROM forms WHERE tenant_id = $1 AND slug = $2
"""
_FORM_BY_ID = """
    SELECT id, tenant_id, slug, title, kind, status, opens_at, closes_at, capacity,
           completion_tag_slug, NOW() AS db_now
      FROM forms WHERE tenant_id = $1 AND id = $2
"""
_LOTTERY_BY_SLUG = """
    SELECT id, entry_form_id, status, opens_at, closes_at, NOW() AS db_now
      FROM lotteries WHERE tenant_id = $1 AND slug = $2
"""
_FORM_NOT_AVAILABLE = "這份表單目前不開放填寫。"


def _form_entry(event: dict) -> tuple[str, str] | None:
    """這顆按鈕是不是表單入口。回 (kind, slug)；不是就 None。

    兩種寫法都認：

        action=form&form=sep-signup     長寫法，手寫 postback 或程式產生時用
        action=form.sep-signup          **選單按鈕用的簡寫**

    為什麼要有簡寫：圖文選單的每一顆按鈕只填得了一個「動作代號」欄位
    （`rich_menus._postback_data` 產的是 `action=<代號>&menu=<選單>&i=<第幾顆>`，
    menu 與 i 由系統填）。沒有簡寫的話，後台就得多一個「這顆按鈕要開哪份表單」的欄位，
    而動作代號本來就允許點號（`ACTION_PATTERN`），所以 `form.sep-signup` 今天就存得進去。
    這樣一顆表單入口按鈕完全不需要改選單那一側的資料結構。

    **slug 空的時候回 (kind, "") 而不是 None**（例如動作代號是 `form.`）：
    回 None 會讓它掉到「一般選單按鈕」那條路——只記事件、一句話都不回。
    而 `form.no-such-form` 走的是「這份表單目前不開放填寫」。同一種打錯（表單代號沒填對）
    一個有話說、一個沉默，而沉默的那個看起來最像正常按鈕。這個不對稱是**簡寫這個改動
    自己製造的**，所以由它自己收掉：空 slug 查不到表單，自然走到同一句「不開放填寫」。

    （存的時候另有一道：`rich_menus` 會擋下 `form.` 這種空段的動作代號，
    所以正常情況走不到這裡。這裡守的是繞過後台直接送進來的事件。）
    """
    data = str((event.get("postback") or {}).get("data") or "")
    _source, payload = member_activity.parse_postback(data)
    params = payload.get("params") or {}
    action = str(params.get("action") or "")
    if action in (FORM_ACTION, LOTTERY_ACTION):
        return (action, (params.get(action) or "").strip().lower())
    kind, dot, slug = action.partition(".")
    if dot and kind in (FORM_ACTION, LOTTERY_ACTION):
        return (kind, slug.strip().lower())
    return None


async def _start_form_flow(app, tenant, event: dict, access_token: str, account_id: int) -> bool:
    """postback 是表單入口就開始收答並回第一題。回 True＝已處理（不論成功與否都已回覆）。"""
    entry = _form_entry(event)
    if entry is None:
        return False
    action, slug = entry
    user_id = str((event.get("source") or {}).get("userId") or "").strip()
    reply_token = event.get("replyToken")
    pool = getattr(app.state, "pool", None)
    if not user_id or not reply_token or pool is None:
        return True
    store = app.state.store
    conv = await store.get_or_create_conversation(tenant.id, "line", user_id)

    handoff = await _active_handoff_flow(store, conv["id"])
    if handoff and handoff.get("step") not in {"idle", "confirm", "complete"}:
        # 客服留言填到一半：照既有那段的順序，留言優先，不在中間插一份表單。
        text = "您的客服留言還沒填完，先把留言完成（或按「取消留言」），再來填這份表單。"
        await store.save_message(conv["id"], "assistant", text)
        await reply(reply_token, text, access_token)
        return True

    lottery_id = None
    async with pool.acquire() as conn:
        if action == LOTTERY_ACTION:
            row = await conn.fetchrow(_LOTTERY_BY_SLUG, tenant.id, slug)
            if row is None:
                form = None
            else:
                # 抽獎自己的狀態在開始時就先擋：答完五題才被告知「不收報名」是最差的體驗。
                # 時間窗口的細節（早鳥截止等）交給 lottery.enter 在送出時再驗一次。
                if row["status"] != lottery.OPEN:
                    text = f"這場抽獎目前是「{row['status']}」，現在不收報名。"
                    await store.save_message(conv["id"], "assistant", text)
                    await reply(reply_token, text, access_token)
                    return True
                lottery_id = row["id"]
                form = await conn.fetchrow(_FORM_BY_ID, tenant.id, row["entry_form_id"])
        else:
            form = await conn.fetchrow(_FORM_BY_SLUG, tenant.id, slug)
        if form is None:
            await store.save_message(conv["id"], "assistant", _FORM_NOT_AVAILABLE)
            await reply(reply_token, _FORM_NOT_AVAILABLE, access_token)
            return True
        problem = forms._opening_problem(form, form["db_now"])
        if problem:
            await store.save_message(conv["id"], "assistant", problem[1])
            await reply(reply_token, problem[1], access_token)
            return True
        questions = await forms._load_questions(conn, form["id"])

    # member_id 一開始就要拿到（upsert），不然答完五題才發現沒有會員列、五題白答，
    # 而顧客看到的會是一句技術錯誤、form_responses 卻是空的——跟表單貼標壞掉那次同形。
    member_id = await members.ensure_member(
        pool, tenant_id=tenant.id, channel="line", external_user_id=user_id,
        channel_account_id=account_id)
    if member_id is None:
        logger.error("表單無法開始：建會員失敗 tenant=%s form=%s", tenant.slug, slug)
        text = "現在暫時無法開始填寫，請稍後再試一次。"
        await store.save_message(conv["id"], "assistant", text)
        await reply(reply_token, text, access_token)
        return True

    started = form_flow.start(dict(form), questions, member_id=member_id, lottery_id=lottery_id)
    await store.set_form_flow(conv["id"], started.state)
    await store.save_message(conv["id"], "assistant", started.text)
    await reply(reply_token, started.text, access_token, started.options)
    return True


async def _submit_form_flow(pool, state: dict, answers: dict) -> str:
    """答完了：落地並回一句人看得懂的結果。名額、候補、一人一筆由 forms.submit 決定。"""
    title = state.get("title") or state.get("slug") or "表單"
    try:
        if state.get("lottery_id"):
            result = await lottery.enter(pool, lottery_id=int(state["lottery_id"]),
                                         member_id=int(state["member_id"]), answers=answers)
        else:
            result = await forms.submit(pool, form_id=int(state["form_id"]),
                                        member_id=int(state["member_id"]), answers=answers)
    except (forms.FormError, lottery.LotteryError) as exc:
        # 開著的時候開始填、填到一半被關掉／截止：原因照實講，不說「送出失敗」。
        return f"這份「{title}」沒有送出：{exc}"
    if result.get("waitlisted"):
        return f"「{title}」的名額已經滿了，已幫您排入候補；有位子時會再通知您。"
    if result.get("updated"):
        return f"您之前填過「{title}」，這次的答案已經更新，謝謝！"
    return f"「{title}」已送出，謝謝您！"


async def _continue_form_flow(app, conv: dict, state: dict, text: str,
                              reply_token: str, access_token: str) -> None:
    """表單進行中收到一句話：交給狀態機，答完就落地。"""
    store = app.state.store
    pool = app.state.pool
    async with pool.acquire() as conn:
        questions = await forms._load_questions(conn, int(state["form_id"]))
    step = form_flow.advance(questions, state, text)
    await store.save_message(conv["id"], "user", text)
    if step.complete:
        try:
            reply_text = await _submit_form_flow(pool, state, step.state["answers"])
        except Exception:  # noqa: BLE001 - 落地炸了不能讓顧客收不到回覆，狀態留著讓他重答最後一題
            logger.exception("表單送出失敗 form=%s（顧客識別不寫入 log）", state.get("slug"))
            reply_text = "送出時出了點問題。請再回答一次最後一題，我會重新送出。"
            await store.save_message(conv["id"], "assistant", reply_text)
            await reply(reply_token, reply_text, access_token)
            return
        await store.set_form_flow(conv["id"], dict(form_flow.IDLE))
        options: list[str] = []
    else:
        await store.set_form_flow(conv["id"], step.state)
        reply_text, options = step.text, step.options
    await store.save_message(conv["id"], "assistant", reply_text)
    await reply(reply_token, reply_text, access_token, options)


async def _abandon_form_flow(app, tenant, conv: dict, user_id: str, state: dict) -> None:
    """沒答完超過時限：靜默清掉，但留一筆事件——不然「他放棄了」跟「他從沒開始」長得一樣。
    帳號座標由 members.record_event 依啟用中的 LINE 帳號補上（E2）。"""
    store = app.state.store
    await store.set_form_flow(conv["id"], dict(form_flow.IDLE))
    await members.record_event(
        app.state.pool, tenant_id=tenant.id, channel="line", external_user_id=user_id,
        event_type=FORM_ABANDON_EVENT,
        source=member_activity.FORM_PREFIX + str(state.get("slug") or ""),
        payload={"idx": state.get("idx"), "started_at": state.get("started_at")})


def _event_time(event: dict) -> datetime | None:
    """LINE 的 timestamp 是毫秒 epoch。取不到就回 None（由資料庫用 NOW()）。"""
    raw = event.get("timestamp")
    if not isinstance(raw, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(raw / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _is_replayed_event(key: str, now: float) -> bool:
    """回傳 True 代表這個事件在時間窗內已經處理過，應該安靜丟棄。"""
    seen_at = _seen_events.get(key)
    if seen_at is not None and now - seen_at < _EVENT_TTL_SECONDS:
        return True
    if len(_seen_events) >= _EVENT_CACHE_MAX:
        for stale in [k for k, ts in _seen_events.items() if now - ts >= _EVENT_TTL_SECONDS]:
            _seen_events.pop(stale, None)
        if len(_seen_events) >= _EVENT_CACHE_MAX:
            # 尖峰時清不出空間：丟最舊的一批。寧可縮短去重視窗，也不讓字典無上限成長。
            for stale, _ts in sorted(_seen_events.items(), key=lambda kv: kv[1])[:_EVENT_CACHE_MAX // 5]:
                _seen_events.pop(stale, None)
    _seen_events[key] = now
    return False


async def _post(path: str, payload: dict, token: str) -> bool:
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(f"{LINE_API}{path}", json=payload, headers=headers)
        if resp.status_code >= 400:
            logger.error("LINE API %s 失敗 status=%s（回應內容不寫入 log）", path, resp.status_code)
            return False
        return True


async def show_loading(user_id: str, token: str, seconds: int = 20) -> None:
    """顯示「輸入中」動畫。RAG 要跑幾秒，沒有這個客戶會以為機器人掛了。"""
    await _post("/chat/loading/start",
                {"chatId": user_id, "loadingSeconds": seconds}, token)


def _text_message(text: str, options: list[str] | None = None) -> dict:
    message = {"type": "text", "text": text[:4900]}
    if options:
        message["quickReply"] = {"items": [
            {"type": "action", "action": {"type": "message", "label": label[:20], "text": label}}
            for label in options[:13]
        ]}
    return message


def _non_text_notice(message_type: str) -> str:
    if message_type == "image":
        return ("圖片收到囉 📷\n"
                "目前智能客服無法辨識圖片內容，但可以先保存給人員後續查看。請再用文字描述畫面或問題，也請不要傳身分證、醫療紀錄等敏感個資。")
    return "這則訊息我收到了，但目前只能穩定處理文字。麻煩您用文字描述問題，我會接著幫您整理。"


# 顧客沒收到回覆時，日誌裡的固定標記。
#
# 用一個不會出現在別處的字串，是為了讓「這件事一週發生幾次」變成一個
# 數得出來的問題。在這之前它連數都數不出來——`_post` 有記一行錯誤，
# 但那行跟「載入動畫送失敗」「推播送失敗」混在一起，分不出哪一則是
# 顧客問了問題卻沒得到答案。
REPLY_NOT_DELIVERED = "LINE_REPLY_NOT_DELIVERED"


def _note_reply_failure() -> None:
    """回覆沒送到，留下一個數得出來的紀錄。

    **這不是修好，是讓它可以被發現。**

    真正的修法要先回答一個產品問題：送失敗之後要做什麼？重試多半沒用
    （reply token 約一分鐘就失效）；改用 push 要錢，而輕用量方案每月
    200 則不可加購；標記對話等人處理則需要有人在看。三條路的代價差很多，
    而我們現在連「一週發生幾次」都不知道。

    所以先做到數得出來，再拿真實數字決定值不值得花那個代價。
    在那之前，這裡刻意不重試、不改送 push、不改變顧客拿到的東西。

    不記顧客識別碼也不記訊息內容：這一行的用途是計數與告警，
    而個資不該為了計數而外流到日誌裡（同一條規則見
    tests/test_provider_online_usage.py 的 log 護欄）。
    """
    logger.error("%s 顧客沒有收到這一則回覆；系統的對話紀錄會顯示已回覆，"
                 "兩者不一致。（不記識別碼與內容）", REPLY_NOT_DELIVERED)


async def reply(reply_token: str, text: str, token: str,
                options: list[str] | None = None) -> bool:
    """回覆訊息——這是免費的，不計入方案則數。

    回傳「有沒有真的送到」。在 2026-09-06 之前這裡回 None，
    `_post` 的成敗被丟掉——而呼叫端的順序是**先寫進對話紀錄、再送出**，
    所以送失敗的結果是：顧客什麼都沒收到、紀錄說我們回了、沒有人知道。
    那筆「沒答到」也不會出現在知識缺口報表裡，因為紀錄上有一則客服回覆。
    """
    # 團隊 2026-11-12:從收訊起算、首則 ≥1.5s；連發第 2 則起立即
    await response_delay.maybe_delay_from_context()
    delivered = await _post("/message/reply", {
        "replyToken": reply_token,
        "messages": [_text_message(text, options)],
    }, token)
    if not delivered:
        _note_reply_failure()
    return delivered


async def reply_messages(reply_token: str, messages: list[dict], token: str) -> bool:
    """回覆一組已經組好的訊息物件（輪播卡走這裡，`reply()` 只送得出純文字）。

    與 `reply()` 一樣是免費的 reply message，不是計費的 push。
    訊息物件的每一條上限（一次最多 5 則、輪播最多 10 張、按鈕數要一致）
    由 `app/line_messages.py` 把關，這裡不重寫一份會漂移的檢查。
    """
    # 團隊 2026-11-12:從收訊起算、首則 ≥1.5s；連發第 2 則起立即
    await response_delay.maybe_delay_from_context()
    delivered = await _post("/message/reply",
                            {"replyToken": reply_token, "messages": messages}, token)
    if not delivered:
        _note_reply_failure()
    return delivered


# ------------------------------------------------- 商品卡與取貨據點的接線點
#
# 這兩個模組（app/product_cards.py、app/pickup_points.py）本來就做好了、測試也綠，
# 但在這一刀之前這個通道一次都沒有呼叫過它們：顧客問「有什麼產品」拿到的是
# 一段固定文字，傳一個位置訊息過來只會拿到「目前只能穩定處理文字」。
# 能力存在而沒有呼叫端，對顧客而言就等於不存在。

# 問答那一側要接的兩個意圖。用 `line_menu` 既有的意圖代碼當鍵，**不自己再寫一套
# 關鍵字比對**：`line_menu.detect` 光是 product 就認得二十幾種問法（「你們賣什麼」
# 「介紹一下商品」「這東西是幹嘛的」…），另寫一套只會抄不完、也抄不對，
# 而且同一句話在兩個地方各判斷一次，兩邊遲早不一致。
PRODUCT_MENU_KINDS = {"product"}
PICKUP_MENU_KINDS = {"purchase_location"}

# 問答回據點清單時一次列幾個。比「最近的三個」多——這裡沒有座標可以排序，
# 顧客要的是「你們大概在哪些地方」；但仍然要有上限，一則訊息塞不下三十個地址。
PICKUP_LIST_LIMIT = 5


async def _reply_nearest_points(app, event: dict, tenant, access_token: str) -> None:
    """顧客傳了一個位置訊息 → 回「離這裡最近的幾個取貨點」。

    位置訊息是顧客唯一一次主動說「我在這裡」的時機，而在這之前它落在
    「非文字訊息」那個分支裡，只會拿到一句「目前只能穩定處理文字」——
    那句話對一個已經把自己位置交出來的人，等於白問。

    距離那句話刻意講明是直線距離：`pickup_points` 用的是 Haversine，
    算的是地球表面的大圓距離，一條河、一條高速公路都不在它的計算裡
    （理由見那個模組開頭）。不說明的話，顧客會拿「0.8 公里」當成走路八分鐘。

    座標一律不寫進 log：那是顧客當下的實際位置，比 userId 更敏感。
    """
    token = event.get("replyToken")
    if not token:
        return
    message = event.get("message") or {}
    try:
        points = await pickup_points.nearest_points(
            app.state.pool, tenant.id,
            message.get("latitude"), message.get("longitude"))
    except pickup_points.PickupPointError:
        # 壞座標不能靜靜當成 (0, 0)：那會回一組「離幾內亞灣最近」的據點，
        # 而那個答案看起來跟正確答案一樣理直氣壯。
        logger.warning("位置訊息的座標不合法，改請顧客用文字說地區（座標不寫入 log）")
        await reply(token,
                    "這個位置我讀不出來 🙏 麻煩您直接打上想去的地區（例如「台中」），"
                    "我幫您找最近的取貨點。",
                    access_token, ["聯絡客服人員"])
        return
    except Exception:
        logger.exception("查詢最近據點失敗 tenant=%s", tenant.slug)
        await reply(token,
                    "位置我收到了，但這邊查詢據點時出了點狀況 🙏 "
                    "麻煩您直接打上想去的地區，我再幫您找。",
                    access_token, ["聯絡客服人員"])
        return

    body = pickup_points.format_points(points, with_distance=True)
    if points:
        body = ("幫您找了離這個位置最近的取貨點 📍\n\n" + body
                + "\n\n（距離是直線距離，實際路程會再遠一些。）")
    await reply(token, body, access_token, ["購買地點", "聯絡客服人員"])


async def _catalog_messages(app, tenant, menu_kind: str, menu_text: str,
                            menu_options: list[str]) -> list[dict] | None:
    """選單意圖 → 「原本那段文字 ＋ 真的資料」兩則訊息；沒有資料就回 None。

    回 None 是**正常**狀況（這個品牌還沒填任何商品或據點），呼叫端照原本的
    純文字回覆就好——退回文字比回一則空卡片好得多。組卡片失敗（例如有人把
    說明填到超過上限）也回 None：一個組不出來的卡片不該讓整段回覆消失。

    文字在前、卡片在後，而快速回覆掛在**最後一則**上——LINE 只顯示最後一則
    訊息的 quickReply，掛在第一則會安靜地不出現。
    """
    pool = getattr(app.state, "pool", None)
    if pool is None:
        return None
    try:
        if menu_kind in PRODUCT_MENU_KINDS:
            tail = await product_cards.product_cards_for(pool, tenant.id)
        elif menu_kind in PICKUP_MENU_KINDS:
            points = await pickup_points.list_points(
                pool, tenant.id, limit=PICKUP_LIST_LIMIT)
            tail = _text_message(pickup_points.format_points(points)) if points else None
        else:
            return None
        if tail is None:
            return None
        if menu_options:
            # 快速回覆的形狀只有 _text_message 一份實作，這裡借它的產物而不是抄一份：
            # 抄一份的話，哪天標籤長度上限改了，只會有一邊跟著改。
            quick = _text_message("", menu_options).get("quickReply")
            if quick:
                tail = dict(tail)
                tail["quickReply"] = quick
        # as_request 也放在 try 裡面：它會擋下「一次超過 5 則」這種組合，
        # 而那種失敗不該讓顧客連原本那段文字都收不到。
        return line_messages.as_request([_text_message(menu_text), tail])
    except Exception:
        logger.exception("組不出商品卡／據點清單 tenant=%s kind=%s", tenant.slug, menu_kind)
        return None


async def push(user_id: str, text: str, token: str) -> bool:
    """主動推播——這會計費。只在 reply token 已失效時當退路使用。"""
    logger.warning("改用 push message（會計費；顧客識別不寫入 log）")
    return await _post("/message/push", {
        "to": user_id,
        "messages": [{"type": "text", "text": text[:4900]}],
    }, token)



def _neutral_flag(tenant) -> dict:
    """非 UT 品牌的留言流程要用不提品牌的文字（見 handoff_flow.offer 的說明）。"""
    return {} if speaks_as_owner(tenant) else {"neutral": True}

async def _start_line_support_wait(app, conversation_id: int, text: str,
                                   reply_token: str, user_id: str,
                                   access_token: str, tenant=None) -> None:
    """LINE 按下客服後先看有沒有人在線：有人才進等待，沒人直接留言。

    規格 §4.3「不要假裝有人」：無人在線（含非服務時間、查詢失敗 fail-closed）
    不進等待動畫、不發進度，直接陪顧客留客服小紙條。
    """
    store = app.state.store
    status = await service_status(getattr(app.state, "pool", None),
                                  tenant.id if tenant else 0, tenant=tenant)
    if not status.get("agent_online"):
        contact_step = advance(offer("user_request", tenant=tenant).state, "確認聯絡客服")
        await store.set_handoff_flow(conversation_id, contact_step.state)
        # 2026-11-04 團隊：直說「客服不在線」，不再用「暫時不在線＋陪您留小紙條」
        # 的雙層包裝。offline_notice（像「今晚暫停服務」）仍優先沿用，因為那是
        # 在講具體時間資訊；服務時間內剛好沒人在線走這條簡短版。
        offline_intro = status.get("offline_notice") or (
            f"客服人員目前不在線（服務時間：{status.get('hours', '週一至週五 09:00–18:00')}）。"
        )
        message = _with_line_status(f"{offline_intro}\n\n{contact_step.text}",
                                    LINE_STATUS_HUMAN_FORM)
        await store.save_message(conversation_id, "user", text)
        await store.save_message(conversation_id, "assistant", message,
                                 model_used="line-support-offline-form")
        await reply(reply_token, message, access_token,
                    contact_step.options or ["取消留言"])
        return

    message = _with_line_status(LINE_SUPPORT_WAITING_TEXT, LINE_STATUS_WAITING_HUMAN)
    await store.set_handoff_flow(conversation_id, {
        "step": LINE_WAITING_AGENT_STEP,
        "reason": "user_request", **_neutral_flag(tenant),
    })
    await store.save_message(conversation_id, "user", text)
    await store.save_message(conversation_id, "assistant", message,
                             model_used="line-support-waiting")
    await reply(reply_token, message, access_token, ["先留下資料", "繼續問智能客服"])
    asyncio.create_task(_line_handoff_waiting_nudges(app, conversation_id, user_id, access_token))


async def _continue_line_support_wait(app, conversation_id: int, text: str,
                                      reply_token: str, access_token: str,
                                      tenant) -> None:
    """等待人工期間，讓顧客可提前留下資料或取消。"""
    store = app.state.store
    if text.strip() in {"繼續問智能客服", "取消留言", "先不用"}:
        cancelled = advance({"step": "confirm", "reason": "user_request", **_neutral_flag(tenant)}, "繼續問智能客服")
        cancelled_text = _with_line_status(cancelled.text, LINE_STATUS_BOT)
        await store.set_handoff_flow(conversation_id, cancelled.state)
        await store.save_message(conversation_id, "user", text)
        await store.save_message(conversation_id, "assistant", cancelled_text)
        await reply(reply_token, cancelled_text, access_token)
        return

    contact_step = advance(offer("user_request", tenant=tenant).state, "確認聯絡客服")
    if text.strip() in {"先留下資料", "確認聯絡客服", "聯絡客服人員"}:
        next_step = contact_step
    else:
        next_step = advance(contact_step.state, text,
                            handoff_reply_notice(tenant=tenant))

    if next_step.store_user_text:
        await store.save_message(conversation_id, "user", text)
    else:
        await store.save_message(conversation_id, "system", "sensitive_contact_input_rejected:not_stored")
    next_text = _with_line_status(next_step.text, LINE_STATUS_HUMAN_FORM)
    await store.set_handoff_flow(conversation_id, next_step.state)
    await store.save_message(conversation_id, "assistant", next_text)
    if next_step.complete:
        await store.create_handoff(
            conversation_id,
            next_step.state.get("reason", "user_request"),
            "zh-TW",
            tenant,
        )
        _contact = contact_summary(next_step.state)
        await store.append_handoff_contact(conversation_id, _contact)
        asyncio.create_task(notify_contact_completed_safely(
            app, tenant, conversation_id, _contact))
    await reply(reply_token, next_text, access_token, next_step.options)


async def _line_handoff_waiting_nudges(app, conversation_id: int, user_id: str,
                                       access_token: str) -> None:
    """LINE reply token 只能用一次；等待進度必須改用 push。"""
    store = app.state.store
    for text in LINE_SUPPORT_PROGRESS_TEXTS:
        await asyncio.sleep(10)
        flow = await _active_handoff_flow(store, conversation_id)
        if not flow or flow.get("step") != LINE_WAITING_AGENT_STEP:
            return
        status_text = _with_line_status(text, LINE_STATUS_WAITING_HUMAN)
        await push(user_id, status_text, access_token)
        await store.save_message(conversation_id, "assistant", status_text,
                                 model_used="line-support-waiting-progress")

    await asyncio.sleep(10)
    flow = await _active_handoff_flow(store, conversation_id)
    if not flow or flow.get("step") != LINE_WAITING_AGENT_STEP:
        return
    contact_step = advance({**offer("user_request").state, **({"neutral": True} if flow.get("neutral") else {})}, "確認聯絡客服")
    await store.set_handoff_flow(conversation_id, contact_step.state)
    message = _with_line_status(f"{LINE_SUPPORT_BUSY_PREFIX}\n\n{contact_step.text}", LINE_STATUS_HUMAN_FORM)
    await store.save_message(conversation_id, "assistant", message,
                             model_used="line-support-waiting-timeout")
    await push(user_id, message, access_token)


async def _capture_line_image(app, event: dict, tenant, access_token: str) -> None:
    """Webhook 回應後才下載，避免 LINE 等待；圖片不進入聊天核心或模型。"""
    from ..media_store import MediaValidationError, create_record, finish_record, save_private_image
    user_id = event.get("source", {}).get("userId")
    message_id = event.get("message", {}).get("id")
    if not user_id or not message_id:
        return
    conv = await app.state.store.get_or_create_conversation(tenant.id, "line", user_id)
    record_id, created = await create_record(app.state.pool, tenant.id, conv["id"], "line", message_id)
    if not created:
        return
    try:
        headers = {"Authorization": f"Bearer {access_token}"}
        async with httpx.AsyncClient(timeout=20) as client:
            async with client.stream("GET", f"{LINE_DATA_API}/message/{message_id}/content",
                                     headers=headers) as response:
                response.raise_for_status()
                content_type = response.headers.get("content-type", "")
                chunks = bytearray()
                async for chunk in response.aiter_bytes():
                    chunks.extend(chunk)
                    if len(chunks) > settings.media_max_bytes:
                        raise MediaValidationError("MEDIA_TOO_LARGE", "圖片不可超過 10 MB")
        storage_key, size = await asyncio.to_thread(
            save_private_image, tenant.id, bytes(chunks), content_type
        )
        await finish_record(app.state.pool, record_id, storage_key=storage_key,
                            content_type=content_type.split(";", 1)[0], byte_size=size)
        await app.state.store.save_message(conv["id"], "system", "customer_image_stored:not_sent_to_ai")
    except asyncio.CancelledError:
        await finish_record(app.state.pool, record_id, error_code="LINE_MEDIA_CANCELLED_RETRYABLE")
        raise
    except MediaValidationError as exc:
        await finish_record(app.state.pool, record_id, error_code=exc.code)
        logger.warning("LINE 圖片拒絕：tenant=%s code=%s", tenant.slug, exc.code)
    except Exception:
        await finish_record(app.state.pool, record_id, error_code="LINE_MEDIA_FETCH_FAILED")
        logger.exception("LINE 圖片下載失敗：tenant=%s", tenant.slug)


def _finish_media_task(app, task: asyncio.Task) -> None:
    app.state.media_tasks.discard(task)
    try:
        task.result()
    except asyncio.CancelledError:
        logger.warning("LINE 圖片背景保存於關機時取消")
    except Exception:
        logger.exception("LINE 圖片背景任務未預期失敗")


@router.post("/webhook/line")
async def line_webhook(request: Request, x_line_signature: str = Header(default="")):
    """多品牌 webhook：所有品牌共用這一個網址，靠 destination 分流。

    順序很重要：
      1. 解析 body 取出 destination（只是讀取，尚未信任任何內容）
      2. 用 destination 查出是哪個品牌
      3. 用「該品牌」的 channel_secret 驗簽
      4. 驗過才逐事件去重（擋重放與官方重送）
      5. 沒被去重掉的事件才真的處理
    查不到品牌一律 403——不可退回預設品牌，否則未註冊來源就能打進知識庫與帳單。
    """
    body = await request.body()

    try:
        payload = json.loads(body)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid json")

    destination = payload.get("destination", "")
    found = request.app.state.tenants.by_line_destination(destination)
    if not found:
        logger.warning("未註冊的 LINE destination：%s", destination)
        raise HTTPException(status_code=403, detail="unknown destination")

    tenant, creds = found
    # 帳號座標：同一品牌可以有多個官方帳號，而同一 Provider 底下不同帳號
    # 拿到的 LINE userId 是同一組——不帶這個座標，兩個帳號的會員資料會混在一起
    # （sql/026-multi-oa.sql）。舊資料與單一帳號的品牌都是 0。
    account_id = int(creds.get("_account_id") or 0)
    if not verify_signature(body, x_line_signature, creds.get("channel_secret", "")):
        raise HTTPException(status_code=403, detail="signature verification failed")
    # 這一則請求底下所有寫會員的地方（對話建立、留資、頭像、表單放棄）都用驗簽時解析出來的帳號，
    # 不再各自查「現在啟用的是哪個」——帳號切換時在途的事件才不會被記到新帳號
    # （Codex 異質審查 2026-09-11 r3）。底下 create_task 的任務會繼承這個 context。
    _account_token = members.CURRENT_LINE_EVENT.set((account_id, tenant.id, None))
    try:

        app = request.app
        access_token = creds.get("channel_token", "")

        now = time.monotonic()
        for event in payload.get("events", []):
            # 驗簽之後、動任何昂貴資源之前先擋重放。
            # 重複事件只能「安靜丟棄」：回非 200 會讓 LINE 判定失敗再重送一次，反而更糟。
            key = _event_key(destination, event)
            # 每一則事件各自的身分：底下 create_task／inflight.track 的任務會複製這一刻的 context。
            members.CURRENT_LINE_EVENT.set((account_id, tenant.id, str(event.get("source", {}).get("userId") or "") or None))
            if key and _is_replayed_event(key, now):
                logger.info("略過重複的 LINE 事件（重放或官方重送）：品牌=%s（事件識別不寫入 log）",
                            tenant.slug)
                continue
            if event.get("type") == "follow":
                # 會員事件：加好友當下是唯一拿得到「他從哪個入口進來」的時機，
                # 錯過就永遠算不出來（sql/016-member-core.sql 的設計理由）。
                asyncio.create_task(_record_member_event(app, tenant, event, members.FOLLOW,
                                                        account_id))
                token = event.get("replyToken")
                if token:
                    text, options = welcome_message(tenant)
                    asyncio.create_task(reply(token, text, access_token, options))
                continue
            if event.get("type") == "unfollow":
                # 封鎖是瞬間事件，沒接就沒了；它也是疲勞控制唯一的真實訊號。
                # unfollow 沒有 replyToken——LINE 不允許對封鎖者說話，這是對的。
                asyncio.create_task(_record_member_event(app, tenant, event, members.UNFOLLOW,
                                                        account_id))
                continue
            if event.get("type") == "postback":
                # 顧客點了圖文選單或卡片按鈕。在這之前 postback 是**靜默**的——
                # 事件到了、我們什麼都沒做，那是白白丟掉最好用的興趣訊號：
                # 「他點過什麼」直接就是規格 §4 的自動貼標條件，而且走 postback
                # 用 Reply 回應完全不計費。
                asyncio.create_task(_record_menu_click(app, tenant, event, account_id))
                # 表單／抽獎入口按鈕：除了記事件，還要開始收答（app/form_flow.py）。
                # 走 inflight：這一則顧客按下去是欠他一個回覆的，關機時要等得到。
                if _form_entry(event) is not None:
                    inflight.track(
                        app, _start_form_flow(app, tenant, event, access_token, account_id),
                        kind="line_form_start", tenant=tenant.slug,
                        event_id=str(event.get("webhookEventId") or ""),
                        user_id=str(event.get("source", {}).get("userId") or ""),
                    )
                continue
            if event.get("type") != "message":
                continue
            # 會員事件記在這裡，而不是下面的文字分支：貼圖、影片、檔案都會在
            # 幾行之後 `continue` 掉，掛在文字流程上就會漏掉那些人的互動紀錄
            # （Codex 2026-09-04 審查 Major 2）。這一行的語義是
            # 「LINE 告訴我們這個人送了一則訊息」——不管內容是什麼型別。
            asyncio.create_task(_record_member_event(app, tenant, event, members.MESSAGE,
                                                    account_id))
            message_type = event.get("message", {}).get("type")
            if message_type == "location":
                # 位置訊息在這之前掉進下面那個「非文字」分支，只拿得到一句
                # 「目前只能穩定處理文字」——對一個剛把自己位置交出來的人，那等於白問。
                # 同樣登記進帳本：顧客交出了自己的位置，這一則欠他一個回覆。
                inflight.track(
                    app, _reply_nearest_points(app, event, tenant, access_token),
                    kind="line_location_message", tenant=tenant.slug,
                    event_id=str(event.get("webhookEventId") or ""),
                    user_id=str(event.get("source", {}).get("userId") or ""),
                )
                continue
            if message_type != "text":
                # 圖片、貼圖等非文字訊息：直接回一句提示，不要靜默。
                token = event.get("replyToken")
                if token:
                    notice = _non_text_notice(message_type)
                    asyncio.create_task(reply(
                        token, notice, access_token))
                if message_type == "image":
                    task = asyncio.create_task(_capture_line_image(app, event, tenant, access_token))
                    tasks = app.state.media_tasks
                    tasks.add(task)
                    task.add_done_callback(lambda completed: _finish_media_task(app, completed))
                continue

            # 關鍵：不 await，立刻回 200 給 LINE。
            # 但要登記進帳本：回了 200 之後 LINE 就不會再送這一則了，這個 task
            # 是顧客那句話**唯一**的存在。沒人追蹤的話，關機時它會連同「有人問過」
            # 這件事一起消失（見 app/inflight.py）。
            inflight.track(
                app, _handle_event(app, event, tenant, access_token),
                kind="line_text_message", tenant=tenant.slug,
                event_id=str(event.get("webhookEventId") or ""),
                user_id=str(event.get("source", {}).get("userId") or ""),
            )

    finally:
        # 派發中途拋例外也要 reset（Codex r5 F5）。已建立的背景 Task 各自持有 context 的副本，不受影響。
        members.CURRENT_LINE_EVENT.reset(_account_token)
    return {"ok": True}


async def _handle_event(app, event: dict, tenant, access_token: str) -> None:
    user_id = event["source"].get("userId")
    text = event["message"]["text"]
    reply_token = event["replyToken"]

    # 團隊 2026-11-12:從收到顧客訊息起算、下游 reply 延遲到 ≥1.5s
    # LINE event.timestamp 是 ms epoch、轉成 wall-clock seconds
    event_ts_ms = event.get("timestamp")
    if event_ts_ms:
        response_delay.WEBHOOK_RECEIVED_AT.set(float(event_ts_ms) / 1000.0)
    else:
        response_delay.WEBHOOK_RECEIVED_AT.set(time.time())

    if not user_id:
        return

    store = app.state.store
    core = app.state.core

    try:
        # 這一步順手確保會員存在；帳號 id 由 Store 依啟用中的 LINE 帳號補上（E2；假 store 只吃三個參數）。
        conv = await store.get_or_create_conversation(tenant.id, "line", user_id)

        # 團隊 2026-11-18 ut-channel-auto-reply-20261118：這個品牌的 LINE 入口
        # 若關掉 AI 自動回覆、訊息只進 conversations 表供客服人工處理、不觸發
        # handoff_flow / line_menu / AI、不送 reply。_record_member_event(MESSAGE)
        # 在上游 webhook 層（L1002）已經記過會員活動了、這裡不重複記。
        if not tenant.channel_auto_reply_enabled("line"):
            await store.save_message(conv["id"], "user", text)
            logger.info(
                "tenant=%s channel=line auto_reply=False: stored to inbox, no reply",
                tenant.id,
            )
            return

        flow = await _active_handoff_flow(store, conv["id"])
        # getattr 同 _refresh_memory_if_supported：既有測試的假 store 沒有這兩支。
        # 正式的 Store 一定有；假物件沒有時等於「沒有進行中的表單」。
        get_form_flow = getattr(store, "get_form_flow", None)
        form_state = await get_form_flow(conv["id"]) if get_form_flow else None
        if form_state and form_flow.is_expired(form_state):
            # 答到一半跑掉、隔天才回來：不能讓他收到第四題。清掉、記事件、當一般訊息處理。
            await _abandon_form_flow(app, tenant, conv, user_id, form_state)
            form_state = None
        if _is_support_command(text):
            if form_state:
                # 填表單填到一半要找客服：客服優先，表單作廢（照既有順序：客服指令在最前面）。
                await store.set_form_flow(conv["id"], dict(form_flow.IDLE))
            await _start_line_support_wait(app, conv["id"], text, reply_token, user_id, access_token, tenant)
            return

        if flow and flow.get("step") == LINE_WAITING_AGENT_STEP:
            await _continue_line_support_wait(app, conv["id"], text, reply_token, access_token, tenant)
            return

        if form_state and not (flow and flow.get("step") not in {"idle", "confirm", "complete"}):
            await _continue_form_flow(app, conv, form_state, text, reply_token, access_token)
            return

        if flow and flow.get("step") == "complete":
            await store.set_handoff_flow(conv["id"], {"step": "idle"})
            flow = None

        if (flow and flow.get("step") not in {"idle", "confirm"}):
            # 插問也要過品牌過濾：不然非 UT 品牌在留言途中問「產品介紹」，
            # 會拿到 UT 的答案（或 response 回 None 直接壞掉）。
            decision = classify_active_flow_input(
                flow, text, detect_menu_fn=lambda t: detect_menu_for(tenant, t))
            if decision.action == "interrupt" and decision.menu_kind:
                # 插問：回答問題，流程狀態原封不動（已填資料不清空）。
                # 2026-11-04 團隊：「剛才那格還在等您」首次附一次就好；
                # 第二次以後插問只回純答案，不再黏催促尾巴。
                already_reminded = bool(flow.get("pause_reminder_sent"))
                menu_text, menu_options = menu_response(
                    decision.menu_kind, tenant=tenant)
                # 團隊 2026-11-06 A2：插問捷徑也要潤稿
                menu_text = await reply_rewriter.humanize_if_whitelisted(
                    menu_text, decision.menu_kind,
                    pool=getattr(app.state, "pool", None),
                    tenant_id=tenant.id, conversation_id=conv["id"],
                )
                reply_text = _with_line_status(
                    paused_flow_answer(menu_text, already_reminded=already_reminded),
                    LINE_STATUS_HUMAN_FORM)
                await store.save_message(conv["id"], "user", text)
                await store.save_message(
                    conv["id"], "assistant", reply_text,
                    model_used="local-menu",
                    handoff_reason="flow-paused-interrupt")
                if not already_reminded:
                    # 首次插問完成才寫 flag——寫早了會把後續插問的 reminder 一起吃掉。
                    await store.set_handoff_flow(
                        conv["id"], {**flow, "pause_reminder_sent": True})
                await reply(reply_token, reply_text, access_token, menu_options)
                return
            next_step = advance(flow, text, handoff_reply_notice(tenant=tenant))
            if next_step.store_user_text:
                await store.save_message(conv["id"], "user", text)
            else:
                await store.save_message(conv["id"], "system", "sensitive_contact_input_rejected:not_stored")
            next_text = _with_line_status(next_step.text, LINE_STATUS_HUMAN_FORM)
            await store.set_handoff_flow(conv["id"], next_step.state)
            await store.save_message(conv["id"], "assistant", next_text)
            if next_step.complete:
                await store.create_handoff(
                    conv["id"], flow.get("reason", "user_confirmed"),
                    conv["preferred_lang"], tenant,
                )
                _contact = contact_summary(next_step.state)
                await store.append_handoff_contact(conv["id"], _contact)
                asyncio.create_task(notify_contact_completed_safely(
                    app, tenant, conv["id"], _contact))
            await reply(reply_token, next_text, access_token, next_step.options)
            return

        if (conv["status"] == "handoff"
                and (not flow or flow.get("step") in {"idle", "complete"})
                and _is_return_to_bot_command(text)):
            await store.set_status(conv["id"], "bot")
            await store.set_handoff_flow(conv["id"], {"step": "idle"})
            welcome, options = welcome_message(tenant)
            welcome_body = welcome.removeprefix(f"{LINE_STATUS_BOT}\n\n")
            reply_text = (
                "好，我先幫您切回智能客服。原本的客服紀錄還在，不會消失。\n\n"
                f"{welcome_body}"
            )
            reply_text = _with_line_status(reply_text, LINE_STATUS_BOT)
            await store.save_message(conv["id"], "user", text)
            await store.save_message(conv["id"], "assistant", reply_text, model_used="handoff-resume-bot")
            await _refresh_memory_if_supported(store, conv["id"])
            await reply(reply_token, reply_text, access_token, options)
            return

        await _refresh_memory_if_supported(store, conv["id"])
        history_for_context = await _context_history(store, conv["id"], limit=12)
        # 跟網頁同一支判斷：這個品牌不該用的選單題目在這裡就擋掉（見 line_menu.serves）。
        menu_kind = detect_menu_for(tenant, text, history_for_context)
        if menu_kind:
            # 顧客在人工確認階段改問產品，代表需求方向已改變；回到 AI，不逼他完成轉接。
            if flow:
                await store.set_handoff_flow(conv["id"], {"step": "idle"})
            if menu_kind in HANDOFF_MENU_KINDS:
                menu_text, _ = menu_response(menu_kind, tenant=tenant)
                proposed = offer(menu_kind, offer_notice(tenant=tenant), tenant=tenant)
                proposed_text = _with_line_status(proposed.text, LINE_STATUS_HUMAN_FORM)
                await store.set_handoff_flow(conv["id"], proposed.state)
                await store.save_message(conv["id"], "user", text)
                await store.save_message(conv["id"], "assistant", menu_text,
                                         model_used="local-menu", handoff_reason=menu_kind)
                await store.save_message(conv["id"], "assistant", proposed_text,
                                         handoff_reason="offered_not_created")
                await _refresh_memory_if_supported(store, conv["id"])
                await reply(reply_token, proposed_text, access_token, proposed.options)
                return
            menu_text, menu_options = menu_response(menu_kind, tenant=tenant)
            # 團隊 2026-11-06 A2：LINE 主 line_menu 捷徑也要潤稿
            menu_text = await reply_rewriter.humanize_if_whitelisted(
                menu_text, menu_kind,
                pool=getattr(app.state, "pool", None),
                tenant_id=tenant.id, conversation_id=conv["id"],
            )
            menu_text = _with_line_status(menu_text, LINE_STATUS_BOT)
            await store.save_message(conv["id"], "user", text)
            await store.save_message(conv["id"], "assistant", menu_text, model_used="local-menu")
            await _refresh_memory_if_supported(store, conv["id"])
            # 顧客問「有什麼產品」「要去哪裡買」時，這個品牌若真的填了商品或據點，
            # 就把那份資料一起送出去（卡片／清單），而不是只回一段固定文字。
            # 沒填就回 None，照原本的純文字走——那不是錯誤狀況。
            catalog = await _catalog_messages(app, tenant, menu_kind,
                                              menu_text, menu_options)
            if catalog is not None:
                await reply_messages(reply_token, catalog, access_token)
                return
            await reply(reply_token, menu_text, access_token, menu_options)
            return

        if text.strip() in {"選單", "開始", "功能選單", "menu", "Menu"}:
            welcome, options = welcome_message(tenant)
            await store.save_message(conv["id"], "user", text)
            await store.save_message(conv["id"], "assistant", welcome)
            await reply(reply_token, welcome, access_token, options)
            return

        # 與 web_channel 同型的假入口（2026-09-08 線上實測抓到）：這道判準是
        # 「不在白名單就退出」，於是顧客在「要開始嗎？」回一句「好」也被清成 idle，
        # 而畫面上仍回「我們就從這兩格開始吧」——說開始了、狀態卻沒有，
        # 顧客接著留的電話會掉進一般問答。CONSENT_SEND_TEXTS 是 advance() 在這一關
        # 認得的同意語，交給它處理（它會回「我先確認您的意思」並保留流程）。
        if (flow and flow.get("step") == "confirm"
                and text.strip() not in {"繼續問智能客服", "確認聯絡客服", "聯絡客服人員"}
                and text.strip() not in CONSENT_SEND_TEXTS
                and not EMAIL_RE.search(text) and not PHONE_RE.search(text)):
            # 顧客直接改問其他內容，視為繼續使用智能客服，不強迫完成轉接。
            await store.set_handoff_flow(conv["id"], {"step": "idle"})
            flow = None
        if flow and flow.get("step") != "idle":
            next_step = advance(flow, text, handoff_reply_notice(tenant=tenant))
            if next_step.store_user_text:
                await store.save_message(conv["id"], "user", text)
            else:
                await store.save_message(conv["id"], "system", "sensitive_contact_input_rejected:not_stored")
            next_text = _with_line_status(next_step.text, LINE_STATUS_HUMAN_FORM)
            await store.set_handoff_flow(conv["id"], next_step.state)
            await store.save_message(conv["id"], "assistant", next_text)
            if next_step.complete:
                await store.create_handoff(
                    conv["id"], flow.get("reason", "user_confirmed"),
                    conv["preferred_lang"], tenant,
                )
                _contact = contact_summary(next_step.state)
                await store.append_handoff_contact(conv["id"], _contact)
                asyncio.create_task(notify_contact_completed_safely(
                    app, tenant, conv["id"], _contact))
            await reply(reply_token, next_text, access_token, next_step.options)
            return

        # 已建立工單也不能把智能客服整個鎖死。產品入口已由上方本地路由回答；
        # 顧客若只是閒聊，仍讓智能客服旁路承接。真正像補充需求的文字，
        # 才回覆工單處理中，避免客服漏看。
        if conv["status"] == "handoff":
            lang = detect_lang(text, conv["preferred_lang"])
            identity_kind = smalltalk.detect(text)
            chat_text = smalltalk.reply_text(identity_kind, lang, tenant=tenant) if identity_kind else safe_casual_fallback(text, lang, history_for_context)
            # 這條不經過 ChatCore 的出口，自己過一次品牌防線（Codex 異質審查第二輪）。
            chat_text = brand_safe_reply(chat_text, tenant, lang) if chat_text else chat_text
            if chat_text:
                chat_text = (
                    f"{chat_text}\n\n"
                    "提醒您：剛剛的人工客服需求還在紀錄中。若想先回到自動客服，請按「繼續問智能客服」。"
                )
                chat_text = _with_line_status(chat_text, LINE_STATUS_HUMAN_OPEN)
                await store.save_message(conv["id"], "user", text)
                await store.save_message(conv["id"], "assistant", chat_text, model_used="handoff-chitchat")
                await _refresh_memory_if_supported(store, conv["id"])
                await reply(reply_token, chat_text, access_token, ["繼續問智能客服", "選單"])
                return
            await store.save_message(conv["id"], "user", text)
            notice = ("我有收到，這句會一起留在客服紀錄裡 📮\n"
                      "人工客服需求還在處理中；若想先回到自動客服，請按「繼續問智能客服」。")
            notice = _with_line_status(notice, LINE_STATUS_HUMAN_OPEN)
            await store.save_message(conv["id"], "assistant", notice, model_used="handoff-status")
            await _refresh_memory_if_supported(store, conv["id"])
            await reply(reply_token, notice, access_token, ["繼續問智能客服", "選單"])
            return

        lang = detect_lang(text, conv["preferred_lang"])
        if lang != conv["preferred_lang"]:
            await store.set_lang(conv["id"], lang)

        await store.save_message(conv["id"], "user", text)
        await _refresh_memory_if_supported(store, conv["id"])
        asyncio.create_task(show_loading(user_id, access_token))

        history = await _context_history(store, conv["id"], limit=12)
        streak = await store.count_recent_low_score(
            conv["id"], tenant.relevance_threshold
        )
        casual_streak = await store.count_recent_casual_replies(conv["id"])
        # D3 2b：上面所有明確流程（選單、留言、表單、工單旁路）都已經 return 了，
        # 這裡才問「依上一輪的決策狀態，這一輪要不要調整」。核心自己不讀狀態。
        policy = await decision_policy.resolve(getattr(app.state, "pool", None), conv["id"])

        # 時限保護：超過 reply token 效期就不值得再等
        result = await asyncio.wait_for(
            core.handle(text, tenant, history=history[:-1],
                        lang=lang, low_score_streak=streak,
                        casual_streak=casual_streak, policy=policy,
                        request_id=uuid4(), conversation_id=conv["id"]),
            timeout=settings.line_reply_deadline_sec,
        )

        await store.save_message(
            conv["id"], "assistant", result.text,
            top_score=result.top_score,
            cited_chunk_ids=result.cited_chunk_ids or None,
            model_used=result.model_used,
            handoff_reason=result.handoff_reason,
            latency_ms=result.latency_ms,
        )
        await _refresh_memory_if_supported(store, conv["id"])

        message = result.text
        public_sources = _public_sources(result.sources)
        if public_sources:
            message += "\n\n參考資料：\n" + "\n".join(public_sources[:2])

        if result.handoff:
            proposed = start_contact_flow(
                result.handoff_reason or "unknown", text,
                offer_notice(tenant=tenant), tenant=tenant,
            )
            proposed_text = _with_line_status(proposed.text, LINE_STATUS_HUMAN_FORM)
            await store.set_handoff_flow(conv["id"], proposed.state)
            await store.save_message(conv["id"], "assistant", proposed_text,
                                     handoff_reason="offered_not_created")
            await reply(reply_token, proposed_text, access_token, proposed.options)
        else:
            message = _with_line_status(message, LINE_STATUS_BOT)
            # 一般問答在這之前是答完就沒了：顧客覺得答案不夠，得自己知道
            # 要打「聯絡客服」四個字才找得到人。那是我們知道的暗號，不是他
            # 知道的。掛兩顆按鈕就解決，而且 Reply 不計費——這是少數
            # 零成本而體驗差很多的地方。已經有選項的（選單類回答）不覆蓋。
            options = quick_replies.for_answer(
                top_score=result.top_score, already_has=result.options)
            await reply(reply_token, message, access_token, options)

    except asyncio.TimeoutError:
        logger.error("處理逾時，品牌=%s（顧客識別不寫入 log）", tenant.slug)
        await push(user_id, _with_line_status("抱歉，這次讓您等久了一點。您可以稍後再問一次；如果需要客服協助，請輸入「聯絡客服」，我會陪您把重點留下來。", LINE_STATUS_BOT), access_token)
    except Exception:
        logger.exception("LINE 事件處理失敗，品牌=%s（顧客識別不寫入 log）", tenant.slug)
        try:
            await reply(reply_token, _with_line_status("剛剛這一下沒有接穩，抱歉讓您多等。請稍後再試一次；若需要客服協助，輸入「聯絡客服」，我會陪您把事情整理好。", LINE_STATUS_BOT), access_token)
        except Exception:
            logger.exception("連錯誤回覆都送不出去")
