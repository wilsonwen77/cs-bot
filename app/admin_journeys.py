"""旅程後台：三條旅程現在到底在做什麼，看得見。

`app/journeys.py` 把三條旅程做完了，`app/journey_runner.py` 把它們接上時間，
但這兩層都只在 Python 裡跑得動——沒有畫面的話，「這條旅程排了幾個人、
昨天發了幾則、為什麼有三個人沒收到」全部要請人代查資料庫。
資料存了卻沒人看得到，跟沒存的差別只在硬碟用量（同 `app/admin_members.py`）。

## 這一頁最重要的一件事：沒有「真的送出」按鈕

不是還沒做完，是刻意不做。理由與群發後台（`app/admin_campaigns.py`）同一條，
而旅程比群發更嚴重一級：

    群發是人按下去的，按錯了當場有人知道。
    旅程是排程按的，沒有人看著——同樣一個錯，群發是「這一檔發錯了」，
    旅程是「每天發錯，發了三週」。

團隊 保留了「第一則真實推播的收件人由他指定」這個決定權，而
`journeys.run_journey` 要求一份明確的 allow_list、空的直接拒絕。
後台若放一顆送出鈕，等於把那道鎖從介面繞過去——所以這個檔案裡
**一次都沒有出現 `journeys.run_journey`**：唯一會被呼叫的送出相關函式是
`journey_runner.preview_journey`，而那一支的 apply 是寫死的 False。
這件事有測試盯著（`tests/test_journey_runner.py`），因為
「後台沒有送出鈕」這種保護最容易在某次改版時被順手加回來。

所以這一頁的天花板是**預演**：誰在排隊、誰到期了、真的送出去會發給誰、
誰會被疲勞控制跳過——全部攤開來看，但一則都不送。

## 版面

沿用 `admin._page` 與既有 CSS class（card / stats / pill / empty / actions /
table / muted），不自己發明一套：後台是同一個系統，使用者不該在換頁時
覺得自己換了一個產品。個資（LINE userId）一律走 `_mask_identifier`，
理由見 `app/admin_members.py` 開頭的第二點。

獨立成一個 router 而不是塞進 `admin.py`：那個檔已經好幾千行、而且是多寫者熱檔。
掛載由 `app/main.py` 決定，導覽列連結由 `admin.py` 那一側加——兩者都不在本檔。
"""
from __future__ import annotations

import html
import logging

from urllib.parse import urlencode

from fastapi import APIRouter, Cookie, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import journey_runner, journeys, line_messages
from .admin import (_allowed, _authed, _forbidden, _login_page, _mask_identifier,
                    _page, _private_page, _tw_time, actor_from_token, no_brand_empty_state)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/journeys")

# 旅程種類 →（名字, 一句話說明它回答什麼問題）。
# 說明句留在畫面上而不是只留在程式碼裡：三條旅程的差別是語義上的，
# 光看「followup」與「winback」兩個字，沒有人分得出誰會收到哪一則。
KIND_LABELS = {
    journeys.WELCOME: ("新好友歡迎", "加了好友之後一直沒有下文的人"),
    journeys.FOLLOWUP: ("留資跟進", "留過電話或 Email、但後來沒有再互動的人"),
    journeys.WINBACK: ("久未互動喚回", "很久沒有任何動靜的人"),
}

# 旅程狀態 →（人看得懂的字, CSS class）。
# 顏色是語意不是裝飾：草稿是灰（不會發生任何事）；暫停是黃（停在半路、要處理）；
# 啟用中刻意用預設的資訊藍而不是綠——綠會讀成「一切安好」，
# 而「啟用中」真正的意思是「排程隨時會發訊息出去」，那是需要注意不是可以放心。
STATUS_LABELS = {
    journeys.DRAFT: ("草稿", "pill idle"),
    journeys.ACTIVE: ("啟用中", "pill"),
    journeys.PAUSED: ("已暫停", "pill wait"),
}

# 排入紀錄狀態 →（人看得懂的字, CSS class）。
ENROLLMENT_LABELS = {
    journeys.PENDING: ("排隊中", "pill"),
    journeys.SENT: ("已送出", "pill ok"),
    journeys.SKIPPED: ("已跳過", "pill idle"),
    journeys.CANCELLED: ("已取消", "pill idle"),
    journeys.FAILED: ("送出失敗", "pill warn"),
}

