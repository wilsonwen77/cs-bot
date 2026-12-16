"""抽獎後台：辦一場、收報名、按下那顆不能反悔的開獎鈕。

`app/lottery.py` 已經把抽獎做完了，但它只在 Python 裡跑得動——沒有畫面的話，
「這場報了幾個人、什麼時候截止、誰中獎」全部要請人代查資料庫。
資料存了卻沒人看得到，跟沒存的差別只在硬碟用量（同 `app/admin_journeys.py`）。

## 這一頁最重要的兩件事

**一、沒有「通知中獎者」按鈕。**

規矩與旅程後台（`app/admin_journeys.py`）同一條：主動推播在這個專案裡只有
一條路——`app/broadcast_sender.send_campaign`，帶著人指定的 allow_list。
理由見那個檔案的開頭（每月 200 則不可加購、被打擾到封鎖不可逆、
團隊 保留第一則真實推播的收件人由他指定）。

抽獎比旅程更容易破這條規矩，因為「中獎名單就在畫面上，旁邊放顆通知鈕」
看起來太自然了——而那顆鈕會在某次「趕著發中獎通知」的下午被按下去。
所以這個檔案連 import 都沒有碰任何送得出訊息的模組：不是靠自律不送，
是沒有東西可以送（沿用 `app/lottery.py` 自己的作法）。

**二、開獎是這個後台唯一不可逆的按鈕，所以它走兩步。**

其他按鈕按錯了都救得回來：建錯一場抽獎可以再建一場、報名開早了可以關掉。
開獎不行——`sql/035` 的 `UNIQUE (lottery_id)` 讓第二次開獎在資料庫層被拒絕，
而那正是我們要的（開兩次等於兩批中獎者，第一批可能已經被通知了）。

不可逆的動作不該跟可逆的動作長得一樣，所以開獎拆成兩個端點：

    GET  /{id}/draw   確認頁：先預演一次，把「會從幾個人裡抽幾位」算給人看，
                      並把「按下去就定案、不能重抽」寫在按鈕旁邊。
    POST /{id}/draw   真的抽。少了確認頁送上來的兩個欄位就拒絕。

那兩個欄位不是裝飾：`understood` 是人真的勾過那句警語的證據；`slug` 則是
「這份表單是為這一場抽獎產生的」的證據——少了它，一份為別場抽獎開著的
分頁重送出去就會抽錯場，而抽錯場沒有回頭路。

## 品牌牆

每一句查詢都硬帶 tenant_id。以 id 定址的端點一律「先查這筆屬於哪個品牌，
再比對權限」，而且**查無與無權限回一模一樣的結果**——分得出來的話，
這個端點就變成「用編號掃出別家品牌辦了哪些抽獎」的工具
（2026-09-01 稽核抓過同型 IDOR）。個資（LINE userId）一律走
`admin._mask_identifier`，理由見 `app/admin_members.py` 開頭的第二點。

## 版面

沿用 `admin._page` 與既有 CSS class（card / stats / pill / empty / actions /
table / muted / danger），不自己發明一套，也不引入任何 JavaScript：
二次確認靠的是伺服器端的第二個端點，不是一個按了「取消」就跳過的對話框。

獨立成一個 router 而不是塞進 `admin.py`：那個檔已經好幾千行、而且是多寫者熱檔。
掛載由 `app/main.py` 決定，導覽列連結由 `admin.py` 那一側加——兩者都不在本檔。

## ⚠️ 掛載這個 router 的人請一起做的一件事

把 `"/admin/lottery/"` 加進 `app/admin.EMERGENCY_ADMIN_DENIED`。

那份清單由 `app/main.py` 的中介層對所有 POST 生效，而緊急權杖是「所有帳號
都進不去時的救援鑰匙」——它永不過期、無法從介面撤銷、稽核紀錄的 user_id 是
NULL。開獎是不可逆的，而且決定了誰拿到獎品；那不是一把救援鑰匙該做的決定。
`/admin/campaigns/`、`/admin/journeys/`、`/admin/form-setup/` 都在清單裡，
理由完全相同。本檔動不了那個常數（`admin.py` 是別人的檔），所以留在這裡。
"""
from __future__ import annotations

import html
import logging
from datetime import datetime
from urllib.parse import urlencode

from fastapi import APIRouter, Cookie, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import campaign_handoff, line_messages, lottery
from .admin import (_allowed, _authed, _forbidden, _login_page, _mask_identifier,
                    _page, _private_page, _tw_time, actor_from_token, no_brand_empty_state)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/lottery")

# 抽獎狀態 →（人看得懂的字, CSS class, 這個狀態現在真正的意思）。
# 第三欄留在畫面上而不是只留在程式碼裡：「closed」對第一次用的人是
# 「這場結束了」，實際上是「報名截止、等著開獎」——差別是還有沒有事要做。
STATUS_LABELS = {
    lottery.DRAFT: ("草稿", "pill idle", "還在寫。收不了報名，也開不了獎。"),
    # 報名中刻意用預設的資訊藍而不是綠：綠會讀成「一切安好」，
    # 而報名中真正的意思是「現在有人正在報名」，那是要盯著的狀態。
    lottery.OPEN: ("報名中", "pill", "顧客現在填得到報名表。"),
    lottery.CLOSED: ("報名截止", "pill warn", "名單定住了，等人按開獎。"),
    lottery.DRAWN: ("已開獎", "pill ok", "中獎名單已定案，不能重抽。"),
}

