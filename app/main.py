"""應用進入點。"""
from __future__ import annotations

import logging
import pathlib
import asyncio
import re
from contextlib import asynccontextmanager

import asyncpg
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from . import admin_tag_rules
from . import (admin, admin_audit, admin_campaigns, admin_forms,
               admin_journeys, admin_knowledge_import, admin_knowledge_ingest,
               admin_members,
               admin_onboarding, admin_rich_menus, admin_birthdays,
               admin_catalog, admin_lottery, admin_short_links, admin_web_bots)
from . import inflight, shutdown_request
from .chat_core import ChatCore
from .config import settings
from .channels import instagram_channel, line_channel, link_channel, messenger_channel, telegram_channel, web_channel, whatsapp_channel
from .onnx_engine import OnnxSemanticEngine
from .retrieval import HybridRetriever
from .store import Store
from .tenants import TenantRegistry

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 壞的公開網址在啟動時就擋（Codex C1 r2）：http://（非 loopback）會同時讓 cookie 不帶 Secure、
    # 讓跨站閘多信一個明文來源；與其在線上安靜放鬆，不如起不來。
    from .config import public_base_url_problem
    problem = public_base_url_problem(settings.public_base_url)
    if problem:
        raise RuntimeError(problem)
    app.state.pool = await asyncpg.create_pool(
        settings.database_url, min_size=2, max_size=10
    )
    tenants = TenantRegistry(app.state.pool)
    await tenants.load()

    onnx_engine = None
    if settings.onnx_semantic_enabled:
        # 開關是開的卻沒有引擎＝設定說要、實際沒有。start() 會把兩種失敗各記一行
        # warning（不然服務照常起、健康檢查照常綠，只有答案品質默默變差）。
        onnx_engine = OnnxSemanticEngine.start(
            settings.onnx_model_dir,
            max_length=settings.onnx_max_length,
        )

    retriever = HybridRetriever(app.state.pool, onnx_engine=onnx_engine)
    await retriever.build_bm25_index()

    app.state.tenants = tenants
    app.state.retriever = retriever
    app.state.onnx_engine = onnx_engine
    app.state.store = Store(app.state.pool)
    app.state.core = ChatCore(retriever, pool=app.state.pool)
    app.state.media_tasks = set()
    app.state.inflight = {}
    # 開機第一件事就是問「上次有沒有人被丟掉」。帳本裡還留著的檔案，代表
    # 上一輪行程是被硬砍的（`Stop-Process -Force` 不給任何程式碼執行機會），
    # 那幾則顧客訊息回過 200 卻沒有回覆——不在這裡喊出來就再也沒人會知道。
    inflight.report_leftovers(app)
    # 清場一定要在 watcher 起跑之前：上一輪部署留下的收工請求還躺在磁碟上時，
    # 先開始盯著看的話，這個行程會在啟動的第一秒把自己關掉。
    shutdown_request.discard_pending()
    logger.info("客服機器人啟動完成，服務 %d 個品牌", len(tenants.all()))

    from .taiwan_calendar import annual_sync_loop
    from .opening_summary import opening_summary_loop
    from .self_learning import self_learning_loop
    from .background_worker import background_worker_loop
    from .usage_ledger import reclaim_stale_loop
    calendar_task = asyncio.create_task(annual_sync_loop())
    opening_summary_task = asyncio.create_task(opening_summary_loop(app))
    self_learning_task = asyncio.create_task(self_learning_loop(app))
    # 部署腳本沒辦法對 session 0 的服務送主控台訊號（見 app/shutdown_request.py），
    # 所以「請收工」是靠一個哨兵檔傳達的。這個迴圈是它唯一的接收端。
    shutdown_watch_task = asyncio.create_task(shutdown_request.watch_loop(app))
    # 背景匯入工作的引擎。sql/013 建了七張表、程式也全部寫完，但在這一行出現以前
    # 沒有任何人啟動它——零件齊全、沒有引擎，症狀是「匯入永遠停在排隊中」，
    # 而那跟「現在沒有匯入工作」在畫面上長得一模一樣。
    worker_task = asyncio.create_task(background_worker_loop(app))
    # 用量台帳的回收。呼叫到一半死掉的事件會永遠停在 pending，
    # 日檢的 stuck_pending 一直在報，但在這一行出現以前沒有人去清。
    usage_reclaim_task = asyncio.create_task(reclaim_stale_loop(app))
    # 旅程排程（規格 v3 §四刀 2，2026-09-18 接上）。app/journey_runner.py 把三條旅程接上時間、
    # 而且刻意不把自己接進來——「一個會自動發訊息的迴圈被順手接進啟動流程」不該安靜發生。
    # 這裡接的是它的背景迴圈形狀：每 5 分鐘替每個品牌「排入符合條件的人＋預演到期的」，
    # **一則都不送**：journey_runner_loop 與 scheduled_pass 都沒有送出參數，也不准有
    # （tests/test_journey_runner.py 的簽名與 AST 兩條守著）。真的送出仍然是人帶著名單
    # 呼叫 tick(apply=True, allow_list=[...])。在這一行出現以前 N3 是零——三條旅程都寫完了，
    # 沒有任何東西定時去呼叫它們，而那個症狀跟「這個月沒有人符合條件」長得一模一樣。
    from .journey_runner import journey_runner_loop
    journey_task = asyncio.create_task(journey_runner_loop(app))
    # 轉真人『被勸轉後放棄』掃描（2026-10-01，團隊 裁示全建單）。顧客被 offer 真人後不
    # 確認也不留聯絡方式就蒸發：狀態有 24h TTL，但清理靠顧客下一則訊息觸發，放棄者不會回來
    # ⇒ 永遠不被清、客服永遠不知道他來過。這支每 30 分鐘把近窗過期未完成的補成工單（不個別
    # 寄信），在這一行出現以前，那些人對客服端是完全靜音的。
    from .handoff_abandon import abandon_sweep_loop
    abandon_sweep_task = asyncio.create_task(abandon_sweep_loop(app))
    # 工單超時提醒（A，2026-10-02）。日檢的 backlog 是每日彙總且業務 CRIT 不寄（9/18），
    # 這支做 helpdesk 標準的「單張超過 SLA 升級提醒一次」：per-ticket 冪等、寄信可開關。
    from .handoff_sla import sla_reminder_loop
    sla_reminder_task = asyncio.create_task(sla_reminder_loop(app))
    # 每月群發額度提醒（B，2026-10-02）。達門檻只提醒、不擋送；每租戶每月一次、寄信可開關。
    from .quota_reminder import quota_reminder_loop
    quota_reminder_task = asyncio.create_task(quota_reminder_loop(app))
    # Email 通路（2026-10-03 全通路第一波）：背景輪詢 IMAP 收信→共用管線→SMTP 回信。
    # 預設關閉（email_enabled），未啟用就自己早退、不做事。
    from .channels.email_channel import email_poll_loop
    email_task = asyncio.create_task(email_poll_loop(app))
    # 具名：後台總覽的心跳要找「旅程那一個」task。從下面的無名串列用位置撈的話，
    # 串列前面多插一個迴圈就會看錯人（Grok 2026-09-18 設計討論 C1）。
    app.state.journey_task = journey_task
    # 收尾要一次等完，所以集中放一份。留在 app.state 是為了讓「有沒有真的起來」
    # 這件事查得到——不然迴圈沒起來跟迴圈沒事做完全分不出來。
    background_loops = [calendar_task, opening_summary_task, self_learning_task,
                        shutdown_watch_task, worker_task, usage_reclaim_task,
                        journey_task, abandon_sweep_task, sla_reminder_task,
                        quota_reminder_task, email_task]
    app.state.background_loops = background_loops

    yield

    for task in background_loops:
        task.cancel()
    # 先收顧客訊息，再收其他資源：這些 task 還要用到連線池與 HTTP client，
    # 順序反了等於自己把它們弄失敗。等不到的會留下紀錄，不會安靜消失。
    await inflight.drain(app)
    # cancel() 只是「請你停」，不是「你停好了」。背景迴圈被取消時還有事要做：
    # worker 正在等 embedding 服務的話，會在 CancelledError 裡把那筆用量事件
    # 標成 cancelled——那一步要用連線池。少了這一行，連線池會在它寫完之前關掉，
    # 那筆事件就永遠停在 pending，跟「沒有這次呼叫」長得一模一樣。
    await asyncio.gather(*background_loops, return_exceptions=True)
    if app.state.media_tasks:
        done, pending = await asyncio.wait(app.state.media_tasks, timeout=5)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    # 共用的 HTTP 連線池要收掉，否則關機時 httpx 會留下未關閉的警告。
    from .http_client import close_client
    await close_client()
    await app.state.pool.close()


