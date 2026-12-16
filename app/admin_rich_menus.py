"""圖文選單後台：把顧客最常按的那塊按鈕區交到使用者手上。

`app/rich_menus.py` 有了資料層與 LINE 呼叫，但那一層只有 Python 叫得動。
只能用 Python 呼叫函式的功能，對使用者而言等於不存在——資料表建好了、
API 接好了，而永遠不會有第一個選單被建出來（同 `app/admin_forms.py` 的理由）。

## 這一頁與其他後台頁最大的不同：這裡有一顆真的會改變顧客畫面的按鈕

群發後台與旅程後台都刻意沒有送出鈕，因為送出去收不回來。圖文選單的
「設為預設」比那個更即時——它不是排隊等排程，是**按下去的那一秒**
這個官方帳號的每一位顧客，下一次打開聊天室看到的就是新的那一塊。
而且不可逆：LINE 沒有「還原上一個預設」，舊的在同一秒就被換下來了。

所以這顆按鈕不能只靠一個 JS confirm——那東西關掉 JavaScript 就沒了，
而且它擋不住重新整理送出的表單。這裡用兩層：

    畫面上   一句寫清楚後果的話 ＋ 一個必須自己勾的核取方塊 ＋ JS confirm
    伺服器端 沒有收到那個勾選就直接退回（`_wants_confirm`）

第二層才是真的鎖。第一層只是讓人在按之前先讀到那句話。

反過來說，其他動作刻意**不**加確認：建立一個選單不會有任何顧客看到它
（沒有底圖、也不是預設），上傳圖片只是換掉一張沒人看得到的圖。
每個動作都問一次的話，人會學會閉著眼睛按 Enter，而那時候真正該問的
那一次也就問不到了。

## 為什麼刪除也要確認，但理由跟設為預設不同

刪除的不可逆性在 LINE 那邊：選單刪了就沒了，要復原得重建＋重傳圖＋重設預設。
但它不會改變任何顧客當下看到的畫面（使用中的那一個根本刪不掉，
`rich_menus.delete_menu` 會擋），所以確認的措辭是「這個做完要重來一次」，
而不是「所有人現在就會看到」。兩句話的急迫程度不同，寫成一樣會鈍化警告。

## 版面

沿用 `admin._page` 與既有 CSS class（card / stats / pill / empty / actions /
table / muted / danger），不自己發明一套：後台是同一個系統，使用者不該在
換頁時覺得自己換了一個產品。

獨立成一個 router 而不是塞進 `admin.py`：那個檔已經好幾千行、而且是多寫者熱檔。
掛載由 `app/main.py` 決定，導覽列連結由 `admin.py` 那一側加——兩者都不在本檔。
"""
from __future__ import annotations

import html
import json
import logging
from urllib.parse import quote

from fastapi import APIRouter, Cookie, File, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse

from . import rich_menus
from .admin import (_allowed, _authed, _forbidden, _login_page, _page,
                    _private_page, _tw_time, actor_from_token, no_brand_empty_state)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/rich-menus")

# 建立表單上最多列幾組按鈕欄位。與 rich_menus._LAYOUTS 的最大值一致——
# 畫面上給七格而程式只排得出六格的話，第七格填了會得到一句「排不出來」，
# 而使用者完全不知道自己哪裡錯了。
MAX_BUTTONS = 6

# 歷史一次列幾筆。這是「誰在什麼時候換上去的」的答案，不是稽核總表，
# 所以只要看得到最近這一段就夠了。
HISTORY_LIMIT = 30

# 事件 →（人看得懂的字, CSS class）。顏色是語意不是裝飾：
# set_default 是唯一一個顧客當下就看得到的動作，所以只有它是警示色。
EVENT_LABELS = {
    "created": ("建立", "pill idle"),
    "image_uploaded": ("上傳底圖", "pill"),
    "set_default": ("換上去了（顧客看得到）", "pill warn"),
    "unset_default": ("被換下來", "pill idle"),
    "deleted": ("刪除", "pill idle"),
}

# 一句話說完「這件事沒有結果」的意思。三個動作共用同一句，
# 因為使用者要做的事都一樣：去 LINE 看一眼，然後把同一個動作再做一次。
STUCK_HINT = ("這是一次「我們對 LINE 做了什麼，但不知道成功了沒有」的操作"
              "（多半是那一瞬間資料庫斷線）。請到 LINE 官方後台看一眼實際狀況，"
              "然後把同一個動作再做一次——三個動作重做都是安全的，"
              "做完這個警告就會消失。")


# ------------------------------------------------------------------ 小工具

def _e(value) -> str:
    """所有進到 HTML 的東西都走這裡。

    這一頁顯示的幾乎全是使用者自己打的字（選單名稱、按鈕文字、聊天列文字），
    而按鈕文字之後會原樣出現在顧客的手機上。少 escape 一處就是一個儲存型 XSS。
    """
    return html.escape("" if value is None else str(value))


def _confirm(message: str) -> str:
    """產生一個 onsubmit 確認。

    先做 JS 字串轉義再做 HTML 轉義，順序不能反：反過來的話
    HTML 解碼還原出來的單引號會提前結束 JS 字串，變成一個注入點。

    這是畫面上的第一層，**不是**真正的鎖。真正的鎖在伺服器端的
    `_wants_confirm`——JS confirm 關掉 JavaScript 就沒了。
    """
    safe = message.replace("\\", "\\\\").replace("'", "\\'")
    return f"onsubmit=\"return confirm('{html.escape(safe, quote=True)}')\""


def _time(value) -> str:
    return _tw_time(value) if value else "—"


def _flash(notice: str, error: str) -> str:
    if error:
        return (f"<div class='card' style='border-color:var(--st-danger)'>"
                f"<b>沒有完成：</b>{_e(error)}</div>")
    if notice:
        return f"<div class='card'><b>{_e(notice)}</b></div>"
    return ""


