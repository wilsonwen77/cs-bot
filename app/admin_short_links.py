"""短網址與點擊成效的後台頁面：把已經寫好的零件接上一扇門。

## 這一頁為什麼存在

`app/short_links.py` 早就完整：發短碼、轉址、個人化簽章、點擊歸戶都在，
`app/broadcast_sender.py:248` 也已經在群發送出前呼叫 `personalise()`。
但 2026-09-07 稽核實測，`create()` 與 `stats()` 在 `app/`、`scripts/` 裡的
生產呼叫端是 **0**——`create()` 自己的 docstring 寫著「這一層是後台按下
『建立』的同步動作」，而那顆鈕不存在。

零件齊全，沒有門。成效歸因於是卡在第一步：沒有人建得出短網址，
就沒有點擊；沒有點擊，「發送 → 點擊 → 購買」的漏斗從第三格斷掉，
而且**事後補不回來**（sql/025-short-links.sql 開頭那段的理由）。

這一頁只做兩件事，刻意不多：

    建立   選品牌、貼目標網址、給一個用途標籤，按下去拿到完整網址去複製。
    看成效 這個品牌的短網址清單（點擊、不重複人數、最後點擊），點進去看誰點的。

停用、改目標、到期日、活動彙總都**沒有做**。它們各自都是一刀，
而今天缺的是「有沒有門」，不是「門上有幾個把手」。

## 接線（我不動 app/main.py 與 app/admin.py，那是多寫者熱檔）

    1. app/main.py    `from . import admin_short_links`，
                      並在其他 admin router 旁 `app.include_router(admin_short_links.router)`
    2. app/admin.py   側欄 `nav-group「會員與行銷」` 那一行（約 :1077），
                      建議插在 `<a href="/admin/campaigns">分眾群發</a>` 後面：
                      `<a href="/admin/short-links">短網址成效</a>`
                      ——短網址是群發的材料，兩者相鄰才找得到。

    順帶一條建議（不是接線必需，請整合的人自行判斷）：
    `EMERGENCY_ADMIN_DENIED`（app/admin.py :63）建議加上 `/admin/short-links/`。
    理由與 `/admin/campaigns/` 同型：短網址是**掛在我們網域底下的轉址**，
    救援用的萬用權杖能建它，就等於能用我們的網域名義把人導去任何地方。
    看（GET）不受影響，那個清單只擋帶斜線的子路徑。

    掛上第 1 步卻沒做第 2 步的話，`tests/test_admin_reachability.py` 會紅
    （這一頁沒有任何入口）。詳情頁路徑帶大括號，那條掃描器本來就會略過。

## 三件非做不可的事

1. **品牌牆，GET 也要擋。** 這一頁看得到「誰點了什麼」＝顧客行為資料。
   這個專案 2026-09-01 鎖了寫入、9-07 才發現讀取還開著（權限跟著「會不會
   改資料」走，但外洩只要「印得出來」）。所以清單頁、詳情頁、建立端點
   走的是同一組 `_allowed()`／`_pick_tenant()`，而且**權限外與不存在回同一種
   `_forbidden()`**——分得出來的話，這個端點就變成「用流水號掃出別家品牌
   有哪些活動」的工具（`short_links.stats()` 的 docstring 講的正是這件事）。

2. **空狀態要說得出下一步，而且那個下一步是看的人打得開的。**
   這個專案清掉過 11 個「指到你打不開的頁面」的假出口。所以這裡分兩種寫法：
   建得了的人看到的是本頁那張表單（同一頁的錨點，一定打得開）；建不了的人
   （agent）看到的是「請管理員或主管建立」，**不放任何連結**——
   給他一顆按了會 403 的鈕，比不給更糟。

3. **0 要說清楚是哪一種 0。** 這一頁有三種不同的零，畫面上必須長得不一樣：
       這個品牌還沒有短網址   → 什麼都還沒開始，去建第一條
       這條短網址還沒有人點過 → 建好了但沒發出去、或發了沒人點
       點了 N 次但 0 人認得出 → 有人點，只是都不帶識別碼（沒走群發個人化）
   三種都顯示成空表格的話，「還沒發」與「發了沒人理」會被當成同一件事，
   而它們要做的下一步完全相反。

版面與 CSS class 從 `admin._page` 借過來，不自己發明一套：後台是同一個系統。
"""
from __future__ import annotations