app = FastAPI(title="客服機器人", lifespan=lifespan)


class _MediaBodyTooLarge(Exception):
    """實際收到的 body 超過宣告的長度上限。

    2026-09-10 更正（Codex 異質審查指出、本機重現：宣告 100 bytes、實送 10.5MB → 400）：
    這個例外是在 FastAPI **解析 multipart 的途中**冒出來的，途中還經過 Starlette
    BaseHTTPMiddleware 的 anyio TaskGroup，被包成 `ExceptionGroup`；fastapi/routing.py
    在那裡把認不得的例外一律改寫成 400「There was an error parsing the body」——
    下面 middleware 的 except 根本等不到它（實測 __cause__ 是 ExceptionGroup）。
    讓它繼承 HTTPException 也沒用，包了一層就認不出來。
    所以判斷不靠例外傳回來：超過上限的那一刻先記一個旗標，call_next 回來後看旗標。
    例外本身仍要丟——它是讓解析**立刻停下來、不再讀**的那個動作。

    2026-09-09：這裡原本 `raise HTTPException(413, ...)`，有兩個問題——
    一是 `HTTPException` **從來沒有被 import**（pyflakes: undefined name），
    踩到就是 NameError；二是**即使 import 了也不會變成 413**：
    這段程式在 ASGI 的 receive callable 裡執行，位於 FastAPI 的例外處理器之外，
    從那裡 raise 出去的東西不會被轉成 HTTP 回應，只會冒成 500。

    所以改用自訂例外，由下面的 middleware 自己接住並回 413——
    **錯誤碼與上面那條 Content-Length 檢查一致**，
    否則同一件事（請求太大）會依「說謊與否」得到兩種不同的代碼。
    """