# 中獎名單一次列幾位。名額通常是個位數，但「全部參加者都中獎」是合法的
# （參加人數少於名額時 `lottery._pick` 會全抽），所以仍然要有上限——
# 沒有上限的清單在一場五萬人的抽獎上會把後台拖垮。
WINNER_LIMIT = 200

# ------------------------------------------------------------------- SQL

# 清單頁的「報名人數」。
#
# 這段 WHERE 是 `lottery._ENTRANTS` 的逐條翻版（同品牌、正取、活動期間內、
# 資格標籤），而不是一句 `count(*) FROM form_responses`。理由是這個數字
# 會被拿來跟開獎那一刻的參加人數比對：清單顯示「報名 50 人」而開獎說
# 「從 43 人裡抽」的話，沒有人分得出是哪一邊算錯了，而那正是抽獎最不能
# 出現的一種疑問。
#
# 複製一份條件當然有漂移的風險，所以 tests/test_admin_lottery.py 有一條
# 測試把這個數字與 `lottery.entrants()` 的長度釘在一起：兩邊分岔就變紅。
_LIST = """
    SELECT lo.id, lo.tenant_id, lo.slug, lo.name, lo.prize, lo.winner_count,
           lo.entry_form_id, lo.require_tag_slug, lo.opens_at, lo.closes_at,
           lo.status, lo.drawn_at, lo.created_by, lo.created_at,
           f.title AS form_title, f.status AS form_status,
           (SELECT count(*)
              FROM form_responses r
              JOIN members m ON m.id = r.member_id AND m.tenant_id = lo.tenant_id
             WHERE r.form_id = lo.entry_form_id
               AND r.status = 'submitted'
               AND (lo.opens_at  IS NULL OR r.submitted_at >= lo.opens_at)
               AND (lo.closes_at IS NULL OR r.submitted_at <  lo.closes_at)
               AND (lo.require_tag_slug IS NULL OR EXISTS (
                      SELECT 1 FROM member_tag_links l
                        JOIN member_tags t ON t.id = l.tag_id
                       WHERE l.member_id = m.id
                         AND t.tenant_id = lo.tenant_id
                         AND t.slug = lo.require_tag_slug)))::int AS entrants
      FROM lotteries lo
      JOIN forms f ON f.id = lo.entry_form_id AND f.tenant_id = lo.tenant_id
     WHERE lo.tenant_id = ANY($1::int[])
     ORDER BY lo.tenant_id, lo.created_at DESC
     LIMIT 200
"""

# 以 id 定址時的第一步：這筆屬於哪個品牌。
# 只取 id 與 tenant_id，其他欄位等權限過了再讀——在確認是不是他家品牌之前，
# 連獎品名稱都不該離開資料庫。
_OWNER = "SELECT id, tenant_id FROM lotteries WHERE id = $1"

# 建立抽獎時可以綁哪些報名表單。硬帶 tenant_id：下拉選單裡出現別家品牌的
# 表單，本身就是一次資料外洩，即使送出後會被 `lottery.create_lottery`
# 的同品牌檢查擋下來。
_FORMS = """
    SELECT id, tenant_id, slug, title, status
      FROM forms
     WHERE tenant_id = ANY($1::int[])
     ORDER BY tenant_id, created_at DESC
     LIMIT 200
"""


# ------------------------------------------------------------------ 小工具

def _e(value) -> str:
    """所有進到 HTML 的東西都走這裡。

    這一頁顯示的幾乎全是使用者自己打的字（抽獎名稱、獎品、代號）與顧客的
    暱稱，兩者都是外部輸入。少 escape 一處就是一個儲存型 XSS。
    """
    return html.escape("" if value is None else str(value))


def _time(value) -> str:
    return _tw_time(value) if value else "—"


def _window(row) -> str:
    """活動期間講成人話。兩邊都沒設時要說「不限」而不是留白——
    留白看起來像「這裡壞了」，而不限期間是一個刻意的設定。"""
    opens, closes = row["opens_at"], row["closes_at"]
    if not opens and not closes:
        return "不限期間"
    return f"{_time(opens)} 到 {_time(closes)}"


def _status_pill(status: str) -> str:
    label, css, _why = STATUS_LABELS.get(status, (status, "pill", ""))
    return f"<span class='{css}'>{_e(label)}</span>"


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