import html
import logging
from urllib.parse import urlencode

from fastapi import APIRouter, Cookie, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import short_links
from .admin import (_allowed, _authed, _forbidden, _login_page, _page,
                    _private_page, _tw_time, actor_from_token, no_brand_empty_state)
from .config import settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/short-links")

# 建得了短網址的角色。跟群發、貼標同一組：短網址是掛在我們網域底下的轉址，
# 誰建得出來，誰就能用我們的名義把顧客導去任何地方。
_ACT_ROLES = frozenset(["admin", "supervisor"])

# 用途標籤的長度上限。存進 short_links.campaign（TEXT，沒有長度限制），
# 這裡擋的不是資料庫而是版面：一個三千字的標籤會把整張表格擠爛，
# 而且那種輸入多半是貼錯東西了。刻意用「退件並說明」而不是靜靜截斷——
# 截斷之後他手上那個標籤跟畫面上顯示的不是同一個。
_MAX_CAMPAIGN = 60

# 清單一頁最多幾條。短網址的量級是幾百，超過的話要的是搜尋不是更長的表。
_LIST_LIMIT = 200
# 詳情頁最多列幾次點擊。這是明細不是報表：要看全部的人該用匯出，而那還沒有做。
_CLICK_LIMIT = 200

# 三種零各自的說法。寫成常數是因為它們是這一頁的契約：
# 混成同一句話的那一刻，這一頁就退回成「空表格」。
NO_LINKS = "這個品牌還沒有建立任何短網址"
NO_CLICKS = "還沒有人點過"
ANON_ONLY = "都認不出是誰"

# 清單：LEFT JOIN 從 short_links 出發，理由與 short_links._STATS 同源——
# 零點擊的連結也要回得出「0 次」，而不是整列消失。整列消失的話，
# 「還沒有人點」會被顯示成「這條連結不存在」。
# 品牌牆在 WHERE 的第一個條件，這一句沒有第二條路徑可以繞過它。
_LIST = """
    SELECT l.id, l.code, l.target_url, l.campaign, l.created_by, l.created_at,
           l.is_active, l.expires_at,
           count(c.id)::int                  AS clicks,
           count(DISTINCT c.member_id)::int  AS members,
           max(c.clicked_at)                 AS last_click_at
      FROM short_links l
      LEFT JOIN short_link_clicks c ON c.link_id = l.id
     WHERE l.tenant_id = $1
     GROUP BY l.id
     ORDER BY l.created_at DESC
     LIMIT """ + str(_LIST_LIMIT)

# 詳情頁的那一列。品牌牆是**查詢條件**而不是取回來再比對：
# 「取回來再比對」多一條分支，而漏掉那條分支的症狀是安靜地把別家的資料印出來。
# 一句就問完「這條在不在你管得到的品牌裡」，所以這裡只有一道牆、沒有第二條路。
_ONE = """
    SELECT id, tenant_id, code, target_url, campaign, created_by, created_at,
           is_active, expires_at
      FROM short_links
     WHERE id = $1 AND tenant_id = ANY($2::int[])
"""

# 誰點的。member_id 是 NULL 的（多數）也要列出來——那是「有人點了但認不出是誰」，
# 跟「沒有人點」是兩件事。display_name 用 LEFT JOIN 取，會員被刪掉之後
# （member_id 被設成 NULL）那一列仍然留著，因為點擊數是活動成效不是那個人的資料。
_CLICKS = """
    SELECT c.clicked_at, c.member_id, m.display_name, c.user_agent, c.referer
      FROM short_link_clicks c
      LEFT JOIN members m ON m.id = c.member_id
     WHERE c.link_id = $1
     ORDER BY c.clicked_at DESC
     LIMIT """ + str(_CLICK_LIMIT)


def _e(value) -> str:
    """所有進到 HTML 的東西都走這裡。

    這一頁顯示的幾乎全是外部輸入：目標網址與用途標籤是後台自己打的、
    暱稱是顧客自己取的、User-Agent 是瀏覽器送來的。少 escape 一處
    （尤其是 UA，那是**顧客那端完全控制得了**的字串）就是一個儲存型 XSS。
    """
    return html.escape("" if value is None else str(value))