@app.middleware("http")
async def media_body_limit(request: Request, call_next):
    """在 multipart 解析前限制圖片請求，避免超大 body 先耗盡暫存磁碟。

    兩道檢查缺一不可：Content-Length 擋掉「老實宣告自己很大」的請求，
    `limited_receive` 擋掉「宣告很小但一直送」的請求。
    只有前者的話，把 header 寫小就能繞過。
    """
    if request.url.path == "/api/chat/image" and request.method == "POST":
        # multipart 邊界與欄位保留 64 KiB；圖片本身仍由端點精確限制 10 MB。
        request_limit = settings.media_max_bytes + 65536
        raw_length = request.headers.get("content-length")
        if raw_length is None or not raw_length.isdigit():
            return JSONResponse({"code": "MEDIA_LENGTH_REQUIRED"}, status_code=411)
        if int(raw_length) > request_limit:
            return JSONResponse({"code": "MEDIA_REQUEST_TOO_LARGE"}, status_code=413)
        received = 0
        exceeded = False
        original_receive = request._receive

        async def limited_receive():
            nonlocal received, exceeded
            message = await original_receive()
            received += len(message.get("body", b""))
            if received > request_limit:
                exceeded = True
                raise _MediaBodyTooLarge
            return message
        request._receive = limited_receive
        try:
            response = await call_next(request)
        except _MediaBodyTooLarge:
            exceeded = True
        # 下游解析被打斷時自己會回 400（見類別說明）。那不是真相：真相是太大。
        if exceeded:
            return JSONResponse({"code": "MEDIA_REQUEST_TOO_LARGE"}, status_code=413)
        return response
    return await call_next(request)

@app.middleware("http")
async def dynamic_cors(request: Request, call_next):
    """CORS 白名單來自各品牌的 allowed_origins，逐次請求即時判斷。

    用自訂中介層而非 CORSMiddleware，是因為白名單要能隨「新增品牌」即時生效，
    而不是每次加品牌都要重啟服務——那違背「品牌可持續增加」的設計目標。

    所有品牌都沒設白名單時全開，並在 log 警告。那個狀態只適合開發。
    """
    origin = request.headers.get("origin", "")
    registry = getattr(request.app.state, "tenants", None)
    allowed: set[str] = set()
    if registry:
        for t in registry.all():
            allowed.update(t.allowed_origins)

    if not allowed:
        permit = origin or "*"
    elif origin in allowed:
        permit = origin
    else:
        permit = ""

    if request.method == "OPTIONS":
        resp = Response(status_code=204)
    else:
        resp = await call_next(request)

    if permit:
        resp.headers["Access-Control-Allow-Origin"] = permit
        resp.headers["Vary"] = "Origin"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp


@app.middleware("http")
async def admin_audit_trail(request: Request, call_next):
    """後台寫入只記人、動作與結果；絕不讀取或保存表單內容。"""
    path = request.url.path
    # /admin/reindex 同時收 cookie 與 X-Admin-Token。這裡若只讀 cookie，
    # 把同一個 session token 從 cookie 搬到標頭就能讓 actor 變成 None，
    # 底下的角色檢查整段被跳過——非 admin 因此能觸發全站重建索引。
    # 2026-09-01 安全稽核抓到的標頭繞過（H2）。
    cookie_token = request.cookies.get(admin.COOKIE) or request.headers.get("x-admin-token")
    actor = admin.actor_from_token(cookie_token)
    pool = getattr(request.app.state, "pool", None)
    if actor is None and cookie_token and pool:
        from .admin_auth import restore_session
        actor = await restore_session(pool, cookie_token)
    if actor and actor.must_change_password and request.url.path not in {
        "/admin/change-password", "/admin/logout"
    } and not request.url.path.startswith("/admin/invite/"):
        return RedirectResponse("/admin/change-password", status_code=303)
    # ADMIN_TOKEN 產生的緊急管理員是永久、撤不掉、稽核 user_id 為 NULL 的權杖。
    # 留著它是為了「所有帳號都進不去」時能救援，但它不該當日常帳號用——
    # 破壞性與影響顧客的操作一律要具名帳號來做，出事才追得到人。
    if admin.is_emergency_admin(actor):
        logger.warning("緊急管理員權杖使用中 method=%s path=%s ip=%s",
                       request.method, path,
                       request.client.host if request.client else "?")
        if request.method == "POST" and path.startswith(admin.EMERGENCY_ADMIN_DENIED):
            return JSONResponse(
                {"code": "EMERGENCY_TOKEN_FORBIDDEN",
                 "detail": "緊急管理員只能用於救援與帳號管理。這項操作請用具名帳號登入後執行，"
                           "稽核紀錄才追得到是誰做的。"},
                status_code=403,
            )
    # 讓頁首知道「你是誰」、側欄知道該列哪些頁、_forbidden() 知道要給頁面還是 JSON。
    # 見 admin.CURRENT_ACTOR／CURRENT_REQUEST 的說明。finally 一定清掉（Codex 異質討論）：
    # 例外或提早 return 都不能讓上一個請求的身分留在 context 裡。
    actor_token = admin.CURRENT_ACTOR.set(actor)
    request_token = admin.CURRENT_REQUEST.set(admin.RequestInfo(
        request.method, request.headers.get("accept", ""), path))
    try:
        return await _admin_trail_after_identity(request, call_next, actor, path)
    finally:
        admin.CURRENT_REQUEST.reset(request_token)
        admin.CURRENT_ACTOR.reset(actor_token)


_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


@app.middleware("http")
async def admin_cross_origin_write_guard(request: Request, call_next):
    """全站 CSRF 閘：/admin 底下所有會改狀態的請求，來源必須是本站（2026-09-13，C1）。

    在這之前 79 條後台 POST 路由只有 2 條檢查 Origin，其餘全靠 cookie 的 SameSite=Strict——
    它擋不了同站不同源（同網域底下別的子網域），也擋不了瀏覽器對 SameSite 的差異實作。
    定義在 admin_audit_trail 之後 ⇒ Starlette 把它放在更外層 ⇒ 先於身分與稽核執行：
    跨站請求連「你是誰」都不用算，也不進稽核（那是攻擊者的請求，不是使用者的動作）。
    判定規則見 admin.write_origin_verdict；擋下來回 403 JSON，並留一行 log 當證據。
    """
    path = request.url.path
    if request.method in _UNSAFE_METHODS and (path == "/admin" or path.startswith("/admin/")):
        ok, why = admin.write_origin_verdict(request)
        if not ok:
            logger.warning("CROSS_ORIGIN_WRITE %s %s origin=%r referer=%r ip=%s", request.method, request.url.path,
                           request.headers.get("origin"), request.headers.get("referer"),
                           request.client.host if request.client else "?")
            return JSONResponse({"code": "CROSS_ORIGIN_WRITE", "reason": why,
                                 "detail": "這個寫入請求不是從後台自己的頁面送出的，已拒絕。"
                                           "請從後台頁面操作；若你是在寫整合程式，請帶正確的 Origin。"},
                                status_code=403)
    return await call_next(request)