async def _guard_lottery(request: Request, token: str | None, lottery_id: int):
    """單場抽獎的共同關卡：登入 → 找得到 → 是你家品牌的。

    回 (actor, 那一場的完整資料) 或 (None, 要回給瀏覽器的回應)。

    「找不到」與「不是你家的」刻意回**一模一樣**的 `_forbidden()`：
    分得出來的話，這個端點就變成用編號掃描別家品牌的工具。
    也因此這裡先查 `_OWNER`（只有 id 與 tenant_id），權限過了才用
    `lottery.result` 去讀獎品與中獎名單。
    """
    actor, denied = _guard(token)
    if actor is None:
        return None, denied
    pool = request.app.state.pool
    async with pool.acquire() as conn:
        owner = await conn.fetchrow(_OWNER, lottery_id)
    if owner is None or not _allowed(actor, owner["tenant_id"]):
        return None, _forbidden()
    return actor, await lottery.result(pool, lottery_id)


def _back(notice: str = "", error: str = "") -> RedirectResponse:
    """做完就回清單頁，用網址帶一句話。

    303 而不是 302：POST 之後要讓瀏覽器改用 GET，否則使用者按重新整理
    會再送一次同樣的請求。在開獎這顆按鈕上，重送的後果是一次
    `LotteryAlreadyDrawn`——擋得住，但畫面會變成一句嚇人的錯誤訊息。
    """
    query = urlencode({k: v for k, v in (("notice", notice), ("error", error)) if v})
    return RedirectResponse(f"/admin/lottery{'?' + query if query else ''}",
                            status_code=303)


def _flash(notice: str, error: str) -> str:
    if notice:
        return f"<div class='card'><b>{_e(notice)}</b></div>"
    if error:
        # error 會夾帶 LotteryError 的訊息，而那段訊息裡含使用者自己打的代號。
        return f"<div class='card'><b>做不到：</b>{_e(error)}</div>"
    return ""


# 每一頁都要出現的那句話。找不到通知鈕的人會以為系統只做了一半，
# 所以不能只是「不放按鈕」，要主動說為什麼、以及他現在該做什麼。
_NO_NOTIFY_NOTICE = """<div class="card">
<h2>這裡建得出草稿，但送不出訊息</h2>
<p class="muted">「建立通知草稿」會把中獎者貼上這一場的標籤，然後在分眾群發
建一份<b>草稿</b>——收件人是這一場的中獎者。它<b>不會送出任何訊息</b>。<br>
真的要發，還是得到群發頁確認內容、審核、並由人明確指定收件人名單；
名單是空的會直接被拒絕（不是「那就發給全部」）。<br>
為什麼要分成兩步：額度與信任都收不回來——輕用量方案每月只有 200 則、
不可加購，而被打擾到封鎖是不可逆的，顧客不會自己加回來。
中獎名單旁邊直接放一顆「通知」鈕，等於把那道鎖從介面繞過去，
而它會在某次「趕著發中獎通知」的下午被按下去。抄名單也不行——
抄錯一個人同樣收不回來，所以這顆按鈕做的是「幫你把名單交過去」，
不是「幫你送出去」。</p>
</div>"""


# ------------------------------------------------------------------ 清單

def _counts_line(row) -> str:
    """一場抽獎的數字列。零也要顯示出來——「報名 0 人」與「這裡沒有這個欄位」
    在畫面上長得一樣，但意思差很多。"""
    return (f"<span class='pill'>報名 {row['entrants']} 人</span> "
            f"<span class='pill idle'>抽 {row['winner_count']} 位</span>")


def _row_actions(row) -> str:
    """這一場現在按得到什麼。

    按鈕依狀態長出來而不是一律顯示再擋：畫面上出現一顆按了會被拒絕的
    「開獎」，跟沒有那顆按鈕比起來，只多了一次挫折與一句錯誤訊息。
    真正的鎖仍然在 `lottery.py` 與資料庫，這裡只是不要引人去按。
    """
    if row["status"] == lottery.DRAFT:
        return (f"<form method='post' action='/admin/lottery/{row['id']}/status'>"
                f"<input type='hidden' name='status' value='{lottery.OPEN}'>"
                f"<button>開放報名</button></form>")
    if row["status"] == lottery.OPEN:
        return (f"<form method='post' action='/admin/lottery/{row['id']}/status'>"
                f"<input type='hidden' name='status' value='{lottery.CLOSED}'>"
                f"<button>截止報名</button></form>")
    if row["status"] == lottery.CLOSED:
        # 開獎是連結不是按鈕：它去的是確認頁，什麼都還沒發生。
        # 用 a.ghost 而不是 button，形狀上就與「按下去會改變狀態」的東西不同。
        return (f"<a class='ghost' href='/admin/lottery/{row['id']}/draw'>"
                f"開獎（要再確認一次）</a>")
    return f"<a class='ghost' href='/admin/lottery/{row['id']}'>看中獎名單</a>"