# 詳情頁一次列幾筆。排隊名單與原因清單都是「看個大概」用的，
# 不是稽核紀錄——沒有上限的清單在一條跑了半年的旅程上會把後台拖垮。
QUEUE_LIMIT = 20
REASON_LIMIT = 20

_LIST = """
    SELECT j.id, j.tenant_id, j.slug, j.name, j.kind, j.status, j.delay_hours,
           j.created_by, j.created_at, j.activated_at,
           (count(e.id) FILTER (WHERE e.status = 'pending'))::int            AS pending,
           (count(e.id) FILTER (WHERE e.status = 'pending'
                                  AND e.due_at <= NOW()))::int               AS due_now,
           (count(e.id) FILTER (WHERE e.status = 'sent'))::int               AS sent,
           (count(e.id) FILTER (WHERE e.status = 'skipped'))::int            AS skipped,
           (count(e.id) FILTER (WHERE e.status = 'cancelled'))::int          AS cancelled,
           (count(e.id) FILTER (WHERE e.status = 'failed'))::int             AS failed
      FROM journeys j
      LEFT JOIN journey_enrollments e ON e.journey_id = j.id
     WHERE j.tenant_id = ANY($1::int[])
     GROUP BY j.id
     ORDER BY j.tenant_id, j.created_at DESC
     LIMIT 200
"""

_ONE = """
    SELECT j.id, j.tenant_id, j.slug, j.name, j.kind, j.status, j.delay_hours,
           j.created_by, j.created_at, j.activated_at
      FROM journeys j
     WHERE j.id = $1
"""

_COUNTS = """
    SELECT e.status, count(*)::int AS n
      FROM journey_enrollments e
      JOIN journeys j ON j.id = e.journey_id AND j.tenant_id = $2
     WHERE e.journey_id = $1
     GROUP BY e.status
"""

# 「為什麼他沒收到」的答案就在這一句。狀態與原因一起分組，因為同一句原因
# 在不同狀態下的意思不一樣（被疲勞控制跳過 vs 顧客自己來講話所以取消）。
_REASONS = """
    SELECT e.status, COALESCE(e.reason, '（沒有留下原因）') AS reason,
           count(*)::int AS n, max(COALESCE(e.sent_at, e.due_at)) AS latest
      FROM journey_enrollments e
      JOIN journeys j ON j.id = e.journey_id AND j.tenant_id = $2
     WHERE e.journey_id = $1
       AND e.status IN ('skipped', 'cancelled', 'failed')
     GROUP BY e.status, e.reason
     ORDER BY n DESC, latest DESC NULLS LAST
     LIMIT $3
"""

_QUEUE = """
    SELECT m.display_name, m.external_user_id, e.anchor_at, e.due_at
      FROM journey_enrollments e
      JOIN journeys j ON j.id = e.journey_id AND j.tenant_id = $2
      JOIN members  m ON m.id = e.member_id  AND m.tenant_id = j.tenant_id
     WHERE e.journey_id = $1 AND e.status = 'pending'
     ORDER BY e.due_at, e.id
     LIMIT $3
"""

_NAMES = """
    SELECT m.external_user_id, m.display_name
      FROM members m
     WHERE m.tenant_id = $1 AND m.external_user_id = ANY($2::text[])
"""

# 每一頁都要出現的那句話。找不到送出鈕的人會以為系統壞了，
# 所以不能只是「不放按鈕」，要主動說為什麼、以及他現在該做什麼。
_NO_SEND_NOTICE = """<div class="card">
<h2>這個後台按不出「真的發送」</h2>
<p class="muted">這不是功能還沒做完，是刻意留的煞車。旅程是<b>排程自動送</b>的，
沒有人在旁邊看——同樣一個設定寫錯，群發是「這一檔發錯了」，旅程是「每天發錯，發了三週」。
而輕用量方案每月只有 200 則、不可加購，被打擾到封鎖又不可逆（顧客不會自己加回來）。<br>
團隊 保留了第一則真實推播的收件人指定權，送出程式也因此要求一份明確的收件人名單，
名單是空的會直接被拒絕（不是「那就發給全部」）。<br>
所以這裡做到<b>預演</b>為止：誰在排隊、誰到期了、真的送出去會發給誰、誰會被跳過，
全部先攤開來看，但一則都不會送出去。<br>
<b>確認無誤後的下一步：</b>把旅程編號與收件人名單交給工程端，由程式帶名單送出。</p>
</div>"""