async def _admin_trail_after_identity(request: Request, call_next, actor, path: str):
    """admin_audit_trail 在「知道你是誰」之後的部分：角色閘門、執行、稽核。"""
    if actor and actor.role != "admin":
        if path == "/admin":
            return RedirectResponse("/admin/handoffs", status_code=303)
        # 名單的唯一來源在 admin.ADMIN_ONLY_PREFIXES：側欄、空狀態連結、功能表都讀它。
        blocked = admin.ADMIN_ONLY_PREFIXES
        if path.startswith(blocked):
            # 2026-09-10 團隊：「就算是總管理者權限，點進這兩頁還是回傳 ROLE_FORBIDDEN。」
            #
            # 查下來兩件事：
            #   1. 重現時真正 role == "admin" 的身分**會通過**這一層。
            #   2. 但這一行在寫稽核紀錄**之前**就返回了，所以被擋的那一刻
            #      伺服器認為你是誰，**事後沒有任何地方查得到**——
            #      缺陷先消滅了自己的證據，於是「是 bug 還是登錯帳號」無從判斷。
            #
            # 所以不去猜，讓錯誤自己把答案說出來：伺服器眼中你是誰、這一頁要什麼身分、
            # 下一步怎麼辦。瀏覽器看到的是一頁人話，不是一段 JSON；API 呼叫端照舊拿 JSON。
            # 同時留一行 log，下一次就有證據。
            who = f"{actor.display_name or actor.username}（{actor.username}，{actor.role}）"
            logger.warning("ROLE_FORBIDDEN user=%s role=%s path=%s",
                           actor.username, actor.role, path)
            if request.method == "GET" and admin.wants_html(request.headers.get("accept", "")):
                # 頁面產生器與各頁 helper 閘門（admin._forbidden）共用，只有文字不同。
                return HTMLResponse(admin.forbidden_html(
                    actor, title="這一頁需要總管理者權限",
                    reason="這一頁含品牌設定與 LINE 接線資訊，只開放給總管理者（admin）。",
                    hint="如果你<b>確定</b>剛剛是用總管理者帳號登入，但上面顯示的不是 admin，"
                         "通常是瀏覽器還留著先前另一個帳號的登入狀態。請先登出，"
                         "再用總管理者帳號重新登入。"),
                    status_code=403)
            return JSONResponse({"code": "ROLE_FORBIDDEN",
                                 "detail": f"目前身分 {who}；此頁需要 admin"},
                                status_code=403)
    response = await call_next(request)
    from .admin_audit import is_sensitive_read
    sensitive_read = is_sensitive_read(request.method, request.url.path)
    if ((request.method == "POST" and request.url.path.startswith("/admin/")
         and request.url.path != "/admin/login") or sensitive_read):
        actor = admin.actor_from_token(request.cookies.get(admin.COOKIE))
        pool = getattr(request.app.state, "pool", None)
        if actor and pool:
            try:
                from .admin_auth import audit
                await audit(pool, actor, request.method, request.url.path,
                            response.status_code, request.client.host if request.client else "?")
            except Exception:
                logger.exception("後台操作稽核寫入失敗 path=%s", request.url.path)
    return response