def _create_card(tenant, tenant_forms) -> str:
    """建立抽獎的表單。

    報名表單是下拉選單而不是叫人填 form_id：`entry_form_id` 是流水號，
    手打一個數字進去，最好的情況是被同品牌檢查擋下來，最壞的情況是
    綁到同品牌的另一份表單——而那要等到開獎當天、名單完全不對時才會發現。
    """
    options = "".join(
        f"<option value='{f['id']}'>{_e(f['title'])}（{_e(f['slug'])}）</option>"
        for f in tenant_forms)
    if not options:
        return (f"<div class='card'><h2>在{_e(tenant.name)}辦一場抽獎</h2>"
                f"<div class='empty'><b>這個品牌還沒有任何表單</b>"
                f"<span>參加抽獎＝在報名表單上留下一筆回覆，所以要先有一份表單。<br>"
                f"請先到<a href='/admin/form-setup'>表單維護</a>建一份報名表，"
                f"再回來辦抽獎。</span></div></div>")
    return f"""<div class="card"><h2>在{_e(tenant.name)}辦一場抽獎</h2>
<p class="muted">建出來的是<b>草稿</b>：收不了報名，也開不了獎。
確認獎品與期間之後再按「開放報名」——建立與開放分兩步，
是因為先看到連結的人會用一份還沒寫完的設定參加，
而事後分不出他是「不符資格」還是「當時就沒這個限制」。</p>
<form method="post" action="/admin/lottery/create" class="grid">
<input type="hidden" name="tenant_id" value="{tenant.id}">
<label>抽獎名稱<input name="name" required placeholder="例：秋季感謝祭抽獎"></label>
<label>代號（短網址與後台認人用，之後不會跟著名稱改）
<input name="slug" required placeholder="autumn-2026"></label>
<label>獎品是什麼<input name="prize" required placeholder="例：足弓量測體驗券 ×3"></label>
<label>抽幾位<input name="winner_count" type="number" min="1" value="1" required></label>
<label>報名用的表單<select name="entry_form_id" required>{options}</select></label>
<label>參加資格標籤（留空＝不限）<input name="require_tag_slug" placeholder="vip"></label>
<label>活動開始（留空＝不限）<input name="opens_at" type="datetime-local"></label>
<label>活動截止（留空＝不限）<input name="closes_at" type="datetime-local"></label>
<div class="actions"><button>建立草稿</button></div>
</form></div>"""


@router.get("", response_class=HTMLResponse)
async def lottery_list(request: Request, csbot_admin: str | None = Cookie(default=None),
                       notice: str = Query(default=""), error: str = Query(default="")):
    """這個品牌辦過與正在辦的抽獎。

    「報名人數」用的是與開獎同一組資格條件（見 `_LIST` 的說明），
    所以它回答的是真正會被問的那個問題：「現在按下開獎，會從幾個人裡面抽」。
    """
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return denied

    tenants = [t for t in request.app.state.tenants.all() if _allowed(actor, t.id)]
    if not tenants:
        return _page("抽獎", _NO_NOTIFY_NOTICE + """<div class="card">""" + no_brand_empty_state(
            actor, "抽獎一定綁在某一個品牌底下，沒有品牌就沒有抽獎可以看。") + "</div>")

    tenant_ids = [t.id for t in tenants]
    async with request.app.state.pool.acquire() as conn:
        rows = [dict(r) for r in await conn.fetch(_LIST, tenant_ids)]
        forms_rows = [dict(r) for r in await conn.fetch(_FORMS, tenant_ids)]

    def line(row) -> str:
        _label, _css, why = STATUS_LABELS.get(row["status"], ("", "", ""))
        tag = (f"　資格：{_e(row['require_tag_slug'])} 標籤"
               if row["require_tag_slug"] else "　資格：不限")
        return (f"<tr><td><a href='/admin/lottery/{row['id']}'><b>{_e(row['name'])}</b></a>"
                f"<div class='muted'>代號 {_e(row['slug'])}·"
                f"報名表 {_e(row['form_title'])}{tag}</div></td>"
                f"<td>{_status_pill(row['status'])}"
                f"<div class='muted'>{_e(why)}</div></td>"
                f"<td>{_e(row['prize'])}<div class='muted'>{_counts_line(row)}</div></td>"
                f"<td>{_e(_window(row))}"
                f"<div class='muted'>開獎於 {_time(row['drawn_at'])}</div></td>"
                f"<td><div class='actions'>{_row_actions(row)}</div></td></tr>")

    blocks = []
    for tenant in tenants:
        mine = [r for r in rows if r["tenant_id"] == tenant.id]
        body = "".join(line(r) for r in mine) or (
            "<tr><td colspan=5><div class='empty'><b>這個品牌還沒有辦過抽獎</b>"
            "<span>用下面的表單辦第一場。建出來的是草稿，"
            "收不了報名也開不了獎，所以按錯的代價是零。</span></div></td></tr>")
        blocks.append(
            f"<div class='card'><h2>{_e(tenant.name)}"
            f"<span class='muted'> {_e(tenant.slug)}</span></h2>"
            f"<table><tr><th>抽獎</th><th>狀態</th><th>獎品與人數</th>"
            f"<th>活動期間</th><th>操作</th></tr>{body}</table></div>")
        blocks.append(_create_card(
            tenant, [f for f in forms_rows if f["tenant_id"] == tenant.id]))

    head = f"""<div class="stats">
<div class="stat"><b>{sum(1 for r in rows if r['status'] == lottery.OPEN)}</b>
<span>報名中</span></div>
<div class="stat"><b>{sum(1 for r in rows if r['status'] == lottery.CLOSED)}</b>
<span>等著開獎</span></div>
<div class="stat"><b>{sum(1 for r in rows if r['status'] == lottery.DRAWN)}</b>
<span>已開獎</span></div>
<div class="stat"><b>{sum(r['entrants'] for r in rows)}</b>
<span>目前有效報名人次</span></div></div>
<div class="card"><h2>抽獎</h2>
<p class="muted">參加抽獎＝在報名表單上留下一筆正取回覆，所以每一場都要綁一份表單。
一人一張券由表單引擎保證，手滑點兩次不會變成兩張。<br>
「報名人數」算的是<b>現在按下開獎會從幾個人裡面抽</b>：活動期間外送出的回覆、
候補、以及沒有資格標籤的人都不算在內。</p></div>"""
    return _page("抽獎", _flash(notice, error) + head + _NO_NOTIFY_NOTICE
                 + "".join(blocks))