def _home(notice: str = "", error: str = "") -> RedirectResponse:
    """做完就回清單頁，用網址帶一句話。

    303 而不是 302：POST 之後要讓瀏覽器改用 GET，否則使用者按重新整理
    會再送一次同樣的請求——在「設為預設」這個動作上，重送等於再換一次選單。
    """
    query = "?error=" + quote(error) if error else \
            "?notice=" + quote(notice) if notice else ""
    return RedirectResponse("/admin/rich-menus" + query, status_code=303)


def _to_menu(menu_id: int, notice: str = "", error: str = "") -> RedirectResponse:
    query = "?error=" + quote(error) if error else \
            "?notice=" + quote(notice) if notice else ""
    return RedirectResponse(f"/admin/rich-menus/{menu_id}{query}", status_code=303)


def _guard(token: str | None):
    """登入關卡。回 (actor, 錯誤回應)，兩者必有一個是 None。

    抽成一支的理由與 `admin_journeys._guard` 相同：這段要在每個端點各寫一次，
    而寫錯一次就是一個 IDOR。
    """
    if not _authed(token):
        return None, _login_page()
    actor = actor_from_token(token)
    if actor is None:
        return None, _forbidden()
    return actor, None


async def _guard_menu(request: Request, token: str | None, menu_id: int):
    """單一選單的共同關卡：登入 → 找得到 → 是你家品牌的。回 (actor, row) 或 (None, 回應)。

    順序是「先查再擋」但**擋在任何輸出之前**：連「這個編號存不存在」都不能
    洩漏給沒有權限的人。不存在與沒權限回一模一樣的結果，分得出來的話
    這個端點就變成「用編號掃出別家品牌有哪些選單」的工具
    （2026-09-01 稽核抓過同型 IDOR）。

    這道關卡對「設為預設」尤其重要，而且它的後果與其他頁不同一級：
    別的頁被越權讀到的是資料，這一頁被越權按下去，改變的是
    **另一個品牌所有顧客手機上的畫面**，而那個品牌的人不會收到任何通知。
    """
    actor, denied = _guard(token)
    if actor is None:
        return None, denied
    menu = await rich_menus.load_menu(request.app.state.pool, menu_id)
    if menu is None or not _allowed(actor, menu["tenant_id"]):
        return None, _forbidden()
    return actor, menu


async def _form_value(request: Request) -> dict:
    form = await request.form()
    return {key: str(form.get(key) or "").strip() for key in form.keys()}


def _wants_confirm(values: dict) -> bool:
    """伺服器端的二次確認。畫面上的核取方塊沒勾就不算數。

    為什麼要在伺服器再看一次，而不是相信 JS confirm：
    表單是誰都能自己發的，而 confirm 只存在於瀏覽器裡。少了這一句，
    「二次確認」實際上只擋得住不小心點到的人，擋不住一個重新整理，
    也擋不住把整頁存下來改一改再送出的人。
    """
    return values.get("confirm") == "yes"


# ------------------------------------------------------------------ 清單頁

def _event_label(event: str, stage: str) -> tuple[str, str]:
    """事件標籤要把「下場」講出來，不能只講「做了什麼」。

    `rich_menus` 在呼叫 LINE 之前就先寫下意圖那一列，所以歷史表上會出現
    還沒有結果、或者根本沒有成功的紀錄。全部照事件名稱顯示的話，
    一次失敗的「設為預設」在畫面上會長得跟成功的一模一樣——
    而這一頁存在的理由正是回答「當時顧客看到的是哪一個」。
    """
    text, css = EVENT_LABELS.get(event, (event, "pill"))
    if stage == rich_menus.PENDING:
        return f"{text}：結果不明", "pill warn"
    if stage == rich_menus.FAILED:
        return f"{text}：沒有成功", "pill idle"
    return text, css


def _stuck_card(stuck: list[dict]) -> str:
    """把「不知道結果」的操作放在最上面，用紅框。

    這張卡片是整個半成功處理的出口。少了它，`rich_menu_events` 裡那些
    pending 只是資料庫裡沒有人看的一列——而「後台顯示的東西看起來正常、
    其實是錯的」正是我們要消滅的那個狀態。
    """
    if not stuck:
        return ""
    rows = "".join(
        f"<tr><td><a href='/admin/rich-menus/{s['rich_menu_id']}'>"
        f"<b>{_e(s['name'])}</b></a>"
        f"<div class='muted'>代號 {_e(s['slug'])}·"
        f"LINE 編號 <code>{_e(s['line_rich_menu_id'])}</code></div></td>"
        f"<td>{_e(EVENT_LABELS.get(s['event'], (s['event'], ''))[0])}</td>"
        f"<td class='muted'>{_e(s['actor'] or '（系統）')}·{_time(s['occurred_at'])}</td>"
        f"</tr>" for s in stuck)
    return (f"<div class='card' style='border-color:var(--st-danger)'>"
            f"<h2>有 {len(stuck)} 個操作沒有結果</h2>"
            f"<p class='muted'>{STUCK_HINT}<br>"
            f"<b>在這個警告消失之前，下面清單上的狀態不一定是真的。</b>"
            f"尤其是「使用中」那一格——顧客手上可能已經是另一個選單了。</p>"
            f"<table><tr><th>選單</th><th>做到一半的動作</th><th>誰·什麼時候</th></tr>"
            f"{rows}</table></div>")