def _allowed_tenants(request: Request, actor) -> list:
    return [t for t in request.app.state.tenants.all() if _allowed(actor, t.id)]


def _pick_tenant(tenants: list, raw):
    """網址／表單指定的品牌。不在權限內＝不存在，兩者回同一個 None。

    「忽略無效參數、顯示第一個」看起來沒事，但它讓人以為自己在看 A 品牌
    而其實在看 B 品牌的顧客點擊——而那是外洩，不是顯示錯誤。
    """
    if raw is None or raw == "":
        return tenants[0] if tenants else None
    try:
        wanted = int(raw)
    except (TypeError, ValueError):
        return None
    return next((t for t in tenants if t.id == wanted), None)


def _public_base(request: Request):
    """組短網址用的對外網址前綴，以及「這個前綴可不可信」。

    沒設 PUBLIC_BASE_URL 時退回這次請求的 base_url（同 admin._admin_base_url），
    但那多半是內網位址——而這一頁產出的東西是**要拿去印在文宣上的**。
    印錯的網址收不回來，所以第二個回傳值讓畫面能主動說「這個網址不能拿去印」，
    而不是安靜地給一個看起來很正常的內網位址。
    """
    configured = (settings.public_base_url or "").rstrip("/")
    if configured:
        return configured, True
    return str(request.base_url).rstrip("/"), False


def _short_url(base: str, code: str) -> str:
    return base + "/r/" + code


def _time(value) -> str:
    return _tw_time(value) if value else "—"


def _copy_button(element_id: str) -> str:
    """複製鈕。JS 函式來自 admin._page 內嵌的那段，兩條路都失敗時它會誠實說失敗。"""
    return ('<button type="button" onclick="csbotCopy(' + "'" + element_id + "'"
            + ', this)">複製</button>')


def _back(tenant_id: int, created: str = "", error: str = "") -> RedirectResponse:
    """PRG：建立完一律導回清單，按 F5 不會再建一條。"""
    query = dict(tenant_id=tenant_id)
    if error:
        query["error"] = error
    elif created:
        query["created"] = created
    return RedirectResponse("/admin/short-links?" + urlencode(query), status_code=303)


def _clicks_cell(clicks: int, members: int) -> str:
    """清單上那一格。三種零裡的後兩種在這裡就要分開。"""
    if not clicks:
        return "<span class='muted'>" + NO_CLICKS + "</span>"
    if not members:
        return f"{clicks} 次<div class='muted'>{ANON_ONLY}</div>"
    return f"{clicks} 次<div class='muted'>{members} 人</div>"


def _base_warning(trustworthy: bool) -> str:
    """沒設 PUBLIC_BASE_URL 時的紅字。

    這一頁產出的網址是要拿去印、拿去貼給顧客的。內網位址在畫面上跟對外位址
    長得一模一樣，而印出去之後收不回來——所以這件事要主動說，不能等人發現。
    """
    if trustworthy:
        return ""
    return ("<p class='muted' style='color:var(--st-danger)'>注意：這台沒有設定 "
            "PUBLIC_BASE_URL，上面顯示的是這次連線的位址，很可能是內網的。"
            "拿去印或貼給顧客之前請先確認對外網址。</p>")


def _flash(request: Request, base: str, trustworthy: bool) -> str:
    """剛建好那一條的完整網址（或失敗的紅字）。

    網址用 <code id> 包起來給 admin._page 裡的 csbotCopy 用——建立短網址的
    下一個動作一定是「複製它」，而人工重打一串七碼會打錯（短碼字元集已經
    拿掉了 0/O/1/l/I，但那防的是照著印刷品打，不是防這裡）。
    """
    params = request.query_params
    if params.get("error"):
        return ("<div class='card' style='border-color:var(--st-danger)'>"
                "<b>沒有建立：</b>" + _e(params["error"]) + "</div>")
    code = (params.get("created") or "").strip()
    if not code:
        return ""
    return ("<div class='card'><h2>建好了</h2>"
            "<p>完整網址：<code id='new-short-url'>" + _e(_short_url(base, code)) +
            "</code> " + _copy_button("new-short-url") + "</p>"
            "<p class='muted'>貼進群發訊息裡就會自動換成每個人專屬的版本，"
            "點擊才認得出是誰——這一段不用你做任何事。</p>"
            + _base_warning(trustworthy) + "</div>")