# ------------------------------------------------------------------ 小工具

def _e(value) -> str:
    """所有進到 HTML 的東西都走這裡。

    這一頁顯示的幾乎全是使用者自己打的字（旅程名稱、代號）與顧客的暱稱，
    兩者都是外部輸入。少 escape 一處就是一個儲存型 XSS。
    """
    return html.escape("" if value is None else str(value))


def _time(value) -> str:
    return _tw_time(value) if value else "—"


def _delay(hours: int) -> str:
    """把 delay_hours 講成人話。

    資料庫存小時是為了讓歡迎（幾小時）與喚回（幾十天）共用一個單位，
    但「720 小時」在畫面上沒有人讀得出是一個月——單位歧義會讓人把
    「30 天沒互動」看成「30 小時沒互動」，然後覺得旅程發得太兇。
    """
    if hours >= 24 and hours % 24 == 0:
        return f"{hours // 24} 天"
    return f"{hours} 小時"


def _status_pill(status: str) -> str:
    label, css = STATUS_LABELS.get(status, (status, "pill"))
    return f"<span class='{css}'>{_e(label)}</span>"


def _kind_name(kind: str) -> str:
    return KIND_LABELS.get(kind, (kind, ""))[0]


def _guard(token: str | None):
    """登入關卡。回 (actor, 錯誤回應)，兩者必有一個是 None。

    抽成一支的理由與 `admin_members._guard` 相同：這段要在每個端點各寫一次，
    而寫錯一次就是一個 IDOR。
    """
    if not _authed(token):
        return None, _login_page()
    actor = actor_from_token(token)
    if actor is None:
        return None, _forbidden()
    return actor, None


async def _guard_journey(request: Request, token: str | None, journey_id: int):
    """單條旅程的共同關卡：登入 → 找得到 → 是你家品牌的。回 (actor, row) 或 (None, 回應)。

    順序刻意是「先查再擋」但**擋在任何輸出之前**：連「這個編號存不存在」
    都不能洩漏給沒有權限的人。不存在與沒權限回一模一樣的結果，
    分得出來的話這個端點就變成「用編號掃出別家品牌有哪些旅程」的工具
    （2026-09-01 稽核抓過同型 IDOR）。
    """
    actor, denied = _guard(token)
    if actor is None:
        return None, denied
    async with request.app.state.pool.acquire() as conn:
        row = await conn.fetchrow(_ONE, journey_id)
    if row is None or not _allowed(actor, row["tenant_id"]):
        return None, _forbidden()
    return actor, dict(row)


# ------------------------------------------------------------------ 旅程清單

def _counts_line(row: dict) -> str:
    """一條旅程的數字列。零也要顯示出來，不要因為是 0 就藏起來——
    「已跳過 0」與「這裡沒有這個欄位」在畫面上長得一樣，但意思差很多。"""
    return (f"<span class='pill'>排隊中 {row['pending']}</span> "
            f"<span class='pill warn'>其中已到期 {row['due_now']}</span> "
            f"<span class='pill ok'>已送出 {row['sent']}</span> "
            f"<span class='pill idle'>已跳過 {row['skipped']}</span> "
            f"<span class='pill idle'>已取消 {row['cancelled']}</span> "
            f"<span class='pill warn'>失敗 {row['failed']}</span>")


def _missing_kind_row(kind: str, tenant_id: int) -> str:
    """還沒建立的那一條。

    這裡原本只寫「請工程端呼叫 journeys.create_journey」——那句話的意思是
    這個功能對使用者不存在。現在給一顆按鈕，按下去建的是**草稿**：
    不排人、不送訊息，所以按錯的代價是零。
    """
    # 2026-09-07 收密度：1320 視窗實測每張品牌卡 420px，四個品牌一屏只看得到不到三張，
    # 而撐高的是每一列各自重複的兩句解釋（「所以它一個人都不會發」「草稿不排人…」）。
    # 四個品牌都還沒建任何旅程時，同一段話在頁面上出現十二次。解釋搬到頁首講一次，
    # 這一列只留三樣東西：狀態、按鈕、一句最短的後果。
    name, who = KIND_LABELS[kind]
    return (f"<tr><td><b>{_e(name)}</b>"
            f"<div class='muted'>{_e(who)}</div></td>"
            f"<td><span class='pill idle'>還沒建立</span></td>"
            f"<td class='muted'>—</td>"
            f"<td class='actions'>"
            f"<form method='post' action='/admin/journeys/create' style='display:inline'>"
            f"<input type='hidden' name='kind' value='{_e(kind)}'>"
            f"<input type='hidden' name='tenant_id' value='{tenant_id}'>"
            f"<button>用建議內容建草稿</button></form>"
            f"<span class='muted'>　沒建就一個人都不會發</span>"
            f"</td></tr>")


