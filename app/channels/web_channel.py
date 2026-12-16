"""網站通道。

與 LINE 的差異：可以用 SSE 逐步回報進度，體感快很多。
注意這裡串流的是「處理階段」而非模型 token——因為引用驗證必須拿到完整
答案才能做，串 token 出去就等於在驗證前先把可能造假的內容送給客戶了。
先送階段提示、驗證通過後再一次送出答案，是品質優先架構下的正確取捨。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from uuid import uuid4

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .. import decision_policy, smalltalk
from ..chat_core import _hit_keyword, branded_service_redirect, detect_lang
from ..config import HUMAN_REQUEST_KEYWORDS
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
)
from ..line_menu import (
    HANDOFF_MENU_KINDS,
    detect as detect_menu,
    detect_contextual as detect_contextual_menu,
    detect_for as detect_menu_for,
    response as menu_response,
    serves as menu_serves,
)
from ..handoff_notifications import notify_contact_completed_safely
from ..service_hours import (handoff_reply_notice, offer_notice,
                             resolve_service_hours, service_status)

logger = logging.getLogger(__name__)
router = APIRouter()


_FAST_PREDB_MENU_KINDS = {
    "main_menu", "product", "company", "spec", "app", "app_download",
    "install_clarify", "tracker_install", "usage", "product_features",
    "service_scope", "sales_reputation", "battery", "accuracy", "water_resistance", "tracker_vs_insole",
    "shoe_fit", "image_notice", "payment", "invoice", "shipping",
    "return_policy", "order_lookup", "commerce", "institution_detail",
    "logistics_detail", "daycare_module", "logistics_module",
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


class ChatRequest(BaseModel):
    session_id: str = Field(max_length=120)
    # 沒有長度上限時，一則超長訊息就是一次昂貴的 embedding＋生成。
    # 真人顧客不會一次打 2000 字；上限訂在還原得了正常提問的位置。
    message: str = Field(max_length=2000)
    # 品牌代稱。網站嵌入的聊天視窗要帶，決定查哪一份知識庫。
    # 預設 'default' 是為了讓單品牌部署不用改前端。
    tenant: str = Field(default="default", max_length=80)


# 成本型 DoS 防線：公開端點不需帳號就能觸發 embedding→rerank→LLM，
# 沒有閘門的話任何人寫個迴圈就能燒帳單。2026-09-01 安全稽核 H1。
_CHAT_WINDOW_SECONDS = 60
_CHAT_MAX_PER_WINDOW = 20
_chat_hits: dict[str, list[float]] = {}


def _client_ip(request: Request) -> str:
    # cloudflared 在前面時 client.host 會是 127.0.0.1，優先採信轉發標頭的第一段。
    # 用 getattr 是因為測試常用輕量替身，沒有完整的 Request 介面；
    # 取不到來源時歸到同一個 key，寧可保守擋，也不要讓防線整個消失。
    client = getattr(request, "client", None)
    peer = (getattr(client, "host", None) or "").strip()

    # x-forwarded-for 只有在「請求真的來自我們自己的反向代理」時才可信。
    #
    # 2026-09-02 Codex 分析指出、我重現確認：原本無條件取 XFF 的第一段，
    # 而第一段正是攻擊者可以自由填寫的位置——每次換一個值就換到一個新的
    # 限流桶，等於這條防線不存在。這個服務綁在 127.0.0.1，前面是 cloudflared，
    # 所以「來自 loopback」就是可信代理的判準。
    #
    # 直連進來的請求（例如有人繞過 tunnel）一律以真實來源 IP 計算，
    # 它送什麼 header 都不影響。
    if _is_trusted_proxy(peer):
        headers = getattr(request, "headers", None)
        forwarded = headers.get("x-forwarded-for", "") if headers else ""
        if forwarded:
            # 代理會把上游依序附加在後面，最左邊是最原始的客戶端。
            # 這裡只信任「經過我們自己代理」這件事，所以取最左邊那個。
            return forwarded.split(",")[0].strip()[:64]
    return (peer or "unknown")[:64]


# cloudflared 與本機測試都從 loopback 連進來。
# 其他來源一律視為直連，不採信它宣稱的來源。
_TRUSTED_PROXY_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _is_trusted_proxy(host: str) -> bool:
    return host in _TRUSTED_PROXY_HOSTS


def _chat_rate_limited(request: Request) -> bool:
    """回傳 True 代表這次請求超過速率上限，應該擋下。"""
    now = time.time()
    key = _client_ip(request)
    hits = [t for t in _chat_hits.get(key, []) if now - t < _CHAT_WINDOW_SECONDS]
    # 防止字典無限膨脹：順手清掉已經沒有紀錄的來源。
    if len(_chat_hits) > 5000:
        for stale in [k for k, v in _chat_hits.items() if not v or now - v[-1] > _CHAT_WINDOW_SECONDS]:
            _chat_hits.pop(stale, None)
    if len(hits) >= _CHAT_MAX_PER_WINDOW:
        _chat_hits[key] = hits
        return True
    hits.append(now)
    _chat_hits[key] = hits
    return False


def reset_chat_rate_limits() -> None:
    """清掉速率限制的計數，給測試在每個案例開始前呼叫。

    `_chat_hits` 是 module-level 的，整個 pytest process 共用；
    前面的測試檔打過 web_chat 之後配額就被吃掉，後面的測試會拿到
    CHAT_RATE_LIMIT_TEXT 而不是真正的回覆，看起來像功能壞了。
    留這個正式入口，測試就不必去戳私有變數。正式流程不呼叫它。
    """
    _chat_hits.clear()


# 超限時給顧客看得懂的話，不是 500 或空白畫面。
CHAT_RATE_LIMIT_TEXT = (
    "您訊息傳得有點快，我這邊需要一點時間跟上。\n"
    "請稍等一下下再送出，我會繼續為您服務。"
)


def _rate_limited_stream() -> StreamingResponse:
    """超限時仍走 SSE，前端不必為了這種情況多寫一條錯誤分支。

    這裡刻意先指派再回傳：test_web_local_menu_reads_context_before_fast_reply
    以 web_chat 內那句回傳串流的字面值當原始碼切片邊界，
    本函式若提前出現同樣字面值，那條測試會切到空區段而誤紅。
    """
    stream = StreamingResponse(
        iter([_sse("answer", {"text": CHAT_RATE_LIMIT_TEXT, "options": [],
                              "sources": [], "latency_ms": 0}), _sse("done", {})]),
        media_type="text/event-stream",
    )
    return stream


class ContactRequest(BaseModel):
    session_id: str
    tenant: str = "default"
    name: str = ""
    email: str = ""
    phone: str = ""
    issue: str
    preferred_time: str = ""
    consent: bool


def _web_session_id(request: Request, explicit: str | None = None) -> str:
    """session_id 的統一入口：header 優先，query/body 過渡期相容。

    2026-09-02 Codex 威脅分析：session_id 是唯一公開憑證，而三個 GET 端點
    把它放在 URL query——會進反向代理、監控與瀏覽器 DevTools 的紀錄，
    是最大的洩漏面。widget 已改用 X-CSBOT-Session-Id header 傳遞；
    query 參數保留一個過渡期（嵌在客戶網站上的舊版 widget 快取），
    等舊 widget 汰換後收掉。
    """
    value = (explicit or request.headers.get("x-csbot-session-id", "")).strip()
    if not value:
        raise HTTPException(status_code=400, detail="缺少 session_id")
    if len(value) > 120:
        raise HTTPException(status_code=422, detail="session_id 太長")
    return value


# --- 對話綁定（Phase 2，2026-09-02 Codex 重設計、主線審核落地）---
#
# session_id 熵夠大但會外洩（URL 紀錄、DevTools）。綁定讓「拿到 session_id」
# 不再單獨等於「拿到對話」：第一個帶著 cookie 來的瀏覽器把對話綁在自己的
# HttpOnly cookie 上，之後 cookie 不符就 403。
#
# 三條語意，順序即優先序（絕不讓合法顧客 403 是硬要求）：
#   1. 沒帶 cookie → 放行＋重新下 cookie。Safari 在第三方 iframe 裡整個
#      封鎖 cookie，這條路就是 Safari 顧客的日常——降級成現狀，不是 403。
#   2. 帶 cookie、對話未綁定 → 綁定後放行（先到先綁）。
#   3. 帶 cookie、與綁定不符 → 403。這擋的是「外洩的 session_id 被別的
#      瀏覽器拿去讀客服回覆」。
#
# cookie 帶 Partitioned（CHIPS）：widget 活在客戶網站的第三方 iframe，
# 沒有這個屬性，Chrome/Firefox 的分區政策遲早把它丟掉。Starlette 的
# set_cookie 要 Python 3.14 才收 partitioned 參數，所以用 raw header。
_BIND_COOKIE = "__Host-csbot-bind"
_BIND_PREFIX = "web_bind:v1:"


def _digest_bind_cookie(token: str) -> str:
    import hashlib
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _issue_bind_cookie(response: Response) -> None:
    import secrets
    token = secrets.token_urlsafe(32)
    response.headers.append(
        "set-cookie",
        f"{_BIND_COOKIE}={token}; Path=/; Max-Age=86400; "
        "Secure; HttpOnly; SameSite=None; Partitioned",
    )


async def _guard_web_binding(request: Request, response: Response, conv_id: int) -> None:
    import hmac
    cookie = (getattr(request, "cookies", None) or {}).get(_BIND_COOKIE, "")
    if not cookie:
        _issue_bind_cookie(response)
        return
    incoming = _digest_bind_cookie(cookie)
    async with request.app.state.pool.acquire() as conn:
        stored = await conn.fetchval(
            """
            SELECT content FROM messages
             WHERE conversation_id = $1 AND role = 'system'
               AND content LIKE $2
             ORDER BY id ASC LIMIT 1
            """,
            conv_id, _BIND_PREFIX + "%",
        )
        if stored is None:
            await conn.execute(
                """
                INSERT INTO messages (conversation_id, role, content, model_used)
                VALUES ($1, 'system', $2, 'web-session-bind')
                """,
                conv_id, _BIND_PREFIX + incoming,
            )
            return
    if not hmac.compare_digest(stored.removeprefix(_BIND_PREFIX), incoming):
        raise HTTPException(status_code=403, detail="session 綁定不符")


async def _web_conversation_id(request: Request, tenant_id: int, session_id: str) -> int | None:
    async with request.app.state.pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT id FROM conversations WHERE tenant_id=$1 AND channel='web' AND external_user_id=$2",
            tenant_id, session_id,
        )


@router.post("/api/chat/image")
async def web_image(request: Request, response: Response, session_id: str = Form(...),
                    tenant: str = Form(...), image: UploadFile = File(...)):
    """接收網站圖片但不辨識；私有保存後交由授權客服查看。"""
    from ..media_store import MediaValidationError, create_record, finish_record, save_private_image
    selected = request.app.state.tenants.by_slug(tenant)
    if selected is None:
        raise HTTPException(status_code=404, detail="未知品牌")
    data = await image.read(settings.media_max_bytes + 1)
    conv = await request.app.state.store.get_or_create_conversation(selected.id, "web", session_id)
    await _guard_web_binding(request, response, conv["id"])
    record_id, _ = await create_record(request.app.state.pool, selected.id, conv["id"], "web", None)
    try:
        storage_key, size = await asyncio.to_thread(
            save_private_image, selected.id, data, image.content_type or ""
        )
        await finish_record(request.app.state.pool, record_id, storage_key=storage_key,
                            content_type=(image.content_type or "").split(";", 1)[0], byte_size=size)
        await request.app.state.store.save_message(conv["id"], "system", "customer_image_stored:not_sent_to_ai")
    except MediaValidationError as exc:
        await finish_record(request.app.state.pool, record_id, error_code=exc.code)
        raise HTTPException(status_code=415 if exc.code != "MEDIA_TOO_LARGE" else 413,
                            detail=str(exc))
    return {"ok": True, "message": _web_image_notice()}


def _web_image_notice() -> str:
    return ("圖片已安全收到，會保留給客服人員查看。智能客服不會辨識圖片；"
            "請再用文字描述問題，也請勿上傳身分證或醫療紀錄等敏感個資。")


@router.get("/api/chat/agent-messages")
async def agent_messages(request: Request, response: Response, tenant: str, after: int = 0,
                         session_id: str | None = None):
    """網頁聊天以短輪詢接收人工客服回覆；只回傳該品牌、該 session 的人工訊息。"""
    selected = request.app.state.tenants.by_slug(tenant)
    if selected is None:
        raise HTTPException(status_code=404, detail="未知品牌")
    session_id = _web_session_id(request, session_id)
    conv_id = await _web_conversation_id(request, selected.id, session_id)
    if conv_id is not None:
        await _guard_web_binding(request, response, conv_id)
    async with request.app.state.pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT m.id, m.content, m.created_at
              FROM messages m
              JOIN conversations c ON c.id = m.conversation_id
             WHERE c.tenant_id = $1 AND c.channel = 'web'
               AND c.external_user_id = $2
               AND m.model_used = 'human-agent' AND m.id > $3
             ORDER BY m.id
             LIMIT 20
            """,
            selected.id, session_id, max(after, 0),
        )
    return {"messages": [
        {"id": r["id"], "text": r["content"], "created_at": r["created_at"].isoformat()}
        for r in rows
    ]}