def _menu_row(menu: dict, stuck_ids: frozenset = frozenset()) -> str:
    if menu["id"] in stuck_ids:
        # 這一列的狀態欄是最容易騙人的地方，所以警告直接蓋在它上面，
        # 而不是只放在頁首——會照著這一格做決定的人，眼睛在這裡。
        return (f"<tr><td><a href='/admin/rich-menus/{menu['id']}'>"
                f"<b>{_e(menu['name'])}</b></a>"
                f"<div class='muted'>代號 {_e(menu['slug'])}</div></td>"
                f"<td><span class='pill warn'>狀態不確定：有操作沒有結果</span></td>"
                f"<td class='muted'>下面那一欄的顯示不一定是真的，"
                f"請看頁首那張紅框卡片</td></tr>")
    if menu["is_default"]:
        state = "<span class='pill warn'>使用中（顧客現在看到的就是它）</span>"
    elif menu["image_uploaded_at"] is None:
        state = "<span class='pill idle'>還缺底圖，不能上線</span>"
    else:
        state = "<span class='pill'>備而不用</span>"
    size = rich_menus.SIZES.get(menu["size_key"])
    return (f"<tr><td><a href='/admin/rich-menus/{menu['id']}'>"
            f"<b>{_e(menu['name'])}</b></a>"
            f"<div class='muted'>代號 {_e(menu['slug'])}"
            f"·聊天列「{_e(menu['chat_bar_text'])}」</div></td>"
            f"<td>{state}</td>"
            f"<td class='muted'>{_e(size.label if size else menu['size_key'])}<br>"
            f"{_e(menu['created_by'] or '—')}·{_time(menu['created_at'])}</td></tr>")


@router.get("", response_class=HTMLResponse)
async def menu_list(request: Request, csbot_admin: str | None = Cookie(default=None),
                    notice: str = Query(default=""), error: str = Query(default="")):
    """每個品牌、每個官方帳號各有哪些選單，以及現在掛著的是哪一個。

    刻意**以官方帳號分組**而不是只以品牌分組：圖文選單是一個官方帳號一份的，
    而一個品牌可以有很多個（sql/026-multi-oa.sql）。混在一起列的話，
    畫面上會出現兩個「使用中」，而看的人會以為其中一個是錯的。
    """
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return denied

    tenants = [t for t in request.app.state.tenants.all() if _allowed(actor, t.id)]
    if not tenants:
        return _page("圖文選單", """<div class="card">""" + no_brand_empty_state(
            actor, "圖文選單掛在 LINE 官方帳號底下，而帳號屬於品牌，沒有品牌就沒有選單可以看。") + "</div>")

    pool = request.app.state.pool
    tenant_ids = [t.id for t in tenants]
    menus = await rich_menus.list_menus(pool, tenant_ids)
    # 「有沒有做到一半的操作」要在畫面的最前面問，因為它會推翻底下每一格狀態。
    stuck = await rich_menus.unresolved(pool, tenant_ids)
    stuck_ids = frozenset(s["rich_menu_id"] for s in stuck)

    blocks = []
    for tenant in tenants:
        accounts = await rich_menus.accounts_for(pool, tenant.id)
        mine = [m for m in menus if m["tenant_id"] == tenant.id]
        if not accounts:
            blocks.append(
                f"<div class='card'><h2>{_e(tenant.name)}"
                f"<span class='muted'> {_e(tenant.slug)}</span></h2>"
                "<div class='empty'><b>這個品牌還沒有接上 LINE 官方帳號</b>"
                "<span>圖文選單是掛在官方帳號上的，所以要先把 LINE 通道接起來——"
                "到 <a href='/admin/tenants'>品牌管理</a> 填官方帳號的憑證。"
                "接好之後這裡就會出現建立選單的表單。</span></div></div>")
            continue
        sections = []
        for account in accounts:
            rows = "".join(_menu_row(m, stuck_ids) for m in mine
                           if m["channel_account_id"] == account["id"])
            if not rows:
                rows = ("<tr><td colspan=3><div class='empty'>"
                        "<b>這個官方帳號還沒有任何圖文選單</b>"
                        "<span>顧客打開聊天室時，下方就是一片空白。"
                        "用下面的表單建一個——建立不會影響任何顧客，"
                        "因為新的選單既沒有底圖也不是預設。</span></div></td></tr>")
            token_state = ("<span class='pill ok'>token 已設定</span>"
                           if account["has_token"] else
                           "<span class='pill warn'>還沒填 access token，"
                           "現在按什麼都會失敗</span>")
            sections.append(
                f"<h3>{_e(account['label'] or f'官方帳號 #{account['id']}')} "
                f"{token_state}</h3>"
                f"<table><tr><th>選單</th><th>狀態</th><th>版型 / 建立</th></tr>"
                f"{rows}</table>"
                f"{_create_form(tenant.id, account)}")
        blocks.append(
            f"<div class='card'><h2>{_e(tenant.name)}"
            f"<span class='muted'> {_e(tenant.slug)}</span></h2>"
            + "".join(sections) + "</div>")

    live = sum(1 for m in menus if m["is_default"])
    head = f"""<div class="stats">
<div class="stat"><b>{live}</b><span>正在使用中的選單</span></div>
<div class="stat"><b>{len(menus)}</b><span>建立過的選單</span></div>
<div class="stat"><b>{sum(1 for m in menus if m['image_uploaded_at'] is None)}</b>
<span>還缺底圖</span></div></div>
<div class="card"><h2>圖文選單</h2>
<p class="muted">圖文選單是顧客打開聊天室就看到的那塊按鈕區。它是唯一一條
<b>顧客自己走過來</b>的路——群發與旅程都要花錢也會打擾人，而選單不會。<br>
每一顆按鈕按下去走的是 postback：顧客的對話裡不會多出一句他沒說過的話，
我們的回應不計費，而且系統會把「他按了哪一顆」記成興趣訊號，
之後分眾就能直接用（例如「點過優惠按鈕的人」）。<br>
一個官方帳號同時只有一個選單在線上。換上新的那一秒，舊的就被換下來了。</p></div>"""
    return _page("圖文選單",
                 _flash(notice, error) + _stuck_card(stuck) + head + "".join(blocks))