def _create_form(tenant, can_act: bool, has_links: bool) -> str:
    """建立表單。建不了的人看到的是解釋，不是一顆按了會 403 的鈕。"""
    if not can_act:
        # 刻意不放連結：這個角色打不開帳號頁，指過去就是一個假出口。
        return ("<div class='empty'><b>你的角色看得到成效、建不了短網址</b>"
                "<span>短網址是掛在我們網域底下的轉址，跟群發同一組角色"
                "（管理員、主管）才能建立。請他們建好之後把網址給你。</span></div>")
    first = "" if has_links else "這會是這個品牌的第一條。"
    return f"""<form method="post" action="/admin/short-links/create" id="new">
<input type="hidden" name="tenant_id" value="{tenant.id}">
<div class="grid">
<label><span>目標網址（顧客點下去會到的地方）</span>
<input name="target_url" placeholder="https://example.com/autumn" required></label>
<label><span>用途標籤（之後在清單上認得出這條是做什麼的）</span>
<input name="campaign" placeholder="秋季DM" maxlength="{_MAX_CAMPAIGN}"></label>
</div>
<div class="actions" style="margin-top:12px"><button>建立短網址</button>
<span class="muted">只收 https：LINE 訊息裡的 http 連結會被安靜擋掉，
顧客那端只看到點了沒反應。{first}</span></div>
</form>"""


def _list_row(row, base: str) -> str:
    label = _e(row["campaign"]) if row["campaign"] else "<span class='muted'>沒有標籤</span>"
    who = _e(row["created_by"]) if row["created_by"] else "—"
    return (f"<tr><td><a href='/admin/short-links/{row['id']}'><b>{_e(row['code'])}</b></a>"
            f"<div class='muted'>{_e(_short_url(base, row['code']))}</div></td>"
            f"<td>{label}</td>"
            f"<td class='muted'>{_e(row['target_url'])}</td>"
            f"<td>{_clicks_cell(row['clicks'], row['members'])}</td>"
            f"<td>{_time(row['last_click_at'])}</td>"
            f"<td>{who}<div class='muted'>{_time(row['created_at'])}</div></td></tr>")