def _status_form(row: dict) -> str:
    """啟用／暫停按鈕。

    啟用只會讓人被排進隊伍——可逆、不送訊息、不佔額度。真的送出去要走程式
    並明確指定收件人，所以這一頁不會有送出鈕。
    """
    if row["status"] == journeys.ACTIVE:
        want, label = journeys.PAUSED, "暫停"
    else:
        want, label = journeys.ACTIVE, "啟用（開始排隊，不送訊息）"
    return (f"<form method='post' action='/admin/journeys/{row['id']}/status'>"
            f"<input type='hidden' name='status' value='{want}'>"
            f"<button>{label}</button></form>")


@router.get("", response_class=HTMLResponse)
async def journey_list(request: Request, csbot_admin: str | None = Cookie(default=None),
                       notice: str = Query(default=""), error: str = Query(default="")):
    """三條旅程現在的狀態。

    刻意把「這個品牌還沒有這條旅程」也列出來，而不是只列已建立的：
    空白的清單看起來像「旅程功能壞了」，而列出三條並標明哪一條還沒建，
    才回答得了「為什麼新好友都沒收到歡迎訊息」這個真正會被問的問題。
    """
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return denied

    tenants = [t for t in request.app.state.tenants.all() if _allowed(actor, t.id)]
    if not tenants:
        return _page("顧客旅程", _NO_SEND_NOTICE + """<div class="card">""" + no_brand_empty_state(
            actor, "旅程一定綁在某一個品牌底下，沒有品牌就沒有旅程可以看。") + "</div>")

    async with request.app.state.pool.acquire() as conn:
        rows = [dict(r) for r in await conn.fetch(_LIST, [t.id for t in tenants])]

    def line(row: dict) -> str:
        name, who = KIND_LABELS.get(row["kind"], (row["kind"], ""))
        return (f"<tr><td><a href='/admin/journeys/{row['id']}'><b>{_e(row['name'])}</b></a>"
                f"<div class='muted'>{_e(name)}·{_e(who)}</div>"
                f"<div class='muted'>代號 {_e(row['slug'])}</div></td>"
                f"<td>{_status_pill(row['status'])}"
                f"<div class='muted'>{_time(row['activated_at'])}</div></td>"
                f"<td>沉默 {_e(_delay(row['delay_hours']))} 後"
                f"<div class='actions' style='margin-top:6px'>{_status_form(row)}</div></td>"
                f"<td>{_counts_line(row)}</td></tr>")

    blocks = []
    for tenant in tenants:
        mine = [r for r in rows if r["tenant_id"] == tenant.id]
        present = {r["kind"] for r in mine}
        body = "".join(line(r) for r in mine)
        body += "".join(_missing_kind_row(k, tenant.id)
                        for k in journeys.KINDS if k not in present)
        blocks.append(
            f"<div class='card'><h2>{_e(tenant.name)}"
            f"<span class='muted'> {_e(tenant.slug)}</span></h2>"
            f"<table><tr><th>旅程</th><th>狀態</th><th>什麼時候發</th>"
            f"<th>人數</th></tr>{body}</table></div>")

    total_pending = sum(r["pending"] for r in rows)
    total_due = sum(r["due_now"] for r in rows)
    total_sent = sum(r["sent"] for r in rows)
    head = f"""<div class="stats">
<div class="stat"><b>{sum(1 for r in rows if r['status'] == journeys.ACTIVE)}</b>
<span>啟用中的旅程</span></div>
<div class="stat"><b>{total_pending}</b><span>排隊中的人</span></div>
<div class="stat"><b>{total_due}</b><span>其中已經到期</span></div>
<div class="stat"><b>{total_sent}</b><span>累計已送出</span></div></div>
<div class="card"><h2>顧客旅程</h2>
<p class="muted">旅程是「時候到了自動說一句話」：某個人從某一刻開始沉默，
過了設定的時間還是沒有動靜，就送一則。同一條旅程對同一個人只會發一次。<br>
「排隊中」是已經排好、等時間到的人；「已到期」是時間到了、下一輪排程會處理的人。
排隊本身不送訊息、也不佔額度，所以看到數字在長是正常的。<br>
標「還沒建立」的那一列按「用建議內容建草稿」建的是<b>草稿</b>：不排人、不送訊息，
建完可以先看內容再決定啟用；按錯的代價是零。</p></div>"""
    # 操作結果用網址帶回來（見 _back）。escape 是因為 error 有可能夾帶
    # JourneyError 的訊息，而那段訊息裡含使用者自己打的旅程代號。
    flash = ""
    if notice:
        flash = f"<div class='card'><b>{_e(notice)}</b></div>"
    elif error:
        flash = f"<div class='card'><b>做不到：</b>{_e(error)}</div>"
    return _page("顧客旅程", flash + head + _NO_SEND_NOTICE + "".join(blocks))