# ------------------------------------------------------------------ 建立

def _clean_time(raw: str) -> datetime | None:
    """把 `datetime-local` 的字串交給 asyncpg 之前先變成 datetime。

    空字串代表「不限」，要變成 None 而不是原樣送下去——空字串在
    TIMESTAMPTZ 欄位上是一個型別錯誤，而使用者看到的會是一頁 500。
    """
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"看不懂的時間格式：{text!r}") from None


@router.post("/create")
async def create_lottery(request: Request,
                         csbot_admin: str | None = Cookie(default=None)):
    """辦一場抽獎。建出來的一律是草稿。

    tenant_id 是使用者從表單送上來的外部輸入，所以要自己比對一次授權；
    沒授權與沒有這個品牌回一模一樣的結果，否則這支端點就變成品牌探測器
    （2026-09-01 稽核在 tenants/save 抓過同型 IDOR）。

    表單與抽獎同品牌這件事不在這裡檢查：`lottery.create_lottery` 的
    `_CREATE` 把它寫進 SQL 的 WHERE 了，插 0 列時會翻成一句人話。
    在這裡再檢查一次的話，兩個地方遲早會分岔，而分岔的那一次會放行。
    """
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return denied

    form = await request.form()
    raw_tenant = str(form.get("tenant_id") or "").strip()
    if not raw_tenant.isdigit() or not _allowed(actor, int(raw_tenant)):
        return _back(error="你的帳號沒有這個品牌的權限。")
    tenant_id = int(raw_tenant)

    raw_form_id = str(form.get("entry_form_id") or "").strip()
    raw_winners = str(form.get("winner_count") or "").strip()
    if not raw_form_id.isdigit():
        return _back(error="要選一份報名表單。")
    if not raw_winners.isdigit():
        return _back(error="中獎名額要是正整數。")

    try:
        opens_at = _clean_time(str(form.get("opens_at") or ""))
        closes_at = _clean_time(str(form.get("closes_at") or ""))
    except ValueError as exc:
        return _back(error=str(exc))

    tag = str(form.get("require_tag_slug") or "").strip()
    try:
        new_id = await lottery.create_lottery(
            request.app.state.pool, tenant_id=tenant_id,
            slug=str(form.get("slug") or ""), name=str(form.get("name") or ""),
            prize=str(form.get("prize") or ""), winner_count=int(raw_winners),
            entry_form_id=int(raw_form_id),
            # 空字串會被 create_lottery 當成「打錯的設定」而拒絕，
            # 那是對的——但畫面上留白的意思是「不限」，所以在這裡就翻成 None。
            require_tag_slug=tag or None,
            opens_at=opens_at, closes_at=closes_at,
            created_by=getattr(actor, "username", "") or "")
    except lottery.LotteryError as exc:
        # LotteryError 的訊息本來就是寫給人看的（含「這個品牌已經有這個代號了」），
        # 直接顯示比包一層「操作失敗」有用得多。
        return _back(error=str(exc))
    except Exception:
        logger.exception("建立抽獎失敗 tenant=%s", tenant_id)
        return _back(error="建立失敗，請看伺服器記錄。")

    logger.info("後台建立抽獎 lottery=%s tenant=%s by=%s",
                new_id, tenant_id, actor.username)
    return _back(notice="已建立草稿。確認獎品與活動期間之後，再按「開放報名」。")


# ------------------------------------------------------------------ 詳情

def _winner_rows(winners) -> str:
    # 封鎖過我們的人仍然是合法的中獎者（他報名的當下是有效的），
    # 但主辦方需要知道「這一位聯絡不到」——安靜略過的話，
    # 獎品會一直寄不出去而沒有人知道為什麼。
    blocked = "<span class='pill warn'>已封鎖，聯絡不到</span>"
    rows = "".join(
        f"<tr><td>{w['rank']}</td>"
        f"<td>{_e(w['display_name'] or '（沒有暱稱）')}</td>"
        f"<td>{_e(_mask_identifier(w['external_user_id'] or ''))}</td>"
        f"<td>{blocked if w['is_blocked'] else '—'}</td></tr>"
        for w in winners[:WINNER_LIMIT])
    return rows or ("<tr><td colspan=4><div class='empty'><b>這場還沒有中獎者</b>"
                    "<span>開獎之後名單會出現在這裡。</span></div></td></tr>")