app.include_router(admin.router)
# 會員／品牌／表單與群發後台。掛在 admin.router 之後而不是之前：兩者都用
# /admin 前綴，FastAPI 先比對先註冊的，所以既有頁面的路由行為完全不變，
# 新頁面只在既有路由都比不中時才輪到——加頁不會改到已經在用的頁。
app.include_router(admin_members.router)
app.include_router(admin_campaigns.router)
# 短網址成效。掛在群發旁邊是因為它是群發的材料：群發送出前會呼叫
# short_links.personalise()，而在這一頁出現之前，沒有任何畫面建得出一條短碼——
# 零件從 2026 年就寫完了，缺的一直是門（2026-09-07 稽核第 3 項）。
app.include_router(admin_short_links.router)
# 官網機器人的自稱、歡迎詞與嵌入碼（2026-09-11）。獨立一頁而不是塞進 /admin/tenants：
# 那一頁有 LINE 憑證只開給總管理者，這一頁要讓被授權的主管改自己品牌的說法。
app.include_router(admin_web_bots.router)
# 表單與標籤的建立／維護。刻意掛在 /admin/form-setup 而不是 /admin/forms：
# 後者是唯讀的結果頁，同名的話贏的是先掛載的那一個，而那取決於這裡的順序——
# 改一行掛載順序就會讓一整組頁面消失，且不會有任何錯誤訊息。
app.include_router(admin_forms.router)
# 旅程只有「預演」沒有「送出」，是刻意的：介面上不該有一個按了就開始
# 自動發訊息給顧客的按鈕。真的要送必須走程式並明確指定收件人。
app.include_router(admin_journeys.router)
# 稽核查詢。舊的「最近 100 筆」清單留在帳號頁不動：那一份是巡邏用的，
# 這一份是調查用的，兩種需求塞進同一個表格通常兩邊都不好用。
app.include_router(admin_audit.router)
# 圖文選單。這一區的寫入會立刻改變所有顧客打開聊天室看到的畫面，
# 所以它也在緊急權杖的禁區清單裡（見 admin.EMERGENCY_ADMIN_DENIED）。
app.include_router(admin_rich_menus.router)
# 知識匯入。在這之前餵知識只能下命令列，等於這件事只有工程師做得到，
# 而它正好是「機器人懂什麼」的唯一來源。
app.include_router(admin_knowledge_import.router)
# 文件匯入待審（Docling）。worker 丟進來的 PDF/Word/Excel 先進待審表，
# 這一頁預覽、核可後才寫知識庫——既有 knowledge_import 明確拒收 PDF/Word，
# 這條是補那個洞，並加「人工核可才上線」的閘。
app.include_router(admin_knowledge_ingest.router)
# 商品與據點：這兩張表本來就做好了，但沒有介面能填、顧客也碰不到，
# 所以在掛上這一行之前它們對所有人都不存在。
app.include_router(admin_catalog.router)
# 抽獎與生日。兩者都沒有、也不會有「送出訊息」的按鈕：通知要走群發，
# 收件人由人指定（同 admin_journeys 的規矩）。
app.include_router(admin_lottery.router)
app.include_router(admin_birthdays.router)
# 品牌上線清單：唯讀，一頁看完每個品牌哪幾格內容還空著。
# 掛在最後面沒有路由順序的問題——它的前綴 /admin/onboarding 沒有跟任何
# 帶參數的路徑重疊（那種重疊正是「對帳頁被路由順序吃掉」那次的死因）。
app.include_router(admin_onboarding.router)
app.include_router(admin_tag_rules.router)
app.include_router(line_channel.router)
# 新通路 webhook 只在「有設密鑰」時才掛載（審查 M-B）：未設即無此端點（404），
# 不會變成「忘了設 secret 就對外開放、任何人可灌爆 LLM／偽造訊息」的入口。
# 掛上時代表密鑰已設 → _meta_common.verify_signature 走的是 fail-closed 驗章。
if settings.telegram_bot_token and settings.telegram_webhook_secret:
    # 與 Meta 家一致：也要有 webhook_secret 才掛載，否則 /telegram/webhook 無驗證＝開放入口（審查 M-B r2）。
    app.include_router(telegram_channel.router)
if settings.whatsapp_app_secret:
    app.include_router(whatsapp_channel.router)
if settings.messenger_app_secret:
    app.include_router(messenger_channel.router)
if settings.instagram_app_secret:
    app.include_router(instagram_channel.router)
app.include_router(web_channel.router)
# 短網址轉址（/r/{code}）。掛在最後：它的路徑最短，掛前面會蓋掉別人的路由。
app.include_router(link_channel.router)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/health/tunnel")
async def tunnel_health(request: Request):
    """給隧道監控用的探針。刻意不建立對話、不呼叫 AI。

    監控原本打 /api/chat/quick，因為它要確認的不只是「有回應」，
    而是「應用真的啟動完成、路由通」。代價是每分鐘在 conversations
    留下一筆假對話——實測七天累積 9,343 筆，佔全部對話 78.7%，
    害所有營運統計失真，而且每次都花一次 AI 呼叫。

    這個端點提供同樣的保證（品牌註冊表載入代表 startup 跑完了），
    但不寫任何資料。回應含 "hit" 是為了相容監控既有的判斷字串。
    """
    tenants = getattr(request.app.state, "tenants", None)
    loaded = len(tenants.all()) if tenants else 0
    return {
        "hit": loaded > 0,
        "status": "ok" if loaded > 0 else "starting",
        "tenants_loaded": loaded,
        "note": "tunnel probe; no conversation created, no model called",
    }