def _create_form(tenant_id: int, account: dict) -> str:
    """建立表單。按鈕欄位一次給滿 6 組，填幾組就是幾顆。

    為什麼不做「按一下新增一列」的動態表單：那需要 JavaScript，而這一頁
    其餘部分沒有 JS 也能完整操作。一個功能只在 JS 正常時才能用，
    壞掉的時候看起來就是「按鈕沒反應」，而那種故障沒有人查得出來。
    六組欄位擺著的成本只是版面長一點。
    """
    sizes = "".join(
        f"<option value='{_e(key)}'{' selected' if key == rich_menus.DEFAULT_SIZE else ''}>"
        f"{_e(size.label)}</option>"
        for key, size in rich_menus.SIZES.items())
    buttons = "".join(
        f"<div class='actions'>"
        f"<input name='label{i}' maxlength='{rich_menus.MAX_LABEL}' "
        f"placeholder='第 {i + 1} 顆的名稱（例：查訂單）'>"
        f"<input name='action{i}' maxlength='40' "
        f"placeholder='代號（例：order）'></div>"
        for i in range(MAX_BUTTONS))
    return f"""<details><summary>建一個新的圖文選單</summary>
<form method="post" action="/admin/rich-menus/create">
<input type="hidden" name="tenant_id" value="{tenant_id}">
<input type="hidden" name="channel_account_id" value="{account['id']}">
<label><span>選單名稱（只有後台看得到）</span>
<input name="name" required maxlength="100" placeholder="例：秋季主選單"></label>
<label><span>代號（英文小寫，建立後不能改）</span>
<input name="slug" required maxlength="40" placeholder="autumn-main"></label>
<label><span>聊天列文字（選單收起來時顧客看到的字，最多 14 個字）</span>
<input name="chat_bar_text" required maxlength="14" placeholder="開啟選單"></label>
<label><span>版型</span><select name="size_key">{sizes}</select></label>
<p class="muted">按鈕：填幾組就是幾顆，可以是 1、2、3、4 或 6 顆
（那幾個數字剛好排得成整齊的格子）。<b>代號</b>是顧客按下去之後我們記下來的東西，
用小寫英文，例如 order、coupon、faq——之後分眾條件「點過 coupon 的人」
就是靠這個字對上的，所以取一個半年後還看得懂的名字。</p>
{buttons}
<p class="muted">建立之後選單還不會有任何顧客看到：它沒有底圖，也不是預設。
下一步是上傳底圖，再決定要不要換上去。</p>
<button>建立（不會有顧客看到）</button></form></details>"""


# ------------------------------------------------------------------ 建立

@router.post("/create")
async def create_menu(request: Request, csbot_admin: str | None = Cookie(default=None)):
    """建一個選單。這一步對顧客完全沒有影響——沒有底圖、也不是預設。

    tenant_id 與 channel_account_id 都是從表單欄位送上來的**外部輸入**，
    兩個都要驗：前者是品牌牆，後者決定這個選單會掛在哪個官方帳號上。
    後者驗在 `rich_menus.account_token` 裡（帳號不屬於這個品牌就拿不到 token），
    所以這裡只要把品牌擋好，越權就進不去了。
    """
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return denied

    values = await _form_value(request)
    raw_tenant = values.get("tenant_id", "")
    if not raw_tenant.isdigit() or not _allowed(actor, int(raw_tenant)):
        # 沒選品牌與選了別家品牌回同一句話，否則這支端點就是品牌探測器。
        return _home(error="你的帳號沒有這個品牌的權限。")
    tenant_id = int(raw_tenant)
    raw_account = values.get("channel_account_id", "")
    account_id = int(raw_account) if raw_account.isdigit() else 0

    buttons = []
    for i in range(MAX_BUTTONS):
        label = values.get(f"label{i}", "")
        action = values.get(f"action{i}", "")
        if not label and not action:
            continue            # 整組空白＝這一格沒有要用
        buttons.append({"label": label, "action": action})

    pool = request.app.state.pool
    try:
        token = await rich_menus.account_token(pool, tenant_id, account_id)
        menu_id = await rich_menus.create_menu(
            pool, tenant_id=tenant_id, channel_account_id=account_id,
            slug=values.get("slug", ""), name=values.get("name", ""),
            chat_bar_text=values.get("chat_bar_text", ""),
            size_key=values.get("size_key", rich_menus.DEFAULT_SIZE),
            buttons=buttons, token=token,
            created_by=getattr(actor, "username", "") or "")
    except rich_menus.RichMenuError as exc:
        # RichMenuError 的訊息本來就是寫給人看的，直接顯示比包一層
        # 「操作失敗」有用得多（沿用 admin_journeys 對 JourneyError 的處置）。
        return _home(error=str(exc))
    except Exception:
        logger.exception("建立圖文選單失敗 tenant=%s account=%s", tenant_id, account_id)
        return _home(error="建立失敗，請看伺服器記錄。")

    logger.info("後台建立圖文選單 menu=%s tenant=%s by=%s",
                menu_id, tenant_id, actor.username)
    return _to_menu(menu_id, notice="選單建好了。它現在還沒有任何顧客看得到——"
                                    "下一步是上傳底圖。")


# ------------------------------------------------------------------ 詳情頁