@router.get("/{lottery_id}", response_class=HTMLResponse)
async def lottery_detail(lottery_id: int, request: Request,
                         csbot_admin: str | None = Cookie(default=None)):
    """一場抽獎的全部：設定、目前狀態，以及開完獎之後的「為什麼是他中」。

    開獎之後這一頁要答得出四個問題（`sql/035` 就是照這四個問題設計的）：
    誰參加了、誰中獎、什麼時候抽的、怎麼抽的。前三個直接顯示，
    第四個顯示 `method`——它記的是**那一次**用了什麼亂數，
    所以哪天有人把 secrets 換掉，舊紀錄仍然講得出自己當時是怎麼抽的。
    """
    actor, result = await _guard_lottery(request, csbot_admin, lottery_id)
    if actor is None:
        return result

    row, draw, winners = result["lottery"], result["draw"], result["winners"]
    _label, _css, why = STATUS_LABELS.get(row["status"], ("", "", ""))

    head = f"""<div class="card"><h2>{_e(row['name'])} {_status_pill(row['status'])}</h2>
<p class="muted">{_e(why)}<br>
獎品：<b>{_e(row['prize'])}</b>·抽 <b>{row['winner_count']}</b> 位·
代號 {_e(row['slug'])}·報名表單編號 {row['entry_form_id']}<br>
活動期間 {_e(_window(row))}·參加資格
{_e(row['require_tag_slug'] + ' 標籤' if row['require_tag_slug'] else '不限')}</p>
<div class="actions"><a href="/admin/lottery">回抽獎清單</a></div></div>"""

    if draw is None:
        # 還沒開獎。這裡刻意不預先抽人給人看——預演抽出來的人跟正式抽出來的人
        # 一定不同（真的相同才是出事了），而兩份名單只要都存在過，
        # 就會有人問「為什麼預演的時候是他」。理由見 lottery.draw 的說明。
        ready = row["status"] == lottery.CLOSED
        hint = ("報名截止了，可以開獎。" if ready else
                "要先把報名截止，才開得了獎——開獎與報名若能同時進行，"
                "「抽選當下的名單」就不是一個確定的東西。")
        button = (f"<div class='actions'>"
                  f"<a class='ghost' href='/admin/lottery/{lottery_id}/draw'>"
                  f"開獎（要再確認一次）</a></div>") if ready else ""
        body = (f"<div class='card'><h2>還沒開獎</h2>"
                f"<div class='empty'><b>這場抽獎還沒有開出結果</b>"
                f"<span>{hint}</span></div>{button}</div>")
        return _private_page(f"抽獎：{row['name']}", head + body + _NO_NOTIFY_NOTICE)

    stats = f"""<div class="stats">
<div class="stat"><b>{draw['entrant_count']}</b><span>抽選當下的參加者</span></div>
<div class="stat"><b>{draw['winner_count']}</b><span>實際抽出</span></div>
<div class="stat"><b>{_e(_time(draw['drawn_at']))}</b><span>開獎時間</span></div>
<div class="stat"><b>{_e(draw['drawn_by'] or '—')}</b><span>誰按的</span></div></div>"""

    winner_card = f"""<div class="card"><h2>中獎名單（已定案）</h2>
<p class="muted">名次就是抽出來的順序。這份名單<b>不能重抽</b>——
資料庫層有一條「一場抽獎只能有一次開獎」的唯一鍵，即使有人改了程式也一樣。<br>
抽選方式 <code>{_e(draw['method'])}</code>；抽選當下的完整參加者名單
（{draw['entrant_count']} 人）已經連同資格條件一起存成快照，
所以之後有人問「我明明有報名，為什麼名單裡沒有我」時答得出來。</p>
<table><tr><th>名次</th><th>暱稱</th><th>識別碼</th><th>備註</th></tr>
{_winner_rows(winners)}</table></div>"""

    # 建草稿的按鈕放在名單之後：先看清楚是誰中了，再決定要不要交給群發。
    # 「不會送出任何訊息」寫在按鈕旁邊而不是只寫在下面那張說明卡裡——
    # 按鈕旁邊才是人真的會讀的地方。
    draft_card = f"""<div class="card"><h2>把名單交給群發</h2>
<div class="actions">
<form method="post" action="/admin/lottery/{lottery_id}/notify-draft">
<button>建立通知草稿</button></form>
</div>
<p class="muted">會給這 {len(winners)} 位中獎者貼上這一場的標籤，
然後建一份以那個標籤為收件條件的<b>草稿</b>。
<b>不會送出任何訊息</b>——內容與送出仍然要到分眾群發頁確認並審核。<br>
已經封鎖我們的中獎者不會列入通知名單（他們收不到），
但中獎紀錄留著：中獎是事實，收不到是另一回事。</p></div>"""

    return _private_page(f"抽獎：{row['name']}",
                         head + stats + winner_card + draft_card
                         + _NO_NOTIFY_NOTICE)


# ------------------------------------------------------------------ 開放與截止