@router.get("/api/chat/intro")
async def web_chat_intro(request: Request, tenant: str = "default", lang: str = ""):
    """聊天視窗一打開要顯示的東西：標題與第一句話。

    2026-09-10：在這之前這兩樣都**寫死在 `web/widget.html` 裡**——
    標題是「客服小幫手」、第一句是「您好，我是客服小幫手，請問有什麼可以協助您的嗎？」。
    於是 UT 官網的訪客（近 30 天 3,370 串對話）看到的是一句誰都可以用的通用話，
    而 LINE 那一側早就有品牌自己的歡迎詞。**同一個品牌，兩個入口說不同的話，
    而其中一個不是它自己的話。**

    回傳刻意不含快捷按鈕：團隊 2026-09-10「招呼語之後不用選項，
    第二句之後再出現選項就行」。按鈕跟著之後每一則答案走（`showOptions`），
    第一句話保持乾淨。
    """
    selected = request.app.state.tenants.by_slug(tenant)
    if selected is None:
        raise HTTPException(status_code=404, detail="未知品牌")
    # 語言由前端帶進來（瀏覽器的 navigator.language，或官網用 ?lang= 指定）。
    # **不能靠 detect_lang**：那支要有顧客的文字才判得出來，而招呼語出現在
    # 他開口之前。而且 detect_lang 只認中英兩種，沒有日文。
    return {
        "name": selected.bot_name("web", lang),
        "greeting": selected.bot_greeting("web", lang),
    }