@app.get("/health/ready")
async def health_ready(request: Request):
    """readiness 探針（liveness 仍走 /health）：真的查 DB，連得上才算 ready。

    K8s 慣例的 liveness/readiness 分離（2026-10-02）：
    - liveness `/health` 刻意自足、不查相依，維持 {"status":"ok"} 恆綠——否則 DB 一抖
      就把整個程序判死、觸發重啟（而重啟救不了 DB）；且 start 腳本 Wait-Ready 綁它，
      把 DB 查進去會讓啟動卡在 DB。所以 /health 不動（有測試釘住）。
    - readiness 這支查 DB＝監控與啟動就緒判定該看的那個。補在這之前，DB 掛了 /health
      仍回 200＝假綠（2026-10-01：/health 不查 DB，08:30 連 3 天 database CRIT 卻 200）。
    不建對話、不呼叫 AI，只 SELECT 1。
    """
    pool = getattr(request.app.state, "pool", None)
    if pool is None:
        return JSONResponse({"status": "not_ready", "detail": "pool 未初始化"}, status_code=503)
    try:
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
    except Exception as exc:  # DB 連不上＝還沒就緒，回 503 讓監控看得出來
        return JSONResponse({"status": "not_ready", "detail": str(exc)[:200]}, status_code=503)
    return {"status": "ready"}


@app.get("/widget")
async def widget():
    """聊天視窗。同一份檔案服務所有品牌，靠網址參數區分：

        <iframe src="https://客服網址/widget?tenant=fit-notes"
                style="border:0;width:400px;height:600px"></iframe>
    """
    path = pathlib.Path(__file__).resolve().parent.parent / "web" / "widget.html"
    # 2026-09-11 團隊：「手機上看不到縮小鍵，歡迎詞也不是中英文。」
    # 伺服器上早就是新版——但他的手機**一次都沒有來要 /widget**（存取紀錄裡只有
    # 輪詢客服訊息的請求）。原因是這裡從來沒給 Cache-Control，瀏覽器就依
    # Last-Modified 自己推算「還新鮮」多久，舊檔越舊、猜得越久。
    # no-cache ＝ 可以存，但每次用之前都要問一聲；沒改就回 304，幾乎不花流量。
    return FileResponse(path, media_type="text/html",
                        headers={"Cache-Control": "no-cache"})


@app.get("/embed-demo")
async def embed_demo():
    """模擬客戶網站的示範頁——用來實測嵌入碼真的會長出氣泡。

    刻意用襯線字型與米色配色，如果 iframe 隔離失效，
    聊天視窗的樣式就會被這一頁污染，一眼看得出來。
    """
    path = pathlib.Path(__file__).resolve().parent.parent / "web" / "embed-demo.html"
    return FileResponse(path, media_type="text/html")


@app.get("/embed.js")
async def embed_js():
    """客戶貼進自己網站的一行腳本，會長出右下角的客服氣泡。

        <script src="https://客服網址/embed.js?tenant=fit-notes" async></script>

    刻意不做驗證：這支腳本是要給任何人的網站載入的，加驗證就沒人裝得起來。
    真正的邊界在 /api/chat——那裡的 tenant 查不到就拒絕，而且 CORS 白名單
    限制了哪些網域可以呼叫。腳本本身不含任何機密。
    """
    path = pathlib.Path(__file__).resolve().parent.parent / "web" / "embed.js"
    return FileResponse(
        path,
        media_type="application/javascript",
        # 客戶網站每個訪客都會載入，快取省頻寬；改版後要立即生效就在網址加 ?v=2。
        # 2026-09-11 由一小時縮成十分鐘：改版後訪客最多晚十分鐘拿到新版。
        # 注意 Cloudflare 的「瀏覽器快取 TTL」設定可能把它蓋成 4 小時（實測 max-age=14400）——
        # 那是 Cloudflare 後台的設定，不在程式裡。聊天視窗本身不受影響：
        # embed.js 開 iframe 時帶了版本號（見 web/embed.js 的 BUILD）。
        headers={"Cache-Control": "public, max-age=600"},
    )


# /admin/reindex 已移到 app/admin.py，並加上 ADMIN_TOKEN 保護。
# 舊版無驗證的版本已移除——那是「任何人都能觸發全庫重建」的漏洞。