@router.post("/{lottery_id}/status")
async def set_entry_status(lottery_id: int, request: Request,
                           csbot_admin: str | None = Cookie(default=None)):
    """開放或截止報名。兩個動作都是可逆的意思上的「可救」：

    開早了就截止，截止錯了就再辦一場——沒有任何一筆顧客資料會因此消失。
    真正不可逆的只有開獎，所以那顆按鈕不在這支端點裡，也不共用同一個表單。
    這件事有測試盯著：`status` 收到 'drawn' 要被拒絕，
    否則「開獎要走兩步」的整套設計會被一個下拉選單繞過去。
    """
    actor, result = await _guard_lottery(request, csbot_admin, lottery_id)
    if actor is None:
        return result

    form = await request.form()
    want = str(form.get("status") or "").strip()
    try:
        if want == lottery.OPEN:
            await lottery.open_entries(request.app.state.pool, lottery_id)
            notice = "已開放報名。顧客現在填得到報名表了。"
        elif want == lottery.CLOSED:
            await lottery.close_entries(request.app.state.pool, lottery_id)
            notice = "已截止報名。名單定住了，接下來可以開獎。"
        else:
            # 'drawn' 也走這裡被擋掉。開獎有它自己的兩步端點，
            # 而那兩步存在的意義就是「不可逆的動作不能跟可逆的動作長得一樣」。
            return _back(error="這個端點只負責開放與截止報名；開獎請走開獎確認頁。")
    except lottery.LotteryError as exc:
        return _back(error=str(exc))

    logger.info("後台調整抽獎報名狀態 lottery=%s to=%s by=%s",
                lottery_id, want, actor.username)
    return _back(notice=notice)


# ------------------------------------------------------------------ 開獎
#
# 這是整個後台唯一不可逆的動作，所以它是唯一一個走兩個端點的動作。
# GET 那一支什麼都不寫（只做一次預演），POST 那一支要求 GET 頁面上
# 產生的兩個欄位都對得上才動手。

@router.get("/{lottery_id}/draw", response_class=HTMLResponse)
async def draw_confirm(lottery_id: int, request: Request,
                       csbot_admin: str | None = Cookie(default=None)):
    """開獎確認頁。**這一頁一列都不寫。**

    預演走的是 `lottery.draw(apply=False)`，與真的開獎同一支函式——
    另外寫一套「預演邏輯」的話，預演與實際遲早會不一致，
    而不一致的預演比沒有預演更危險，因為人會照著它做決定。

    預演回答的是「會從幾個人裡面抽、會抽幾位」，刻意不預先抽出中獎者，
    理由見 `lottery.draw` 的說明（兩份名單只要都存在過，就會有人問
    「為什麼預演的時候是他」）。
    """
    actor, result = await _guard_lottery(request, csbot_admin, lottery_id)
    if actor is None:
        return result

    row = result["lottery"]
    if row["status"] == lottery.DRAWN:
        # 已經開過的場次不該再看到確認頁：那顆按鈕按下去必定被拒絕，
        # 而讓人按一顆註定失敗的按鈕，比不給他按更難懂。
        return RedirectResponse(f"/admin/lottery/{lottery_id}", status_code=303)
    if row["status"] != lottery.CLOSED:
        return _back(error="要先把報名截止，才開得了獎。")

    report = await lottery.draw(request.app.state.pool, lottery_id, apply=False)

    warning = f"""<div class="card"><h2>按下去之後，這場抽獎就定案了</h2>
<p class="muted"><b>開獎不可逆，而且只能開一次。</b>中獎名單一旦抽出來就不能重抽——
不是介面不讓你重抽，是資料庫層有一條「一場抽獎只能有一次開獎」的唯一鍵，
第二次會被直接拒絕並回滾。<br>
會這樣設計是因為開兩次等於有兩批中獎者，而第一批可能已經被通知了；
到那一步撤回哪一批都會得罪人，所以正確的做法是讓第二次根本發生不了。<br>
抽錯了唯一的補救是<b>另外辦一場</b>，並對外說明為什麼。</p>
<div class="actions">
<span class="pill">會從 {report.entrants} 位參加者裡抽</span>
<span class="pill">抽出 {report.winner_count} 位</span>
<span class="pill idle">抽選方式 {_e(report.method)}</span>
</div>
<p class="muted">這個數字是<b>現在這一刻</b>符合資格的人數：活動期間外送出的回覆、
候補、以及沒有資格標籤的人都不算。真正被寫進快照的名單，是你按下開獎那一刻的名單。</p>
</div>"""

    confirm = f"""<div class="card"><h2>確認開獎：{_e(row['name'])}</h2>
<p class="muted">獎品 <b>{_e(row['prize'])}</b>·抽 <b>{row['winner_count']}</b> 位·
代號 {_e(row['slug'])}</p>
<form method="post" action="/admin/lottery/{lottery_id}/draw">
<input type="hidden" name="slug" value="{_e(row['slug'])}">
<label><input type="checkbox" name="understood" value="yes" required>
我知道開獎不可逆，這份中獎名單抽出來之後不能重抽。</label>
<div class="actions" style="margin-top:12px">
<button class="danger">確定開獎</button>
<a class="ghost" href="/admin/lottery/{lottery_id}">先不要，回抽獎詳情</a>
</div></form></div>"""

    return _private_page(f"開獎確認：{row['name']}",
                         warning + confirm + _NO_NOTIFY_NOTICE)