# ------------------------------------------------------------------ 旅程詳情

@router.get("/{journey_id}", response_class=HTMLResponse)
async def journey_detail(journey_id: int, request: Request,
                         csbot_admin: str | None = Cookie(default=None)):
    """一條旅程的全部：狀態、排隊名單、以及「誰沒收到、為什麼」。

    原因那一張表是這一頁存在的主要理由。之後一定會有人問「他為什麼沒收到
    歡迎訊息」，而 `journey_enrollments.reason` 是唯一答得出來的地方——
    沒有這一頁，那個答案要請人代查資料庫才拿得到。
    """
    actor, row = await _guard_journey(request, csbot_admin, journey_id)
    if actor is None:
        return row

    pool = request.app.state.pool
    async with pool.acquire() as conn:
        counts = {r["status"]: r["n"] for r in
                  await conn.fetch(_COUNTS, journey_id, row["tenant_id"])}
        reasons = await conn.fetch(_REASONS, journey_id, row["tenant_id"], REASON_LIMIT)
        queue = await conn.fetch(_QUEUE, journey_id, row["tenant_id"], QUEUE_LIMIT)

    kind_name, kind_who = KIND_LABELS.get(row["kind"], (row["kind"], ""))
    stats = "".join(
        f"<div class='stat'><b>{counts.get(status, 0)}</b><span>{_e(label)}</span></div>"
        for status, (label, _css) in ENROLLMENT_LABELS.items())

    reason_rows = "".join(
        f"<tr><td><span class='{ENROLLMENT_LABELS.get(r['status'], ('', 'pill'))[1]}'>"
        f"{_e(ENROLLMENT_LABELS.get(r['status'], (r['status'], ''))[0])}</span></td>"
        f"<td>{_e(r['reason'])}</td><td>{r['n']} 人</td>"
        f"<td>{_time(r['latest'])}</td></tr>"
        for r in reasons) or (
        "<tr><td colspan=4><div class='empty'><b>還沒有任何人被跳過或取消</b>"
        "<span>這代表到目前為止，排到的人都順利處理完了——"
        "或者這條旅程還沒有跑過任何一輪。</span></div></td></tr>")

    queue_rows = "".join(
        f"<tr><td>{_e(q['display_name'] or '（沒有暱稱）')}</td>"
        f"<td>{_e(_mask_identifier(q['external_user_id'] or ''))}</td>"
        f"<td>{_time(q['anchor_at'])}</td><td>{_time(q['due_at'])}</td></tr>"
        for q in queue) or (
        "<tr><td colspan=4><div class='empty'><b>目前沒有人在排隊</b>"
        "<span>可能是還沒有人符合條件，也可能是排程還沒有跑過。<br>"
        "排入是自動的，而且只會排進「啟用中」的旅程——草稿與暫停中的旅程不排人。</span>"
        "</div></td></tr>")

    head = f"""<div class="card"><h2>{_e(row['name'])} {_status_pill(row['status'])}</h2>
<p class="muted">{_e(kind_name)}——發給{_e(kind_who)}。
從沉默的起點算起，等 <b>{_e(_delay(row['delay_hours']))}</b> 之後送出。<br>
代號 {_e(row['slug'])}·建立者 {_e(row['created_by'] or '—')}·
建立於 {_time(row['created_at'])}·啟用於 {_time(row['activated_at'])}</p>
<div class="actions">
<form method="post" action="/admin/journeys/{journey_id}/preview">
<button>預演一次（不會送出任何訊息）</button></form>
<a href="/admin/journeys">回旅程清單</a></div></div>
<div class="stats">{stats}</div>"""

    queue_card = f"""<div class="card"><h2>排隊中的人（最先到期的 {QUEUE_LIMIT} 位）</h2>
<p class="muted">「沉默起點」是這段沉默從哪一刻開始算的：新好友歡迎是加好友的時間，
另外兩條是最後一次互動的時間。「預計送出」＝沉默起點 ＋ {_e(_delay(row['delay_hours']))}。<br>
到期的那一刻還會再確認一次「他有沒有自己來講話」——有的話這一筆會變成「已取消」，
因為一則罐頭訊息壓在真人對話後面，看起來就是沒有人在聽。</p>
<table><tr><th>暱稱</th><th>識別碼</th><th>沉默起點</th><th>預計送出</th></tr>
{queue_rows}</table></div>"""

    reason_card = f"""<div class="card"><h2>沒有送出的那些，原因是什麼</h2>
<p class="muted">這張表回答的是「他為什麼沒收到」。<b>已跳過</b>是疲勞控制擋下來的
（短時間內被主動敲太多次）；<b>已取消</b>是顧客自己來互動了，這條旅程的前提
（他還在沉默）已經不成立；<b>送出失敗</b>是真的送了但 LINE 那頭回失敗，
而且刻意不會自動重試——不然「一直失敗的那個人」會變成「每輪被試一次的那個人」。</p>
<table><tr><th>結果</th><th>原因</th><th>人數</th><th>最近一次</th></tr>
{reason_rows}</table></div>"""

    return _private_page(f"旅程：{row['name']}",
                         head + _NO_SEND_NOTICE + queue_card + reason_card)