# 這一段必須留在 /{menu_id} 之前。FastAPI 按註冊順序比對，而 {menu_id}
# 宣告成 int，所以 reconcile 這個字會先撞上它、轉型失敗直接回 422，
# 不會往下找到這一支。這不是理論：第一版掛在後面時，路由列表看起來完全
# 正常（兩條都在），實測那一頁卻打不開。
@router.get("/reconcile", response_class=HTMLResponse)
async def reconcile(request: Request,
                    csbot_admin: str | None = Cookie(default=None)):
    """把我方紀錄與 LINE 實況並排。

    每個官方帳號各打一趟 LINE API。其中一個帳號失敗不影響其他帳號——
    對帳頁的價值就在於「看得出哪裡不對」，而如果一個帳號連不上就整頁空白，
    那它自己就變成了另一個看不出問題的畫面。
    """
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return denied

    tenants = [t for t in request.app.state.tenants.all() if _allowed(actor, t.id)]
    if not tenants:
        return _page("選單對帳", """<div class="card">""" + no_brand_empty_state(
            actor, "對帳是逐品牌比對我方紀錄與 LINE 實況，沒有品牌就沒有東西可比。") + "</div>")

    pool = request.app.state.pool
    ours = await rich_menus.list_menus(pool, [t.id for t in tenants])

    blocks = []
    for tenant in tenants:
        accounts = await rich_menus.accounts_for(pool, tenant.id)
        for account in accounts:
            mine = [m for m in ours
                    if m["tenant_id"] == tenant.id
                    and m["channel_account_id"] == account["channel_account_id"]]
            label = f"{_e(tenant.name)}／{_e(account.get('label') or '預設帳號')}"

            if not account.get("has_token"):
                blocks.append(
                    f"<div class='card'><h2>{label}</h2><div class='empty'>"
                    f"<b>這個帳號還沒有設定憑證</b>"
                    f"<span>沒有存取權杖就問不到 LINE 那邊有什麼。"
                    f"到<a href='/admin/tenants'>品牌管理</a>補上之後再回來對帳。</span>"
                    f"</div></div>")
                continue

            try:
                token = await rich_menus.account_token(
                    pool, tenant.id, account["channel_account_id"])
                theirs = await rich_menus.line_menus(token)
            except Exception as exc:
                # 問不到就明說問不到，不要顯示一張「沒有差異」的空表——
                # 那正是這一頁要消滅的那種畫面。
                logger.warning("對帳時問不到 LINE 選單 tenant=%s account=%s",
                               tenant.id, account["channel_account_id"], exc_info=True)
                blocks.append(
                    f"<div class='card' style='border-color:var(--st-danger)'>"
                    f"<h2>{label}</h2><p><b>問不到 LINE 那邊的清單。</b>"
                    f"我方紀錄有 {len(mine)} 個選單，但這一次無法確認 LINE 的實況，"
                    f"所以<b>不知道</b>兩邊一不一致。<br>"
                    f"<span class='muted'>{_e(type(exc).__name__)}：稍後再試一次；"
                    f"持續失敗請檢查這個帳號的存取權杖是否過期。</span></p></div>")
                continue

            rows = _diff_menus(mine, theirs)
            mismatched = [r for r in rows if r["state"] != _MATCHED]
            if not rows:
                body = ("<div class='empty'><b>兩邊都沒有選單</b>"
                        "<span>這個帳號還沒有建立過圖文選單。</span></div>")
            else:
                body = ("<table><tr><th>LINE 選單編號</th><th>比對結果</th>"
                        "<th>我們的紀錄</th><th>LINE 上的名稱</th></tr>"
                        + "".join(_diff_row(r) for r in rows) + "</table>")
            headline = (f"<span class='pill warn'>{len(mismatched)} 處對不上</span>"
                        if mismatched else "<span class='pill ok'>完全一致</span>")
            blocks.append(f"<div class='card'><h2>{label}</h2>"
                          f"<div class='actions'>{headline}</div>{body}</div>")

    intro = """<div class="card"><h2>選單對帳</h2>
<p class="muted">清單頁顯示的是<b>我們自己的紀錄</b>，因為拉 LINE 實況的那一趟會失敗，
而失敗時清單頁仍然要看得到東西。代價是兩邊會漂移而看不出來——有人從 LINE 官方後台
動過、某次刪除只成功一半、或某個操作其實成功了只是沒記到。<br>
這一頁把兩邊並排，對不上的地方才看得出來。每個官方帳號各問 LINE 一次，所以會慢一點。</p></div>"""
    return _page("選單對帳", intro + "".join(blocks))