@router.get("/api/chat/service-hours")
async def web_service_hours(request: Request, tenant: str = "default"):
    """這個品牌的人工服務時間，給聊天視窗顯示用。

    2026-09-09：widget 的留言卡片把服務時間**寫死**成
    「週一至週五 09:00–18:00（台北時間）」，而後端的權威答案是
    「週一至週五 09:00–18:00（12:00–13:00 午休）」——**午休那段漏掉了**。
    中午 12:30 來的顧客照著那句話會以為有人在。

    這不是文案不同步而已：班表可以逐品牌設定（`resolve_service_hours(tenant)`），
    所以寫死的那一句對任何一個改過班表的品牌都會是錯的。

    只回「顧客看得到的東西」——班表描述、現在開不開、下一次什麼時候。
    不回在線客服人數：那是內部狀態，而且逐秒變動，對顧客沒有意義。
    """
    selected = request.app.state.tenants.by_slug(tenant)
    if selected is None:
        raise HTTPException(status_code=404, detail="未知品牌")
    hours = resolve_service_hours(selected)
    return {
        "hours": hours.describe(),
        "open": hours.is_open(),
        "next_open": hours.next_open_text() or "",
    }


@router.get("/api/chat/handoff-status")
async def handoff_status(request: Request, response: Response, tenant: str,
                         session_id: str | None = None):
    """只揭露該品牌、該網頁 session 的接手狀態。"""
    selected = request.app.state.tenants.by_slug(tenant)
    if selected is None:
        raise HTTPException(status_code=404, detail="未知品牌")
    session_id = _web_session_id(request, session_id)
    conv_id = await _web_conversation_id(request, selected.id, session_id)
    if conv_id is not None:
        await _guard_web_binding(request, response, conv_id)
    async with request.app.state.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT h.assigned_agent_name
              FROM handoffs h JOIN conversations c ON c.id=h.conversation_id
             WHERE c.tenant_id=$1 AND c.channel='web' AND c.external_user_id=$2
               AND h.resolved_at IS NULL ORDER BY h.created_at DESC LIMIT 1
            """, selected.id, session_id,
        )
    if row is None:
        return {"state": "none"}
    return {"state": "assigned" if row["assigned_agent_name"] else "waiting",
            "agent_name": row["assigned_agent_name"] or ""}


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _fixed_sse_response(events: list[tuple[str, dict]]) -> Response:
    body = "".join(_sse(event, data) for event, data in events)
    payload = body.encode("utf-8")
    return Response(
        content=payload,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Content-Length": str(len(payload)),
        },
    )


def _track_background(task: asyncio.Task, label: str) -> None:
    def _done(done: asyncio.Task) -> None:
        try:
            done.result()
        except Exception:
            logger.exception("背景任務失敗：%s", label)
    task.add_done_callback(_done)


def _fast_predb_menu_kind(message: str) -> str | None:
    """Return only local answers safe to serve before reading conversation flow.

    Sales/quote/contact wording can also be deterministic, but those phrases
    often appear inside the handoff contact form as the customer's need.  They
    must let the conversation flow run first, otherwise a fast path becomes a
    "smart-looking" interruption.
    """
    menu_kind = detect_menu(message)
    return menu_kind if menu_kind in _FAST_PREDB_MENU_KINDS else None


def _fast_predb_local_reply(message: str, *, casual_streak: int = 0,
                            lang: str = "zh-TW",
                            history: list[dict] | None = None,
                            tenant=None) -> tuple[str, str, list[str], str] | None:
    menu_kind = detect_contextual_menu(message, history or []) or _fast_predb_menu_kind(message)
    # 品牌過濾（line_menu.serves）：這個品牌不該用的選單題目，快速路徑也不能給。
    # 2026-09-11 Codex 異質審查：網頁有三個入口不經過 ChatCore，上一版只修了 ChatCore，
    # 非 UT 品牌在這裡會拿到 response() 的 None 然後壞掉。
    if menu_kind and not menu_serves(menu_kind, tenant):
        menu_kind = None
    if menu_kind:
        menu_text, menu_options = menu_response(menu_kind, tenant=tenant)
        return menu_kind, menu_text, menu_options, "local-menu"
    smalltalk_kind = smalltalk.detect(message)
    if smalltalk_kind:
        if casual_streak >= 2:
            return "service-redirect", branded_service_redirect(tenant, lang, casual_streak), [], "service-redirect"
        return smalltalk_kind, smalltalk.reply_text(smalltalk_kind, "zh-TW", tenant=tenant), [], "smalltalk"
    return None


async def _persist_local_reply(store, tenant, session_id: str, message: str,
                               reply_text: str, model_used: str) -> None:
    """Persist a zero-cost local answer after the customer has already received it.

    Deterministic local replies do not need conversation history, so they
    should not wait behind database flow checks. We still record the transcript
    in the background for the admin timeline.
    """
    conv = await store.get_or_create_conversation(tenant.id, "web", session_id)
    flow = await _active_handoff_flow(store, conv["id"])
    if flow and flow.get("step") not in {None, "idle", "complete"}:
        await store.set_handoff_flow(conv["id"], {"step": "idle"})
    await store.save_message(conv["id"], "user", message)
    await store.save_message(conv["id"], "assistant", reply_text,
                             model_used=model_used, latency_ms=0)
    await _refresh_memory_if_supported(store, conv["id"])


@router.post("/api/handoff/contact")
async def save_handoff_contact(req: ContactRequest, request: Request, response: Response):
    tenant = request.app.state.tenants.by_slug(req.tenant)
    if tenant is None:
        raise HTTPException(status_code=404, detail="未知品牌")
    if not req.consent:
        raise HTTPException(status_code=400, detail="請先同意客服聯絡")
    if not req.email.strip() and not req.phone.strip():
        raise HTTPException(status_code=400, detail="Email 或電話至少填一項")
    if not req.issue.strip():
        raise HTTPException(status_code=400, detail="請簡單說明希望客服協助的問題")
    conv = await request.app.state.store.get_or_create_conversation(
        tenant.id, "web", _web_session_id(request, req.session_id)
    )
    await _guard_web_binding(request, response, conv["id"])
    contact = "\n".join([
        f"姓名：{req.name.strip() or '未填'}",
        f"Email：{req.email.strip() or '未填'}",
        f"電話：{req.phone.strip() or '未填'}",
        f"聯絡方式：{req.email.strip() or req.phone.strip()}",
        f"方便聯絡時間：{req.preferred_time.strip() or '未指定'}",
        f"問題：{req.issue.strip()}",
    ])
    saved = await request.app.state.store.append_handoff_contact(conv["id"], contact)
    if not saved:
        raise HTTPException(status_code=409, detail="目前沒有待處理工單")
    asyncio.create_task(notify_contact_completed_safely(
        request.app, tenant, conv["id"], contact))
    return {"ok": True, "message": "收到，我已幫您把資料整理給客服；服務時間內會接續處理，您不用再重講一次。"}


@router.get("/api/chat/quick")
async def web_chat_quick(request: Request, response: Response, message: str,
                         tenant: str = "default", session_id: str | None = None):
    """Fast JSON path for deterministic local answers.

    Cloudflare Tunnel can show long-tail delays on POST/SSE responses.  For
    short, non-sensitive menu/product/install shortcuts the widget first tries
    this GET+JSON path; misses fall back to the full `/api/chat` SSE flow.
    """
    if _chat_rate_limited(request):
        return JSONResponse({"hit": True, "text": CHAT_RATE_LIMIT_TEXT,
                             "options": [], "model_used": "rate-limited"})
    if len(message) > 2000:
        return JSONResponse({"hit": False})
    selected = request.app.state.tenants.by_slug(tenant)
    if selected is None:
        raise HTTPException(status_code=404, detail="未知品牌")
    session_id = _web_session_id(request, session_id)
    conv = await request.app.state.store.get_or_create_conversation(selected.id, "web", session_id)
    await _guard_web_binding(request, response, conv["id"])
    flow = await _active_handoff_flow(request.app.state.store, conv["id"])
    if flow and flow.get("step") not in {None, "idle", "complete"}:
        return {"hit": False}
    history = await _context_history(request.app.state.store, conv["id"], limit=12)
    casual_streak = 0
    if smalltalk.detect(message):
        casual_streak = await request.app.state.store.count_recent_casual_replies(conv["id"])
    local = _fast_predb_local_reply(message, casual_streak=casual_streak, history=history, tenant=selected)
    if not local:
        return {"hit": False}
    _kind, text, options, model_used = local
    persist = _persist_local_reply(
        request.app.state.store, selected, session_id, message, text, model_used,
    )
    if model_used in {"smalltalk", "service-redirect"}:
        await persist
    else:
        _track_background(asyncio.create_task(persist), "persist-local-reply-quick")
    return {
        "hit": True,
        "text": text,
        "options": options,
        "sources": [],
        "latency_ms": 0,
    }


@router.post("/api/chat")
async def web_chat(req: ChatRequest, request: Request):
    if _chat_rate_limited(request):
        return _rate_limited_stream()
    store = request.app.state.store
    core = request.app.state.core

    tenants = request.app.state.tenants
    tenant = tenants.by_slug(req.tenant)

    # 刀④（2026-09-02）：session 解析與對話綁定要在**串流開始前**做完。
    # 對話原本在 generate() 裡才建立，那時 header 已經送出去了——
    # cookie 下不了、403 也擋不了，這正是 05db1e3 明列的最後一扇窗。
    # 品牌查不到時維持走 SSE 錯誤訊息（generate 裡那段），不在這裡搶答。
    conv = None
    bind_cookie_headers: list[str] = []
    if tenant is not None:
        session_id = _web_session_id(request, req.session_id)
        conv = await store.get_or_create_conversation(tenant.id, "web", session_id)
        _cookie_carrier = Response()
        await _guard_web_binding(request, _cookie_carrier, conv["id"])
        bind_cookie_headers = _cookie_carrier.headers.getlist("set-cookie")

    async def generate():
        try:
            # 查不到品牌就是查不到——不可以退回預設品牌，
            # 那等於讓任意 tenant 字串都能打進某個品牌的知識庫與 LLM 帳單。
            if tenant is None:
                logger.warning("未知的品牌代稱：%s", req.tenant)
                yield _sse("error", {"text": "設定錯誤，請聯繫網站管理員。"})
                return

            # conv 已在串流開始前建立並通過綁定檢查（見 web_chat 開頭刀④註解）。
            assert conv is not None

            # 網頁版也要保留「先詢問、再建立工單」的明確同意狀態。
            # 第一次要求真人只會產生 offer；只有點下確認按鈕才會進到這裡。
            flow = await _active_handoff_flow(store, conv["id"])

            if (flow and flow.get("step") == "confirm"
                    and req.message.strip() not in {"繼續問智能客服", "確認聯絡客服", "聯絡客服人員"}
                    and req.message.strip() not in CONSENT_SEND_TEXTS
                    and not EMAIL_RE.search(req.message) and not PHONE_RE.search(req.message)):
                # 人工只是提案；顧客直接改問其他問題時，自動回到 AI。
                #
                # 2026-09-08 線上實測抓到的洞：這道判準是「不在白名單就退出」，
                # 於是顧客在「要開始嗎？」回一句「好」也被當成改問別的，流程靜默清成 idle。
                # 而畫面上機器人仍回「好，那我們就從這兩格開始吧」——**說開始了，狀態卻是 idle**，
                # 顧客接著留的電話會掉進一般問答。假出口的鏡像：假入口。
                # CONSENT_SEND_TEXTS 就是 advance() 在這一關認得的同意語，交給它處理即可
                # （它會回「我先確認您的意思」並保留流程），不必在這裡先斬後奏。
                await store.set_handoff_flow(conv["id"], {"step": "idle"})
                flow = None

            if flow and flow.get("step") not in {None, "idle", "complete"}:
                decision = classify_active_flow_input(
                    flow, req.message, detect_menu_fn=lambda t: detect_menu_for(tenant, t))
                if decision.action == "interrupt" and decision.menu_kind:
                    # 插問：回答問題，流程狀態原封不動（已填資料不清空）。
                    menu_text, menu_options = menu_response(
                        decision.menu_kind, tenant=tenant)
                    reply_text = paused_flow_answer(menu_text)
                    await store.save_message(conv["id"], "user", req.message)
                    await store.save_message(
                        conv["id"], "assistant", reply_text,
                        model_used="local-menu",
                        handoff_reason="flow-paused-interrupt")
                    yield _sse("answer", {
                        "text": reply_text,
                        "options": menu_options,
                        "sources": [],
                        "latency_ms": 0,
                    })
                    yield _sse("done", {})
                    return
                await store.save_message(conv["id"], "user", req.message)
                next_step = advance(flow, req.message,
                                    handoff_reply_notice(tenant=tenant))
                await store.set_handoff_flow(conv["id"], next_step.state)
                await store.save_message(conv["id"], "assistant", next_step.text,
                                         handoff_reason="confirmation-response")
                if next_step.complete:
                    await store.create_handoff(
                        conv["id"], flow.get("reason", "user_confirmed"),
                        conv["preferred_lang"], tenant,
                    )
                    _contact = contact_summary(next_step.state)
                    await store.append_handoff_contact(conv["id"], _contact)
                    asyncio.create_task(notify_contact_completed_safely(
                        request.app, tenant, conv["id"], _contact))
                    yield _sse("handoff", {
                        "text": next_step.text,
                        "reason": flow.get("reason", "user_confirmed"),
                        "service": await service_status(getattr(request.app.state, "pool", None),
                                                        tenant.id, tenant=tenant),
                        "assignment": {"state": "waiting", "agent_name": ""},
                    })
                else:
                    yield _sse("answer", {
                        "text": next_step.text,
                        "options": next_step.options,
                        "sources": [],
                        "latency_ms": 0,
                    })
                yield _sse("done", {})
                return

            history_for_context = await _context_history(store, conv["id"], limit=12)
            menu_kind = detect_menu_for(tenant, req.message, history_for_context)
            if menu_kind:
                menu_text, menu_options = menu_response(menu_kind, tenant=tenant)
                await store.save_message(conv["id"], "user", req.message)
                if menu_kind in HANDOFF_MENU_KINDS:
                    # 團隊 2026-10-14 H-10：單字「客服」(contact_start) 先軟引導、不立刻啟動
                    # handoff_flow — 跟 chat_core.py:737 的 soft 分支對齊。顧客點「聯絡客服
                    # 人員」按鈕後下輪會匹配 HUMAN_REQUEST_KEYWORDS 真轉。
                    # medical_device 維持直接進 handoff_flow（高風險、避免責任）。
                    if menu_kind == "contact_start":
                        await store.save_message(conv["id"], "assistant", menu_text,
                                                 model_used="local-menu-soft", latency_ms=0)
                        await _refresh_memory_if_supported(store, conv["id"])
                        yield _sse("answer", {"text": menu_text, "options": menu_options,
                                               "sources": [], "latency_ms": 0})
                        yield _sse("done", {})
                        return
                    proposed = offer(menu_kind, offer_notice(tenant=tenant), tenant=tenant)
                    await store.set_handoff_flow(conv["id"], proposed.state)
                    await store.save_message(conv["id"], "assistant", menu_text,
                                             model_used="local-menu", handoff_reason=menu_kind,
                                             latency_ms=0)
                    await store.save_message(conv["id"], "assistant", proposed.text,
                                             handoff_reason="offered_not_created")
                    await _refresh_memory_if_supported(store, conv["id"])
                    yield _sse("answer", {"text": proposed.text, "options": proposed.options,
                                           "sources": [], "latency_ms": 0})
                    yield _sse("done", {})
                    return
                await store.save_message(conv["id"], "assistant", menu_text,
                                         model_used="local-menu", latency_ms=0)
                await _refresh_memory_if_supported(store, conv["id"])
                yield _sse("answer", {"text": menu_text, "options": menu_options,
                                       "sources": [], "latency_ms": 0})
                yield _sse("done", {})
                return

            if conv["status"] == "handoff":
                status = await service_status(getattr(request.app.state, "pool", None),
                                              tenant.id, tenant=tenant)
                assignment = await store.get_handoff_assignment(conv["id"])
                # 已轉單狀態下**再次要求真人**要計數（2026-09-03 LIVE 實測補洞）：
                # 這條分支提早返回，碰不到 create_handoff，網頁顧客的催促
                # 因此從來沒被記過。只有明確要真人才算催促——顧客補充需求、
                # 道謝都不該讓計數器跳。
                urged = 0
                if _hit_keyword(req.message, HUMAN_REQUEST_KEYWORDS):
                    urged = await store.record_urging(
                        conv["id"], "user_request", req.message, tenant=tenant)
                notice = ("我們已經收到您的第 %d 次請求，會優先處理。" % urged
                          if urged > 1 else "您的需求已經記錄。")
                yield _sse("handoff", {
                    "text": f"{notice}{handoff_reply_notice(tenant=tenant)}。",
                    "service": status,
                    "assignment": assignment,
                })
                return

            lang = detect_lang(req.message, conv["preferred_lang"])
            if lang != conv["preferred_lang"]:
                await store.set_lang(conv["id"], lang)

            await store.save_message(conv["id"], "user", req.message)
            await _refresh_memory_if_supported(store, conv["id"])
            yield _sse("status", {"stage": "searching"})

            history = await _context_history(store, conv["id"], limit=12)
            streak = await store.count_recent_low_score(
                conv["id"], tenant.relevance_threshold
            )
            casual_streak = await store.count_recent_casual_replies(conv["id"])
            # D3 2b：留言流程與工單催促在上面已經 return；這裡才算這一輪的決策政策。
            policy = await decision_policy.resolve(getattr(request.app.state, "pool", None), conv["id"])

            # 把核心回報的處理階段即時推給前端。
            # 用佇列而非直接 yield，是因為 core.handle 是一個 await，
            # 中途沒有機會交還控制權——佇列讓兩邊解耦。
            queue: asyncio.Queue = asyncio.Queue()

            async def on_stage(name: str, extra: dict) -> None:
                await queue.put({"stage": name, **extra})

            task = asyncio.create_task(core.handle(
                req.message, tenant, history=history[:-1],
                lang=lang, low_score_streak=streak, casual_streak=casual_streak,
                on_stage=on_stage, policy=policy,
                request_id=uuid4(), conversation_id=conv["id"],
            ))

            while True:
                get = asyncio.ensure_future(queue.get())
                done_set, _ = await asyncio.wait(
                    {get, task}, return_when=asyncio.FIRST_COMPLETED
                )
                if get in done_set:
                    yield _sse("status", get.result())
                    continue
                get.cancel()
                break

            # 佇列裡可能還有最後幾則階段訊息，一併送完再送答案
            while not queue.empty():
                yield _sse("status", queue.get_nowait())

            result = await task

            # 任一轉真人訊號（包含顧客第一次主動要求）都只建立確認提案。
            # 工單只能由上方持久化 confirm 狀態中的「確認聯絡客服」建立。
            proposed = None
            if result.handoff:
                # 團隊 2026-10-15 H-14 階段 1：顧客主動要求轉人工時，先查該品牌是否有在線客服
                # （除 offline 都算在線）。若無人在線：先吐聯繫中罐頭 → 等 5 秒 → 再進留言流程，
                # 讓顧客感受「我們有在為您聯繫」而不是立刻被打發。有在線的分支維持現狀（階段 2
                # 另外處理「呼叫＋20 秒罐頭」）；高風險/低信心等其他 reason 也維持原路。
                if result.handoff_reason in {"user_request", "contact_start"}:
                    status_info = await service_status(
                        getattr(request.app.state, "pool", None), tenant.id, tenant=tenant)
                    has_agent = (status_info.get("online_agents", 0) > 0
                                 or status_info.get("agent_busy", False))
                    if not has_agent:
                        # 2026-10-17 團隊 第五輪 + Codex 評 1/5：改自然口氣、明確告知「真的在轉」
                        yield _sse("answer", {
                            "text": "好，我幫您轉接真人客服，請稍等一下。",
                            "options": [],
                            "sources": [],
                            "latency_ms": 0,
                        })
                        await asyncio.sleep(5)
                proposed = offer(result.handoff_reason or "unknown", offer_notice(tenant=tenant), tenant=tenant)
                result.text = proposed.text
                await store.set_handoff_flow(conv["id"], proposed.state)

            await store.save_message(
                conv["id"], "assistant", result.text,
                top_score=result.top_score,
                cited_chunk_ids=result.cited_chunk_ids or None,
                model_used=result.model_used,
                handoff_reason=result.handoff_reason,
                latency_ms=result.latency_ms,
            )
            await _refresh_memory_if_supported(store, conv["id"])

            public_sources = [
                url for url in result.sources
                if url.lower().startswith(("https://", "http://"))
            ]
            yield _sse("answer", {
                "text": result.text,
                "options": proposed.options if proposed else result.options,
                "sources": public_sources,
                "latency_ms": result.latency_ms,
            })

            yield _sse("done", {})

        except Exception:
            logger.exception("網站對話處理失敗")
            yield _sse("error", {"text": "剛剛這一下沒有接穩，抱歉讓您多等。請稍後再試一次；若需要客服協助，也可以留下聯絡方式與需求，我會幫您整理清楚。"})

    chat_stream = StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
    for cookie_header in bind_cookie_headers:
        chat_stream.headers.append("set-cookie", cookie_header)
    return chat_stream