# ------------------------------------------------------------------ 預演

@router.post("/{journey_id}/preview", response_class=HTMLResponse)
async def preview_journey_page(journey_id: int, request: Request,
                               csbot_admin: str | None = Cookie(default=None)):
    """預演：把真的送出去會發生的事整個算一遍，然後什麼都不做。

    這是後台能走到的最遠一步。走的是 `journey_runner.preview_journey`，
    而那一支內部呼叫的是與真實送出**同一支**函式（`journeys.run_journey`），
    只是 apply 寫死成 False——另外寫一套「預演邏輯」的話，預演與實際遲早會
    不一致，而不一致的預演比沒有預演更危險，因為人會照著它做決定。

    預演對象是「所有到期的人」，因為要回答的問題是「真的送會發給誰」。
    這一頁沒有任何參數可以把它變成真的送出：本檔案完全不呼叫 `run_journey`，
    也就沒有一個 apply 參數可以被加上去。

    草稿與暫停中的旅程也預演得動——「先看看它會發給誰」正是決定要不要啟用時
    最需要的那一眼（`journeys.run_journey` 把狀態鎖放在 apply 之後就是為了這個）。
    """
    actor, row = await _guard_journey(request, csbot_admin, journey_id)
    if actor is None:
        return row

    pool = request.app.state.pool
    report = await journey_runner.preview_journey(pool, journey_id)

    ids = [d.get("external_user_id", "") for d in report.details]
    names: dict[str, str] = {}
    if ids:
        async with pool.acquire() as conn:
            names = {r["external_user_id"]: (r["display_name"] or "")
                     for r in await conn.fetch(_NAMES, row["tenant_id"], ids)}

    def line(item: dict) -> str:
        user_id = item.get("external_user_id", "")
        status = item.get("status", "")
        if status == "would_send":
            pill, label = "pill ok", "會收到"
        else:
            label, pill = ENROLLMENT_LABELS.get(status, (status, "pill idle"))
            label = f"會被記成「{label}」"
        return (f"<tr><td>{_e(names.get(user_id) or '（沒有暱稱）')}</td>"
                f"<td>{_e(_mask_identifier(user_id))}</td>"
                f"<td><span class='{pill}'>{_e(label)}</span></td>"
                f"<td>{_e(item.get('reason') or '—')}</td></tr>")

    rows_html = "".join(line(d) for d in report.details) or (
        "<tr><td colspan=4><div class='empty'><b>目前沒有任何人到期</b>"
        "<span>預演只看「已經到期、還沒處理」的人。排隊中但時間還沒到的人不會出現在這裡——"
        "他們的預計送出時間在上一頁的排隊名單裡。</span></div></td></tr>")

    would_send = max(report.planned - report.skipped - report.cancelled, 0)
    box = f"""<div class="card"><h2>預演結果：{_e(row['name'])}</h2>
<p class="muted">預演對象是這條旅程<b>目前所有到期的人</b>。
<b>這一次沒有送出任何訊息、沒有扣任何額度、也沒有改動任何一筆排入紀錄。</b></p>
<div class="actions">
<span class="pill">到期 {report.planned} 人</span>
<span class="pill ok">真的送出時會發給 {would_send} 人</span>
<span class="pill idle">會被跳過 {report.skipped} 人</span>
<span class="pill idle">會被取消 {report.cancelled} 人</span>
<span class="pill warn">實際已花 {report.quota_used} 則額度</span>
</div>
<p class="muted">「會被跳過」是疲勞控制擋下來的；「會被取消」是那個人已經自己來
互動了，所以這條旅程的前提不成立。原因欄寫的就是之後顧客問「為什麼我沒收到」
時的答案。</p>
<table><tr><th>暱稱</th><th>識別碼</th><th>預演結果</th><th>原因</th></tr>{rows_html}</table>
<div class="actions" style="margin-top:12px">
<form method="post" action="/admin/journeys/{journey_id}/preview">
<button>再預演一次</button></form>
<a href="/admin/journeys/{journey_id}">回旅程詳情</a></div></div>"""
    logger.info("後台預演旅程 journey=%s by=%s 到期=%s",
                journey_id, actor.username, report.planned)
    return _private_page(f"預演：{row['name']}", box + _NO_SEND_NOTICE)