@router.get("/{menu_id}", response_class=HTMLResponse)
async def menu_detail(menu_id: int, request: Request,
                      csbot_admin: str | None = Cookie(default=None),
                      notice: str = Query(default=""), error: str = Query(default="")):
    """一個選單的全部：按鈕、底圖狀態、以及「誰在什麼時候換上去的」。

    最後那張歷史表是這一頁存在的主要理由。LINE 那邊查不到這件事——
    它只回「現在有哪些選單」，不回「上禮拜三顧客看到的是哪一個」。
    """
    actor, menu = await _guard_menu(request, csbot_admin, menu_id)
    if actor is None:
        return menu

    pool = request.app.state.pool
    events = await rich_menus.history(pool, menu_id, HISTORY_LIMIT)
    size = rich_menus.SIZES.get(menu["size_key"])
    # asyncpg 沒註冊 JSONB codec 時回字串、有註冊時回 Python 物件，兩種都要吃
    # （同 admin_forms._json_value 的理由）：以字串形態流進來的話，
    # 底下那個 for 迴圈會變成逐字元跑，畫面上長出幾百列亂碼。
    areas = menu["areas"]
    if isinstance(areas, (str, bytes)):
        try:
            areas = json.loads(areas)
        except ValueError:
            areas = []

    button_rows = "".join(
        f"<tr><td>{i + 1}</td>"
        f"<td>{_e((a.get('action') or {}).get('label'))}</td>"
        f"<td><code>{_e((a.get('action') or {}).get('data'))}</code></td>"
        f"<td class='muted'>{_e((a.get('action') or {}).get('type'))}</td></tr>"
        for i, a in enumerate(areas or [])) or (
        "<tr><td colspan=4 class='muted'>這個選單沒有按鈕。</td></tr>")

    labelled = [(ev, _event_label(ev["event"], rich_menus.stage_of(ev["detail"])))
                for ev in events]
    history_rows = "".join(
        f"<tr><td><span class='{css}'>{_e(text)}</span></td>"
        f"<td>{_e(ev['actor'] or '（系統）')}</td>"
        f"<td>{_time(ev['occurred_at'])}</td></tr>"
        for ev, (text, css) in labelled) or (
        "<tr><td colspan=3 class='muted'>還沒有任何紀錄。</td></tr>")

    # 這個選單身上有沒有沒收尾的操作。用剛才那份歷史算，不再問一次資料庫：
    # 同一頁上兩個來源會分岔，而分岔的那一次剛好就是出事的那一次。
    stuck_here = [ev for ev in events
                  if rich_menus.stage_of(ev["detail"]) == rich_menus.PENDING]
    stuck_block = "" if not stuck_here else (
        f"<div class='card' style='border-color:var(--st-danger)'>"
        f"<h2>這個選單有 {len(stuck_here)} 個操作沒有結果</h2>"
        f"<p class='muted'>{STUCK_HINT}<br>"
        f"<b>所以這一頁顯示的狀態不一定是真的</b>——"
        f"它說的是我們資料庫裡的樣子，而 LINE 那邊可能已經不一樣了。</p></div>")

    if menu["deleted_at"] is not None:
        state = (f"<span class='pill idle'>已刪除</span>"
                 f"<div class='muted'>{_time(menu['deleted_at'])}</div>")
    elif menu["is_default"]:
        state = "<span class='pill warn'>使用中：顧客現在看到的就是它</span>"
    elif menu["image_uploaded_at"] is None:
        state = "<span class='pill idle'>還缺底圖，不能上線</span>"
    else:
        state = "<span class='pill'>備而不用</span>"

    head = f"""<div class="card"><h2>{_e(menu['name'])} {state}</h2>
<p class="muted">代號 {_e(menu['slug'])}·聊天列文字「{_e(menu['chat_bar_text'])}」·
{_e(size.label if size else menu['size_key'])}<br>
LINE 編號 <code>{_e(menu['line_rich_menu_id'])}</code>·
建立者 {_e(menu['created_by'] or '—')}·建立於 {_time(menu['created_at'])}</p>
<div class="actions"><a href="/admin/rich-menus">回選單清單</a></div></div>"""

    button_card = f"""<div class="card"><h2>按鈕</h2>
<p class="muted">每一顆按鈕送的是 <b>postback</b>，不是幫顧客說一句話——
顧客的對話紀錄裡不會多出他沒說過的內容，而我們的回應不計費。<br>
下面那串 data 就是他按下去時我們會收到的東西：
<code>action</code> 是哪一顆（也是分眾條件會用的那個字）、
<code>menu</code> 是哪一個選單、<code>i</code> 是第幾格。
同一顆按鈕出現在春季版與秋季版時，靠 <code>menu</code> 才分得出他是在哪一版按的。</p>
<table><tr><th>#</th><th>名稱</th><th>按下去我們收到什麼</th><th>型別</th></tr>
{button_rows}</table></div>"""

    if menu["image_uploaded_at"]:
        current_image = (
            f"目前的底圖：{_e(menu['image_format'] or '')}、"
            f"{(menu['image_bytes'] or 0) // 1000} KB，"
            f"上傳於 {_time(menu['image_uploaded_at'])}")
    else:
        current_image = "<b>還沒有上傳底圖。</b>"

    image_card = f"""<div class="card"><h2>底圖</h2>
<p class="muted">整塊選單就是這一張圖，按鈕只是疊在上面的透明格子。
所以圖的尺寸必須<b>正好</b>是 {_e(f'{menu["width"]}×{menu["height"]}')}——
差幾個像素，顧客按到的就是隔壁那一格。<br>
格式只收 JPEG 或 PNG，檔案不能超過
{rich_menus.IMAGE_MAX_BYTES // 1000} KB。不合規格的圖我們會在送出去之前就擋下來，
並且告訴你差在哪裡（LINE 自己回的錯誤訊息不會說）。</p>
<p>{current_image}</p>
<form method="post" action="/admin/rich-menus/{menu_id}/image"
      enctype="multipart/form-data">
<input type="file" name="image" accept="image/png,image/jpeg" required>
<button>上傳底圖（顧客看不到，換圖不會影響現在掛著的選單）</button></form></div>"""

    # 這張表原本算出來卻沒有被放進頁面裡（history_rows 拼好之後就被丟掉了），
    # 而它是這一頁 docstring 說的「主要理由」——LINE 那邊查不到
    # 「上禮拜三顧客看到的是哪一個」，只有這裡查得到。
    # 順帶：意圖那一列的下場（結果不明／沒有成功）也只有在這裡看得到。
    history_card = f"""<div class="card"><h2>這個選單身上發生過的事</h2>
<p class="muted">LINE 只回得出「現在有哪些選單」，回不出「誰在什麼時候換上去的」。
那句話只有這裡答得出來，所以刪掉的選單我們也留著紀錄。<br>
標成「結果不明」的那幾列，是我們對 LINE 做了、但沒有記到結果的操作。</p>
<table><tr><th>發生了什麼</th><th>誰</th><th>什麼時候</th></tr>
{history_rows}</table></div>"""

    return _private_page(f"圖文選單：{menu['name']}",
                         _flash(notice, error) + stuck_block + head + button_card
                         + image_card + history_card + _danger_card(menu))