@router.post("/{lottery_id}/draw")
async def draw_now(lottery_id: int, request: Request,
                   csbot_admin: str | None = Cookie(default=None)):
    """真的開獎。走 `lottery.draw(apply=True)`。

    要求確認頁送上來的兩個欄位，缺一不可：

      understood  人真的勾過那句警語的證據。沒有它就只是一個 POST，
                  而 POST 是誰都能自己發的。
      slug        這份表單是為**這一場**抽獎產生的證據。少了它，一份為別場
                  抽獎開著的分頁重送出去就會抽錯場，而抽錯場沒有回頭路。

    `LotteryAlreadyDrawn` 單獨接：它跟其他錯誤的下一步完全不同——
    其他錯誤是「修一修再試」，這一種是「不要再試，去看結果」。
    混成同一句話的話，會有人一直按開獎鈕。
    """
    actor, result = await _guard_lottery(request, csbot_admin, lottery_id)
    if actor is None:
        return result

    row = result["lottery"]
    form = await request.form()
    if str(form.get("understood") or "") != "yes":
        return _back(error="開獎要先在確認頁勾選「我知道不可逆」才會執行。")
    if str(form.get("slug") or "") != row["slug"]:
        return _back(error="這份確認表單不是為這一場抽獎產生的，"
                           "為避免抽錯場次，這次沒有開獎。請回抽獎頁重新確認。")

    try:
        report = await lottery.draw(
            request.app.state.pool, lottery_id, apply=True,
            drawn_by=getattr(actor, "username", "") or "")
    except lottery.LotteryAlreadyDrawn:
        return _back(error="這場已經開過獎了，不會再抽一次。請直接看中獎名單。")
    except lottery.LotteryError as exc:
        return _back(error=str(exc))

    logger.info("後台開獎 lottery=%s 參加=%s 中獎=%s by=%s",
                lottery_id, report.entrants, report.winner_count, actor.username)
    # 開完直接回這一場的詳情頁而不是清單：人現在唯一想看的是中獎名單。
    return RedirectResponse(f"/admin/lottery/{lottery_id}", status_code=303)


# ------------------------------------------------------- 建立中獎通知草稿
#
# 中獎名單產得出來，但在這顆按鈕之前，通知中獎者唯一的辦法是人工把名單
# 抄到群發頁去——而抄錯一個人是不可逆的。
#
# 這顆按鈕**不送任何訊息**。它做兩件事：給中獎者貼上這一場的標籤，
# 然後建一份以那個標籤為條件的**草稿**活動。草稿要走完既有的三道鎖
# （審核、明確的 allow_list、狀態正確）才送得出去，而 團隊 保留了
# 第一則真實推播的收件人指定權——這一頁沒有、也不會有繞過那件事的路徑。

_NOTIFY_TEXT = ("{{會員姓名}}您好，恭喜您抽中「{prize}」！🎉\n\n"
                "我們會再與您聯繫兌獎方式。如果您有任何問題，"
                "直接回這則訊息就可以。")


@router.post("/{lottery_id}/notify-draft")
async def notify_draft(lottery_id: int, request: Request,
                       csbot_admin: str | None = Cookie(default=None)):
    """替中獎者建一份通知草稿。

    訊息內容是預設稿：獎品名稱代進去，稱呼留 `{{會員姓名}}` 由送出時代入。
    在這裡就把稿子寫死而不是讓人先填，是因為多一個表單就多一個「等一下再弄」，
    而草稿建起來之後在群發頁隨時改得動——先有一份可以改的，比先有一個空白好。
    """
    actor, result = await _guard_lottery(request, csbot_admin, lottery_id)
    if actor is None:
        return result

    row = result["lottery"]
    if result.get("draw") is None:
        # 這個狀態下畫面上本來就不會有這顆按鈕，但按鈕不是鎖。
        return _back(error="這一場還沒有開獎，沒有中獎者可以通知。")

    messages = line_messages.as_request(line_messages.text_message(
        _NOTIFY_TEXT.format(prize=row["prize"])))
    try:
        handoff = await campaign_handoff.campaign_for_winners(
            request.app.state.pool, lottery_id, messages=messages,
            created_by=getattr(actor, "username", "") or "")
    except Exception as exc:
        logger.exception("建立中獎通知草稿失敗 lottery=%s", lottery_id)
        return _back(error=f"建立草稿失敗：{type(exc).__name__}。請看伺服器記錄。")

    skipped = handoff["skipped"]
    note = (f"已建立通知草稿，收件人是這一場的 {handoff['tagged']} 位中獎者。"
            + (f"另有 {skipped} 位已封鎖我們、收不到訊息，沒有列入。" if skipped else "")
            + "草稿還沒有送出——到分眾群發頁確認內容並審核之後才會發。")
    logger.info("後台建立中獎通知草稿 lottery=%s campaign=%s by=%s",
                lottery_id, handoff["campaign_id"], actor.username)
    return _back(notice=note)