# --------------------------------------------------------------- 建立第一條
#
# 在這之前，三條旅程一條都開不了：後台只會顯示「還沒建立，請工程端呼叫
# journeys.create_journey」。那句話的意思是這個功能對使用者並不存在。
#
# 建出來的一律是**草稿**。草稿不排人、不送訊息，所以按錯的代價是零；
# 啟用是另一個按鈕、另一次決定。建立與啟用分兩步，是這個系統整條發送路徑
# 一貫的作法（群發也是 create 與 approve 分開）。

_SUGGESTED = {
    journeys.WELCOME: {
        "name": "新好友歡迎",
        "delay_hours": 3,
        "text": ("{{會員姓名}}您好，我是{{品牌名稱}}的客服小幫手 👋\n\n"
                 "剛剛加了好友之後還沒聊到，先跟您說一聲：想了解產品怎麼用、"
                 "尺寸怎麼選，或家人使用的情境，都可以直接問我。\n\n"
                 "如果現在最擔心的是某一件事，也可以先說那一件，我順著幫您整理。"),
    },
    journeys.FOLLOWUP: {
        "name": "留資後跟進",
        "delay_hours": 72,
        "text": ("{{會員姓名}}您好，前陣子您留了聯絡方式給{{品牌名稱}} 🙂\n\n"
                 "想確認一下當時的問題後來有沒有解決？如果還在考慮，"
                 "或有想再問的地方，直接回這則訊息就可以，我會接著幫您看。"),
    },
    journeys.WINBACK: {
        "name": "久未互動喚回",
        "delay_hours": 720,
        # 最後一句是刻意的：給對方一個「不回也沒關係」的出口。
        # 喚回訊息最容易被讀成推銷，而被封鎖不可逆——顧客不會自己加回來。
        # 一句話換來的是他不必為了不理我們而封鎖我們。
        "text": ("{{會員姓名}}您好，好一陣子沒聊到了 🌿\n\n"
                 "這段時間我們把常見問題整理得更清楚了一些。之後不管是產品、"
                 "App 還是照護上的情況，隨時回來問一句就好。\n\n"
                 "（如果暫時用不到，也不用特別回覆，我不會一直打擾您。）"),
    },
}