def _danger_card(menu: dict) -> str:
    """「設為預設」與「刪除」放在同一張卡片，並且與其他操作分開。

    分開放不是版面偏好：這一頁其他每一個動作都可以放心亂按，
    而這兩個不行。混在一起的話，人會用同一種手感對待它們。
    """
    if menu["deleted_at"] is not None:
        return ("<div class='card'><h2>這個選單已經刪除</h2>"
                "<p class='muted'>紀錄留著，是為了回答「上禮拜顧客看到的是哪一個」。"
                "LINE 那邊的選單已經不存在了。</p></div>")

    if menu["is_default"]:
        default_block = """<p class="muted"><b>這個選單現在就掛在顧客的聊天室裡。</b>
要換掉它，請到另一個選單的頁面按「設為預設」——換上新的那一秒，這一個就被換下來了。
LINE 沒有「還原上一個」，所以舊的要留著才回得去。</p>"""
    elif menu["image_uploaded_at"] is None:
        default_block = """<p class="muted">還沒有底圖，所以不能上線。
先上傳一張底圖，這裡才會出現「設為預設」的按鈕。</p>"""
    else:
        ask = _confirm(
            f"確定把「{menu['name']}」換上去？按下確定之後，這個官方帳號的"
            "每一位顧客下一次打開聊天室，看到的就是這個選單。舊的會在同一秒被換下來，"
            "而且沒有還原鍵。")
        default_block = f"""<p class="muted"><b>按下去之後，這個官方帳號的所有顧客
下一次打開聊天室，看到的就是這個選單。</b>不是排程、不是等一下，是當下。
舊的那一個會在同一秒被換下來，LINE 沒有「還原上一個預設」——
要換回去只能把舊的再設一次，前提是它還沒被刪掉。</p>
<form method="post" action="/admin/rich-menus/{menu['id']}/default" {ask}>
<label><input type="checkbox" name="confirm" value="yes" required>
我知道這會立刻改變所有顧客看到的畫面</label>
<button class="danger">設為預設（所有顧客立刻看得到）</button></form>"""

    delete_ask = _confirm(
        f"確定從 LINE 刪掉「{menu['name']}」？刪掉之後要復原，"
        "得重建、重傳底圖、重設一次預設。")
    delete_block = f"""<form method="post" action="/admin/rich-menus/{menu['id']}/delete"
      {delete_ask}>
<label><input type="checkbox" name="confirm" value="yes" required>
我知道刪掉之後要重建、重傳圖、重設一次</label>
<button class="ghost">從 LINE 刪掉</button></form>"""

    return f"""<div class="card" style="border-color:var(--st-danger)">
<h2>會影響顧客的操作</h2>{default_block}
<hr><p class="muted">刪除不會改變任何顧客當下看到的畫面——使用中的那一個刪不掉。
但它在 LINE 那邊是不可逆的：復原＝重建＋重傳底圖＋重設預設。</p>
{delete_block}</div>"""


# ------------------------------------------------------------------ 上傳底圖

@router.post("/{menu_id}/image")
async def upload_image(menu_id: int, request: Request,
                       image: UploadFile = File(...),
                       csbot_admin: str | None = Cookie(default=None)):
    """上傳底圖。規格檢查在 `rich_menus.check_image`，一趟 API 之前就跑完。

    這裡只多做一件事：**限制讀進記憶體的位元組數**。
    `await image.read()` 不帶參數會把整個檔案讀進來，而上傳的大小是對方決定的——
    一個 2 GB 的檔案可以在規格檢查有機會說話之前就把這台機器吃掉。
    多讀一個位元組是為了分辨「剛好等於上限」與「超過上限」。
    """
    actor, menu = await _guard_menu(request, csbot_admin, menu_id)
    if actor is None:
        return menu

    data = await image.read(rich_menus.IMAGE_MAX_BYTES + 1)
    if len(data) > rich_menus.IMAGE_MAX_BYTES:
        return _to_menu(menu_id, error=(
            f"這個檔案超過 {rich_menus.IMAGE_MAX_BYTES // 1000} KB，"
            "LINE 不會收。圖文選單多半是色塊與文字，存成 PNG-8 或把 JPEG 品質"
            "調到 80 左右通常會少一半以上，而顧客看不出差別。"))

    pool = request.app.state.pool
    try:
        token = await rich_menus.account_token(
            pool, menu["tenant_id"], menu["channel_account_id"])
        facts = await rich_menus.upload_image(
            pool, menu_id, data, tenant_id=menu["tenant_id"], token=token,
            actor=getattr(actor, "username", "") or "")
    except rich_menus.RichMenuError as exc:
        return _to_menu(menu_id, error=str(exc))
    except Exception:
        logger.exception("上傳圖文選單底圖失敗 menu=%s", menu_id)
        return _to_menu(menu_id, error="上傳失敗，請看伺服器記錄。")

    logger.info("後台上傳圖文選單底圖 menu=%s by=%s", menu_id, actor.username)
    return _to_menu(menu_id, notice=(
        f"底圖上傳好了（{facts['format']}、{facts['width']}×{facts['height']}）。"
        "顧客還看不到——這個選單要被設為預設才會出現在他們的聊天室裡。"))


# --------------------------------------------------------------- 設為預設

@router.post("/{menu_id}/default")
async def set_default(menu_id: int, request: Request,
                      csbot_admin: str | None = Cookie(default=None)):
    """把這個選單換上去。**這是整個後台唯一一個會立刻改變顧客畫面的動作。**

    三道關卡，順序是刻意的：

        1. `_guard_menu`  登入 ＋ 這個選單是你家品牌的。
           越權按下去改變的是另一個品牌所有顧客的畫面，而他們不會收到通知——
           所以這一道在最前面，連「這個編號存不存在」都不回答。
        2. `_wants_confirm`  伺服器端的二次確認。JS confirm 擋不住重送。
        3. `rich_menus.set_default`  再檢查一次有沒有底圖，然後才呼叫 LINE。
    """
    actor, menu = await _guard_menu(request, csbot_admin, menu_id)
    if actor is None:
        return menu

    values = await _form_value(request)
    if not _wants_confirm(values):
        return _to_menu(menu_id, error=(
            "沒有換。這個動作會立刻改變所有顧客看到的畫面，"
            "所以要先勾選那個確認方塊。"))

    pool = request.app.state.pool
    try:
        token = await rich_menus.account_token(
            pool, menu["tenant_id"], menu["channel_account_id"])
        result = await rich_menus.set_default(
            pool, menu_id, tenant_id=menu["tenant_id"], token=token,
            actor=getattr(actor, "username", "") or "")
    except rich_menus.RichMenuError as exc:
        return _to_menu(menu_id, error=str(exc))
    except Exception:
        logger.exception("設定預設圖文選單失敗 menu=%s", menu_id)
        return _to_menu(menu_id, error="設定失敗，請看伺服器記錄。")

    logger.warning("後台換上圖文選單 menu=%s tenant=%s by=%s（所有顧客立即生效）",
                   menu_id, menu["tenant_id"], actor.username)
    if not result["changed"]:
        return _to_menu(menu_id, notice="這個選單本來就是使用中的，沒有任何改變。")
    replaced = result["replaced"]
    return _to_menu(menu_id, notice=(
        f"已經換上「{menu['name']}」。"
        + (f"被換下來的是「{replaced['name']}」，它還留著，需要時可以再設回去。"
           if replaced else "這是這個官方帳號的第一個選單。")))