@router.get("", response_class=HTMLResponse)
async def short_link_list(request: Request,
                          tenant_id: str = Query(default=""),
                          csbot_admin: str = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _forbidden()
    tenants = _allowed_tenants(request, actor)
    if not tenants:
        return _page("短網址成效", """<div class="card"><h2>短網址成效</h2>""" + no_brand_empty_state(
            actor, "短網址一定屬於某一個品牌（成效要算給誰看是建立當下的事實），"
                   "沒有品牌就沒有連結可以看。") + "</div>")
    tenant = _pick_tenant(tenants, tenant_id)
    if tenant is None:
        # 不存在與沒權限同一種回應。分得出來的話，這個端點就是一台
        # 「用品牌編號掃出系統裡有哪些品牌」的機器。
        return _forbidden()

    async with request.app.state.pool.acquire() as conn:
        rows = await conn.fetch(_LIST, tenant.id)
    base, trustworthy = _public_base(request)
    can_act = actor.role in _ACT_ROLES

    brand_links = " ".join(
        "<a class='pill " + ("ok" if t.id == tenant.id else "idle") + "' "
        f"href='/admin/short-links?tenant_id={t.id}'>{_e(t.name)}</a>" for t in tenants)

    if rows:
        table = ("<table><tr><th>短碼</th><th>用途</th><th>目標網址</th>"
                 "<th>點擊</th><th>最後點擊</th><th>誰建的</th></tr>"
                 + "".join(_list_row(r, base) for r in rows) + "</table>")
    elif can_act:
        # 下一步就在同一頁上，所以指的是本頁的表單而不是別的網址——
        # 同一頁的錨點是這裡唯一保證「看的人打得開」的出口。
        table = ("<div class='empty'><b>" + NO_LINKS + "</b>"
                 "<span>用<a href='#new'>上面那張表單</a>開第一條：貼上活動頁網址、"
                 "給它一個看得懂的用途標籤，按下建立就會拿到一條完整網址。"
                 "把那條網址貼進群發訊息裡，點擊就會自動算進來。</span></div>")
    else:
        table = ("<div class='empty'><b>" + NO_LINKS + "</b>"
                 "<span>要等管理員或主管建立第一條，這裡才會有成效可以看。</span></div>")

    return _page("短網址成效", f"""{_flash(request, base, trustworthy)}
<div class="card"><h2>短網址成效 <span class="muted">{_e(tenant.name)}</span></h2>
<p class="muted">品牌：{brand_links}</p>
<p class="muted">短網址是成效歸因的入口：發出去的連結被點了幾次、被哪些人點的，
只有走這裡建立的網址算得出來。貼進群發訊息之後，每個人拿到的是專屬版本，
所以「誰點了」認得出來——直接貼原始網址則什麼都算不到。</p>
{_create_form(tenant, can_act, bool(rows))}</div>
<div class="card"><h2>這個品牌的短網址（{len(rows)}）</h2>{table}</div>""")


@router.post("/create")
async def create_short_link(request: Request,
                            tenant_id: str = Form(default=""),
                            target_url: str = Form(default=""),
                            campaign: str = Form(default=""),
                            csbot_admin: str = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None or actor.role not in _ACT_ROLES:
        return _forbidden()
    # GET 沒帶品牌可以有預設（顯示第一個，是體貼）；POST 不可以。
    # 表單一定會帶 tenant_id，沒帶就是不正常的請求——這時候猜一個等於替使用者
    # 決定要寫到哪個品牌底下，而成功訊息跟建對了長得一模一樣。
    # 多品牌的主管會中：連結建在「有權限的第一個品牌」底下而不自知，
    # 於是那條連結的點擊算進了另一個品牌的成效。
    if not tenant_id.strip():
        return _forbidden()
    tenant = _pick_tenant(_allowed_tenants(request, actor), tenant_id)
    if tenant is None:
        return _forbidden()

    label = campaign.strip()
    if len(label) > _MAX_CAMPAIGN:
        return _back(tenant.id,
                     error=f"用途標籤最多 {_MAX_CAMPAIGN} 個字，收到 {len(label)} 個。")
    try:
        code = await short_links.create(
            request.app.state.pool, tenant.id, target_url,
            campaign=label or None, created_by=actor.username)
    except short_links.ShortLinkError as exc:
        # create() 刻意不吞例外（它的 docstring 講得很白：失敗要讓按的人立刻知道，
        # 否則他會拿著一個不存在的短碼去印文宣）。這裡把那句話變成畫面上的紅字。
        return _back(tenant.id, error=str(exc))
    logger.info("後台建立短網址 tenant=%s code=%s campaign=%s by=%s",
                tenant.id, code, label or "-", actor.username)
    return _back(tenant.id, created=code)


def _verdict(clicks: int, members: int) -> str:
    """詳情頁最上面那句話。三種零裡的後兩種在這裡分開。"""
    if not clicks:
        return ("<b>這條短網址" + NO_CLICKS + "。</b>"
                "連結是好的，只是還沒有人點——可能還沒發出去，也可能發了沒人點。"
                "這跟「" + NO_LINKS + "」是兩件事：那是還沒開始，這是開始了還沒有回應。")
    if not members:
        return (f"<b>被點了 {clicks} 次，但{ANON_ONLY}。</b>"
                "認得出人要靠發送時附在網址上的識別碼，而那只有走群發（訊息裡貼這條短網址）"
                "才會自動加上。直接把網址貼給人、印在文宣上、或被轉貼出去的點擊，"
                "算得出次數但算不出人——這不是壞掉，是那條路徑本來就沒有身分。")
    return (f"<b>被點了 {clicks} 次，其中認得出 {members} 位。</b>"
            "不重複人數只算認得出身分的那些；認不出人的點擊不會被算進去，"
            "也不該被算——把它們當成不同的人，會讓這個數字比真實人數大得多。")


def _who(event) -> str:
    """這一次點擊是誰。認不出人是正常狀態，不是錯誤，所以它有自己的說法。"""
    if not event["member_id"]:
        return "<span class='muted'>認不出是誰</span>"
    name = (event["display_name"] or "").strip()
    shown = _e(name) if name else ("會員 #" + str(event["member_id"]))
    return f"<a href='/admin/members/{event['member_id']}'>{shown}</a>"


def _click_row(event) -> str:
    agent = _e(event["user_agent"]) if event["user_agent"] else "—"
    came = _e(event["referer"]) if event["referer"] else "—"
    return (f"<tr><td>{_time(event['clicked_at'])}</td><td>{_who(event)}</td>"
            f"<td class='muted'>{agent}</td><td class='muted'>{came}</td></tr>")


@router.get("/{link_id}", response_class=HTMLResponse)
async def short_link_detail(request: Request, link_id: int,
                            csbot_admin: str = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _forbidden()
    tenants = _allowed_tenants(request, actor)
    if not tenants:
        return _forbidden()

    pool = request.app.state.pool
    async with pool.acquire() as conn:
        row = await conn.fetchrow(_ONE, link_id, [t.id for t in tenants])
    if row is None:
        # 不存在、別家的、被刪掉的，三者同一種回應：link_id 是流水號猜得到，
        # 分得出來的話這一頁就是「用編號掃出別家有哪些活動」的工具。
        return _forbidden()
    tenant = next(t for t in tenants if t.id == row["tenant_id"])

    # 這一句就是 stats() 的正規呼叫方式：後台一定要帶 tenant_id。
    # 上面已經比對過歸屬，這裡再帶一次不是多餘——它讓「哪一條路徑忘了比對」
    # 的後果從外洩降級成查不到（short_links.stats 的 docstring 講的正是這個）。
    summary = await short_links.stats(pool, link_id, tenant_id=tenant.id) or dict()
    clicks = int(summary.get("clicks") or 0)
    members = int(summary.get("members") or 0)

    async with pool.acquire() as conn:
        events = await conn.fetch(_CLICKS, link_id)
    base, trustworthy = _public_base(request)

    if events:
        table = ("<table><tr><th>時間</th><th>誰</th><th>裝置</th><th>從哪裡來</th></tr>"
                 + "".join(_click_row(e) for e in events) + "</table>")
    else:
        table = ("<div class='empty'><b>" + NO_CLICKS + "</b>"
                 "<span>這條連結還沒有收到任何一次點擊，所以沒有明細可以看。"
                 "把上面那條網址貼進群發訊息發出去，點擊就會出現在這裡。</span></div>")

    code = _e(row["code"])
    label = _e(row["campaign"]) if row["campaign"] else "<span class='muted'>沒有標籤</span>"
    state = "" if row["is_active"] else "　<span class='pill warn'>已停用</span>"
    expires = ("　到期：" + _time(row["expires_at"])) if row["expires_at"] else ""
    maker = _e(row["created_by"]) if row["created_by"] else "—"
    made_at = _time(row["created_at"])
    target = _e(row["target_url"])
    copy_btn = _copy_button("short-url")
    full_url = _e(_short_url(base, row["code"]))
    warning = _base_warning(trustworthy)
    verdict = _verdict(clicks, members)
    last = _time(summary.get("last_click_at"))
    # 詳情頁列的是顧客行為明細（誰、什麼時候、用什麼裝置），
    # 所以走 _private_page：不進任何快取，也不留在共用的中間層。
    return _private_page("短網址明細", f"""
<div class="card"><h2>{code} <span class="muted">{label}</span></h2>
<p><a href="/admin/short-links?tenant_id={tenant.id}">回短網址清單</a></p>
<p>完整網址：<code id="short-url">{full_url}</code> {copy_btn}</p>
<p class="muted">目標：{target}<br>建立：{maker}／{made_at}{state}{expires}</p>
{warning}</div>
<div class="card"><h2>成效</h2><p>{verdict}</p>
<p class="muted">最後一次點擊：{last}</p></div>
<div class="card"><h2>點擊明細（最多 {_CLICK_LIMIT} 筆）</h2>{table}</div>""")