def _back(notice: str = "", error: str = "") -> RedirectResponse:
    """做完就回清單頁，用網址帶一句話。

    303 而不是 302：POST 之後要讓瀏覽器改用 GET，否則使用者按重新整理
    會再送一次同樣的請求——在「建立」與「啟用」這兩個動作上，
    重送的後果分別是一個錯誤訊息與一次不必要的狀態變更。
    """
    query = urlencode({k: v for k, v in (("notice", notice), ("error", error)) if v})
    return RedirectResponse(f"/admin/journeys{'?' + query if query else ''}",
                            status_code=303)


def _suggested_messages(kind: str) -> list[dict]:
    return line_messages.as_request(line_messages.text_message(_SUGGESTED[kind]["text"]))


@router.post("/create")
async def create_journey(request: Request, csbot_admin: str | None = Cookie(default=None)):
    """用建議內容建一條草稿。

    kind 與 tenant_id 都是外部輸入，兩個都要驗。kind 不在白名單就拒絕——
    否則 `_SUGGESTED[kind]` 會是 KeyError，而一個 500 頁面比一句話難懂得多。
    tenant_id 沒授權也拒絕，而且與「沒有這個品牌」回一模一樣的結果：
    分得出來的話，這個端點就變成品牌探測器。
    """
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return denied

    form = await request.form()
    kind = str(form.get("kind") or "").strip()
    raw_tenant = str(form.get("tenant_id") or "").strip()
    if kind not in _SUGGESTED:
        return _back(error="不認得這種旅程，請用頁面上的按鈕操作。")
    if not raw_tenant.isdigit() or not _allowed(actor, int(raw_tenant)):
        return _back(error="你的帳號沒有這個品牌的權限。")

    tenant_id = int(raw_tenant)
    plan = _SUGGESTED[kind]
    try:
        await journeys.create_journey(
            request.app.state.pool, tenant_id=tenant_id, slug=kind,
            name=plan["name"], kind=kind, messages=_suggested_messages(kind),
            delay_hours=plan["delay_hours"],
            created_by=getattr(actor, "username", "") or "")
    except journeys.JourneyError as exc:
        # JourneyError 的訊息本來就是寫給人看的（含「這個品牌已經有這條了」），
        # 直接顯示比包一層「操作失敗」有用得多。
        return _back(error=str(exc))
    except Exception:
        logger.exception("建立旅程失敗 kind=%s tenant=%s", kind, tenant_id)
        return _back(error="建立失敗，請看伺服器記錄。")

    logger.info("後台建立旅程 kind=%s tenant=%s by=%s", kind, tenant_id, actor.username)
    return _back(notice=f"已建立草稿「{plan['name']}」。"
                        "草稿不排人也不送訊息，確認內容後再啟用。")


@router.post("/{journey_id}/status")
async def set_status(journey_id: int, request: Request,
                     csbot_admin: str | None = Cookie(default=None)):
    """啟用或暫停。

    啟用之後會發生的事只有一件：符合條件的人被**排進隊伍**。排隊是可逆的
    （一列 pending，刪得掉），不送訊息、不佔額度。真的送出去仍然要走程式
    並明確指定收件人——所以這一頁沒有、也不會有送出鈕。
    """
    actor, row = await _guard_journey(request, csbot_admin, journey_id)
    if actor is None:
        return row

    form = await request.form()
    want = str(form.get("status") or "").strip()
    if want not in (journeys.ACTIVE, journeys.PAUSED):
        return _back(error="只能啟用或暫停。")
    try:
        if want == journeys.ACTIVE:
            await journeys.activate(request.app.state.pool, journey_id)
            note = (f"「{row['name']}」已啟用：符合條件的人會被排進隊伍。"
                    "排隊不送訊息也不佔額度。")
        else:
            await journeys.pause(request.app.state.pool, journey_id)
            # 暫停不清空排隊名單是刻意的（見 journeys.pause）：清掉的話，
            # 重新啟用時所有人會一起到期，那是最糟的一種恢復。
            note = f"「{row['name']}」已暫停。已經排隊的人留著，不會被送出。"
    except Exception:
        logger.exception("切換旅程狀態失敗 journey=%s", journey_id)
        return _back(error="切換狀態失敗，請看伺服器記錄。")
    logger.info("後台切換旅程狀態 journey=%s -> %s by=%s", journey_id, want, actor.username)
    return _back(notice=note)