# ------------------------------------------------------------------ 刪除

@router.post("/{menu_id}/delete")
async def delete_menu(menu_id: int, request: Request,
                      csbot_admin: str | None = Cookie(default=None)):
    """從 LINE 刪掉。使用中的那一個刪不掉（擋在 `rich_menus.delete_menu`）。

    我們這邊的紀錄留著並標上刪除時間，不是真的刪一列——那一列是
    「上禮拜三顧客看到的是哪一個」唯一答得出來的地方。
    """
    actor, menu = await _guard_menu(request, csbot_admin, menu_id)
    if actor is None:
        return menu

    values = await _form_value(request)
    if not _wants_confirm(values):
        return _to_menu(menu_id, error="沒有刪。請先勾選確認方塊。")

    pool = request.app.state.pool
    try:
        token = await rich_menus.account_token(
            pool, menu["tenant_id"], menu["channel_account_id"])
        await rich_menus.delete_menu(
            pool, menu_id, tenant_id=menu["tenant_id"], token=token,
            actor=getattr(actor, "username", "") or "")
    except rich_menus.RichMenuError as exc:
        return _to_menu(menu_id, error=str(exc))
    except Exception:
        logger.exception("刪除圖文選單失敗 menu=%s", menu_id)
        return _to_menu(menu_id, error="刪除失敗，請看伺服器記錄。")

    logger.info("後台刪除圖文選單 menu=%s tenant=%s by=%s",
                menu_id, menu["tenant_id"], actor.username)
    return _home(notice=f"已經從 LINE 刪掉「{menu['name']}」。"
                        "後台留著一筆紀錄，所以「當時顧客看到的是哪一個」還查得到。")


# ------------------------------------------------------------------ 對帳
#
# 清單頁顯示的是**我方紀錄**，那是刻意的：拉 LINE 實況的那一趟會失敗，
# 而失敗時清單頁仍然要看得到東西（sql/034 檔頭第 3 點）。
#
# 但只看我方紀錄有一個盲點：兩邊會漂移。有人從 LINE 官方後台建了或刪了選單、
# 某次補償刪除失敗留下孤兒、或是某個 pending 的操作其實成功了只是沒記到——
# 這些情況下，清單頁會信心十足地顯示一個**錯的**狀態，而錯得毫無跡象。
#
# 所以對帳獨立成一頁而不是塞進清單：它需要對每個官方帳號各打一趟 LINE API，
# 慢、會失敗、而且不是每次開後台都想知道。要看的時候再看。

_MISSING_HERE = "LINE 有、我們沒有"
_MISSING_THERE = "我們有、LINE 沒有"
_MATCHED = "兩邊一致"


def _diff_menus(ours: list[dict], theirs: list[dict]) -> list[dict]:
    """把兩份清單對起來。純函式，不碰資料庫也不打網路，所以測得動。

    比對鍵是 LINE 那邊的 richMenuId：我們的 slug 與名稱在 LINE 那邊不存在，
    而 id 是唯一兩邊都認得的東西。我方紀錄裡沒有 line_rich_menu_id 的
    （建立時就失敗了）不參與比對——它從來沒有到過 LINE，不算漂移。
    """
    ours_by_id = {
        m["line_rich_menu_id"]: m for m in ours
        if m.get("line_rich_menu_id") and not m.get("deleted_at")
    }
    theirs_by_id = {
        m.get("richMenuId"): m for m in theirs if m.get("richMenuId")
    }

    rows = []
    for line_id, mine in sorted(ours_by_id.items()):
        if line_id in theirs_by_id:
            rows.append({"line_id": line_id, "state": _MATCHED,
                         "ours": mine, "theirs": theirs_by_id[line_id]})
        else:
            # 我們以為在用的選單，LINE 那邊已經不存在了。顧客現在看到的
            # 不是這一個——可能是舊的，也可能什麼都沒有。
            rows.append({"line_id": line_id, "state": _MISSING_THERE,
                         "ours": mine, "theirs": None})
    for line_id, theirs_row in sorted(theirs_by_id.items()):
        if line_id not in ours_by_id:
            # LINE 有、我們沒有：有人從官方後台建的，或我們刪除失敗留下的孤兒。
            # 孤兒會佔用 LINE 每個帳號的選單數量上限，所以不是無害的。
            rows.append({"line_id": line_id, "state": _MISSING_HERE,
                         "ours": None, "theirs": theirs_row})
    return rows


def _diff_row(row: dict) -> str:
    ours, theirs = row["ours"], row["theirs"]
    if row["state"] == _MATCHED:
        pill = "<span class='pill ok'>兩邊一致</span>"
        hint = ""
    elif row["state"] == _MISSING_THERE:
        pill = "<span class='pill warn'>我們有、LINE 沒有</span>"
        hint = ("<div class='muted'>我們的紀錄說這個選單還在，但 LINE 上找不到它。"
                "顧客現在看到的不是這一個。如果它是預設選單，要重新建立並換上去。</div>")
    else:
        pill = "<span class='pill warn'>LINE 有、我們沒有</span>"
        hint = ("<div class='muted'>可能是有人從 LINE 官方後台建的，"
                "也可能是我們某次刪除只成功了一半留下的。"
                "它會佔用這個帳號的選單數量上限，確認不需要的話請到 LINE 後台刪掉。</div>")
    return (f"<tr><td><code>{_e(row['line_id'])}</code></td>"
            f"<td>{pill}{hint}</td>"
            f"<td>{_e(ours['name']) if ours else '—'}"
            f"{'<div class=muted>預設</div>' if ours and ours.get('is_default') else ''}</td>"
            f"<td>{_e((theirs or {}).get('name') or '—')}</td></tr>")
