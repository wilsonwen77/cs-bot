"""生日後台：今天誰生日、多少人填了生日，以及一鍵把收集表單建起來。

`app/birthdays.py` 已經把生日這件事做完了，但它只在 Python 裡跑得動。
沒有畫面的話，「今天有誰生日」要請人代查資料庫，而更致命的是
**沒有人建得出收集表單**——沒有收集表單就沒有人填生日，
沒有人填生日的話，上面那整套功能一年會祝賀 0 個人。

## 這一頁最重要的三件事

**一、收集表單一定是「月」「日」兩題選擇題，不能用 date 題型。**

理由在 `sql/036-member-birthday.sql` 的開頭，這裡重述最容易被忽略的一句：
只在 members 存月日，並**不會**讓年份消失——如果收集用的表單是一題 `date`
題，完整生日（含年份）會原封不動留在 `form_responses.answers` 裡，
而「不存年」那四個理由（多一種個資、外洩時是身分驗證的半組答案、
填答率、蒐集目的必要範圍）就全部白寫了，
而且失效的地方在另一張表，沒有人會想到要去那裡找。

資料最小化要在**收集的那一刻**做到，不是在轉存的時候。所以這個檔案
建出來的兩題是 `forms.SINGLE`（選項是 1-12 與 1-31 的純數字），
而且有測試盯著它不會變成 `forms.DATE`——這種保護最容易在某次
「用日曆元件比較好看」的改版裡被順手換掉。

**二、這一頁做不出「送出祝福」。**

`birthdays.plan_greetings` 的 `apply=True` 會被直接拒絕，而這個檔案也
一次都沒有傳過它。主動推播在這個專案裡只有一條路——群發，帶著人指定的
allow_list（理由見 `app/broadcast_sender.py` 開頭：每月 200 則不可加購、
被打擾到封鎖不可逆、團隊 保留第一則真實推播的收件人由他指定）。
所以祝福那一頁的天花板是**名單**：誰今天生日、誰今年已經祝過所以跳過，
全部攤開來看，但一則都不送。

**三、填答率是這個功能有沒有用的唯一指標。**

「今天有 3 個人生日」這個數字看起來像在運作，但如果只有 5% 的會員填了生日，
真實情況是「今天其實有 60 個人生日，我們只知道 3 個」。所以填答率跟
今日名單放在同一個畫面，而且分母與祝福名單用**同一組人**
（同品牌、LINE 通路、沒有封鎖過我們的人），
否則兩個數字會各自對，合起來卻互相矛盾。

## 品牌牆與個資

每一句查詢都硬帶 tenant_id；`birthdays.birthdays_on` 沒有品牌就直接拒絕，
所以這裡不必也不該自己再拼一次名單查詢。以 tenant 定址的端點一律比對
`_allowed`，而且沒授權與沒有這個品牌回一模一樣的結果——分得出來的話，
這支端點就變成品牌探測器（2026-09-01 稽核抓過同型 IDOR）。
個資（LINE userId）一律走 `admin._mask_identifier`。

## 版面

沿用 `admin._page` 與既有 CSS class（card / stats / pill / empty / actions /
table / muted），不自己發明一套，也不引入任何 JavaScript。
掛載由 `app/main.py` 決定，導覽列連結由 `admin.py` 那一側加——兩者都不在本檔。

## ⚠️ 掛載這個 router 的人請一起做的一件事

把 `"/admin/birthdays/"` 加進 `app/admin.EMERGENCY_ADMIN_DENIED`。

那份清單由 `app/main.py` 的中介層對所有 POST 生效。這一頁的兩個 POST
都會改變顧客看得到或收得到的東西——建收集表單＝顧客會被問一個新問題，
同步生日＝決定誰會出現在祝福名單裡（也就是在編輯收件人）。
`/admin/form-setup/` 與 `/admin/members/` 在清單裡的理由完全相同。
本檔動不了那個常數（`admin.py` 是別人的檔），所以留在這裡。
"""
from __future__ import annotations

import datetime as _dt
import html
import logging
from urllib.parse import urlencode

from fastapi import APIRouter, Cookie, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import birthdays, campaign_handoff, forms, line_messages
from .admin import (_allowed, _authed, _forbidden, _login_page, _mask_identifier,
                    _page, _private_page, actor_from_token, no_brand_empty_state)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/birthdays")

# 生日收集表單的固定代號。寫成常數而不是讓使用者自己取名，理由有兩個：
#   一、這一頁要能認出「這個品牌已經有一份生日收集表單了」，
#       而認人的依據若是使用者自己打的名稱，改個字就變成兩份。
#   二、`forms.create_form` 對同品牌同 slug 是冪等的，所以重複按下按鈕
#       不會多出一份表單——但那份冪等只保護表單本身，題目要另外擋，
#       見 `create_collection_form`。
COLLECT_SLUG = "birthday"
COLLECT_TITLE = "生日收集"

# 兩題的題目文字。同樣寫成常數：這一頁要靠它們認出「哪一題是月、哪一題是日」，
# 而題號（form_questions.id）是流水號，認不得。
#
# 括號那句「不用填年」不是客套：`sql/036` 說填答率會因為不問年份而提高，
# 而顧客要看得到我們沒問年份，才會相信這件事。
MONTH_PROMPT = "你的生日是幾月？（不用填年）"
DAY_PROMPT = "你的生日是幾日？"

# 選項就是純數字字串。**不能加「月」「日」字尾**：
# `birthdays.collect_from_form` 會把答案丟給 int()，"3月" 會被判成壞資料，
# 而壞資料的下場是那個人被靜靜放進 rejected 名單，永遠不會有生日。
MONTH_OPTIONS = [str(m) for m in range(1, 13)]
# 給到 31。2/30 這種「兩題各自合法、合起來不合法」的組合擋在
# `birthdays._check_month_day`，而且會逐筆講出原因——在題目上先閹掉
# 反而做不到（日這一題不知道月選了什麼）。
DAY_OPTIONS = [str(d) for d in range(1, 32)]

# 首頁往後看幾天。七天是「這禮拜要準備什麼」這個問題的自然長度；
# 再長就變成一份沒有人會看完的清單。
WEEK_DAYS = 7

# 每一天最多列幾個人。與 `birthdays.MAX_PAGE` 同一個理由：
# 名單是要拿去打擾真人的，沒有上限等於允許一次把整個品牌撈進記憶體。
DAY_LIMIT = 100


# ------------------------------------------------------------------- SQL

# 填答率。分母刻意與 `birthdays._ON_DAY` 用同一組條件（同品牌、LINE 通路、
# 沒有封鎖過我們的人），因為這兩個數字會被放在同一個畫面上比較：
# 分母不同的話，「1000 人裡 50 人填了」與「今天 3 個人生日」會各自都對，
# 合起來卻推不出任何結論。
_FILL_RATE = """
    SELECT count(*)::int AS reachable,
           count(*) FILTER (WHERE m.birth_month IS NOT NULL)::int AS filled
      FROM members m
     WHERE m.tenant_id = $1
       AND ($2::text IS NULL OR m.channel = $2)
       AND NOT m.is_blocked
"""

# 這個品牌的生日收集表單，以及它那兩題的題號。
#
# 題號是這一頁存在的主要理由之一：交付 `birthdays.py` 的人留下的殘留就是
# 「要出題的人自己出兩題並記得題號」，而「記得」是一個人做不到的要求。
# 所以題號要一直顯示在畫面上，不是只在建立成功的那一秒閃過。
_COLLECT_FORM = """
    SELECT f.id, f.status, f.title,
           max(q.id) FILTER (WHERE q.prompt = $2) AS month_question_id,
           max(q.id) FILTER (WHERE q.prompt = $3) AS day_question_id,
           count(q.id)::int AS questions,
           (SELECT count(*) FROM form_responses r
             WHERE r.form_id = f.id AND r.status = 'submitted')::int AS responses
      FROM forms f
      LEFT JOIN form_questions q ON q.form_id = f.id
     WHERE f.tenant_id = $1 AND f.slug = $4
     GROUP BY f.id
"""


# ------------------------------------------------------------------ 小工具

def _e(value) -> str:
    """所有進到 HTML 的東西都走這裡。顧客的暱稱是外部輸入，
    少 escape 一處就是一個儲存型 XSS。"""
    return html.escape("" if value is None else str(value))


def _guard(token: str | None):
    """登入關卡。回 (actor, 錯誤回應)，兩者必有一個是 None。"""
    if not _authed(token):
        return None, _login_page()
    actor = actor_from_token(token)
    if actor is None:
        return None, _forbidden()
    return actor, None


def _guard_tenant(token: str | None, raw_tenant) -> tuple[object | None, int, object]:
    """登入 → 這個品牌號碼合法 → 而且是你家的。回 (actor, tenant_id, 錯誤回應)。

    品牌號碼是使用者送上來的外部輸入（表單欄位或網址參數），所以
    「沒帶」「帶了個非數字」「帶了別人家的」三種情況要回**一模一樣**的結果。
    分得出來的話，換個數字重試就能問出哪些品牌存在。
    """
    actor, denied = _guard(token)
    if actor is None:
        return None, 0, denied
    text = str(raw_tenant or "").strip()
    if not text.isdigit() or not _allowed(actor, int(text)):
        return None, 0, _forbidden()
    return actor, int(text), None


def _back(notice: str = "", error: str = "") -> RedirectResponse:
    """做完就回首頁，用網址帶一句話。303 讓瀏覽器改用 GET，
    否則按重新整理會再送一次同樣的請求。"""
    query = urlencode({k: v for k, v in (("notice", notice), ("error", error)) if v})
    return RedirectResponse(f"/admin/birthdays{'?' + query if query else ''}",
                            status_code=303)


def _flash(notice: str, error: str) -> str:
    if notice:
        return f"<div class='card'><b>{_e(notice)}</b></div>"
    if error:
        return f"<div class='card'><b>做不到：</b>{_e(error)}</div>"
    return ""


def _people_rows(people, empty_line: str) -> str:
    rows = "".join(
        f"<tr><td>{_e(p['display_name'] or '（沒有暱稱）')}</td>"
        f"<td>{_e(_mask_identifier(p['external_user_id'] or ''))}</td>"
        f"<td>{p['birth_month']}/{p['birth_day']}</td></tr>"
        for p in people)
    return rows or (f"<tr><td colspan=3><div class='empty'><b>{_e(empty_line)}</b>"
                    f"<span>這也可能是因為還沒有人填生日——"
                    f"先看上面的填答率。</span></div></td></tr>")


# 每一頁都要出現的那句話。
_NO_SEND_NOTICE = """<div class="card">
<h2>這個後台送不出生日祝福</h2>
<p class="muted">這不是功能還沒做完，是刻意留的煞車。主動推播在這個系統裡
只有一條路：群發，而且要由人明確指定收件人名單，名單是空的會直接被拒絕
（不是「那就發給全部」）。輕用量方案每月只有 200 則、不可加購，
而被打擾到封鎖是不可逆的——顧客不會自己加回來。<br>
所以這裡做到<b>名單</b>為止：誰今天生日、誰今年已經祝過所以跳過，全部攤開來看。
<b>要送請把這份名單交給群發並指定收件人。</b></p>
</div>"""


# ------------------------------------------------------------------ 首頁

def _collect_card(tenant, row) -> str:
    """生日收集表單的狀態與那顆一鍵按鈕。

    已經有表單時顯示的重點是**兩題的題號**：交付 `birthdays.py` 的人留下的
    殘留是「要出題的人自己出兩題並記得題號」，而 `collect_from_form`
    需要那兩個號碼。把它們留在畫面上，那個殘留才算真的被關掉。
    """
    if row is None:
        return f"""<div class="card"><h2>{_e(tenant.name)}：還沒有生日收集表單</h2>
<div class="empty"><b>沒有人填得到生日</b>
<span>生日是顧客自己填的（客服代填最容易把 3/5 聽成 5/3）。<br>
按下面的按鈕會建一份<b>草稿</b>表單，裡面是「幾月」與「幾日」兩題選擇題。</span></div>
<p class="muted"><b>為什麼是兩題選擇題，不是一題日期？</b>
日期題會把完整生日（含年份）原封不動存進表單回覆裡，
而我們刻意不存年份——年份是另一種個資，外洩時等於幫別人備好了半組
身分驗證答案。分成兩題，年份從頭到尾不存在。</p>
<div class="actions"><form method="post" action="/admin/birthdays/collect-form">
<input type="hidden" name="tenant_id" value="{tenant.id}">
<button>建立生日收集表單（草稿）</button></form></div></div>"""

    ready = row["month_question_id"] and row["day_question_id"]
    numbers = (f"<span class='pill ok'>月＝第 {row['month_question_id']} 題</span> "
               f"<span class='pill ok'>日＝第 {row['day_question_id']} 題</span>"
               if ready else
               "<span class='pill warn'>認不出月與日那兩題</span>")
    status = {"draft": ("草稿", "pill idle", "顧客還填不到——要到表單維護頁按開放收件。"),
              "open": ("收件中", "pill ok", "顧客現在填得到。"),
              "closed": ("已結束", "pill", "不再收新的回覆。")}.get(
        row["status"], (row["status"], "pill", ""))
    return f"""<div class="card"><h2>{_e(tenant.name)}：生日收集表單
<span class="{status[1]}">{_e(status[0])}</span></h2>
<p class="muted">{_e(status[2])}　表單編號 {row['id']}·已收到
<b>{row['responses']}</b> 份回覆。<br>
題號要留著，因為把回覆同步成會員生日時要用到：{numbers}</p>
<div class="actions">
<a class="ghost" href="/admin/form-setup">到表單維護頁開放收件</a>
<form method="post" action="/admin/birthdays/collect">
<input type="hidden" name="tenant_id" value="{tenant.id}">
<button>把已收到的回覆同步成會員生日</button></form>
</div>
<p class="muted">同步是可以重複按的：同一個人再同步一次只是把同一組月日寫回去。
月與日只要有一邊沒填、或組合不合法（例如 2/30），那一筆會被列進「沒收進來」
而不是安靜跳過——「500 人填了表單，只有 480 人有生日」這件事必須查得出原因。</p>
</div>"""


@router.get("", response_class=HTMLResponse)
async def birthday_home(request: Request, csbot_admin: str | None = Cookie(default=None),
                        notice: str = Query(default=""), error: str = Query(default="")):
    """今天與這一週誰生日、多少人填了生日、收集表單在哪。

    今天與本週的名單走 `birthdays.birthdays_on` 一天問一次，而不是自己拼一句
    「未來七天」的 SQL。多花七次查詢換到的是：閏日的處理（平年把 2/29 併到
    2/28）、品牌牆、通路與封鎖的過濾全部只有一份實作。
    自己拼一句的話，那份 SQL 會跟 `birthdays.py` 慢慢分岔，
    而分岔的那一天是 2/28——一年只出現一次、最難查的那種錯。
    """
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return denied

    tenants = [t for t in request.app.state.tenants.all() if _allowed(actor, t.id)]
    if not tenants:
        return _page("生日祝福", _NO_SEND_NOTICE + '<div class="card">'
                     + no_brand_empty_state(
                         actor, "生日名單一定綁在某一個品牌底下，沒有品牌就沒有名單可以看。")
                     + "</div>")

    pool = request.app.state.pool
    today = birthdays.today()
    blocks = []
    for tenant in tenants:
        async with pool.acquire() as conn:
            rate = await conn.fetchrow(_FILL_RATE, tenant.id, "line")
            collect = await conn.fetchrow(_COLLECT_FORM, tenant.id, MONTH_PROMPT,
                                          DAY_PROMPT, COLLECT_SLUG)

        by_day = []
        for offset in range(WEEK_DAYS):
            day = today + _dt.timedelta(days=offset)
            by_day.append((day, await birthdays.birthdays_on(
                pool, tenant_id=tenant.id, on=day, limit=DAY_LIMIT)))

        reachable, filled = rate["reachable"], rate["filled"]
        # 分母是 0 時顯示「—」而不是 0%：0% 的意思是「有人卻沒人填」，
        # 而這裡的真相是「這個品牌還沒有任何 LINE 會員」，兩件事的下一步不同。
        percent = f"{filled * 100 // reachable}%" if reachable else "—"
        week_total = sum(len(people) for _day, people in by_day)

        stats = f"""<div class="stats">
<div class="stat"><b>{percent}</b><span>填答率</span></div>
<div class="stat"><b>{filled}</b><span>填了生日</span></div>
<div class="stat"><b>{max(reachable - filled, 0)}</b><span>還沒填</span></div>
<div class="stat"><b>{len(by_day[0][1])}</b><span>今天生日</span></div>
<div class="stat"><b>{week_total}</b><span>未來 {WEEK_DAYS} 天生日</span></div></div>"""

        today_card = f"""<div class="card"><h2>{_e(tenant.name)}：今天生日（{today}）</h2>
<p class="muted">只列 LINE 通路、而且沒有封鎖過我們的人——封鎖過的人收不到訊息，
把他們列進「今天要祝賀 12 人」只會讓那個數字每年都偏高，而偏高的數字沒有人查得出原因。<br>
只存月日的直接後果是 2/29 出生的人在平年沒有生日，所以平年的 2/28 會把他們一起列出來。</p>
<table><tr><th>暱稱</th><th>識別碼</th><th>生日</th></tr>
{_people_rows(by_day[0][1], "今天沒有人生日")}</table>
<div class="actions" style="margin-top:12px">
<a class="ghost" href="/admin/birthdays/greetings?tenant_id={tenant.id}">
產生今天的祝福名單</a></div></div>"""

        upcoming = "".join(
            f"<tr><td>{day}（{'今天' if offset == 0 else f'{offset} 天後'}）</td>"
            f"<td>{len(people)} 人</td>"
            f"<td class='muted'>"
            f"{_e('、'.join((p['display_name'] or '（沒有暱稱）') for p in people[:5]))}"
            f"{'…' if len(people) > 5 else ''}</td></tr>"
            for offset, (day, people) in enumerate(by_day))
        week_card = f"""<div class="card"><h2>{_e(tenant.name)}：未來 {WEEK_DAYS} 天</h2>
<p class="muted">用來提前準備——例如生日禮的庫存，或那一天要不要換一句文案。
每天最多列 {DAY_LIMIT} 人。</p>
<table><tr><th>日期</th><th>人數</th><th>是誰</th></tr>{upcoming}</table></div>"""

        blocks.extend([stats, _collect_card(tenant, collect), today_card, week_card])

    head = """<div class="card"><h2>生日祝福</h2>
<p class="muted">會員生日<b>只存月與日，不存年份</b>。少存的那一欄不是省空間：
年份就是年齡，而年齡一旦在資料庫裡，一定會有人拿它去做分眾、推薦、定價——
那些是與「祝你生日快樂」不同的蒐集目的。而且姓名加完整生日外洩，
等於幫別人備好了半組身分驗證答案。<br>
<b>填答率是這個功能有沒有用的唯一指標。</b>「今天有 3 個人生日」看起來像在運作，
但如果只有 5% 的人填了生日，真相是今天其實有 60 個人生日、我們只知道 3 個。</p></div>"""
    return _private_page("生日祝福",
                         _flash(notice, error) + head + _NO_SEND_NOTICE + "".join(blocks))


# --------------------------------------------------------- 一鍵建立收集表單

@router.post("/collect-form")
async def create_collection_form(request: Request,
                                 csbot_admin: str | None = Cookie(default=None)):
    """建一份「月」「日」兩題選擇題的生日收集表單。

    這支端點關掉的殘留是「要出題的人自己出兩題並記得題號」。出兩題本身不難，
    難的是**記得不能用 date 題型**——那是一個看不出後果的選擇：
    表單一樣收得到生日、members 一樣只存月日，只有 `form_responses.answers`
    裡多了年份，而沒有人會想到要去那張表找。所以這裡不給題型選項。

    建出來的是**草稿**：顧客還填不到。開放收件是另一個決定，走表單維護頁——
    與抽獎、旅程、群發一樣，建立與開放永遠分兩步。

    重複按下的處理：`forms.create_form` 對同品牌同 slug 是冪等的（回同一個 id），
    但 `forms.add_question` 不是——不擋的話，按第二次會變成四題，
    而顧客會看到「幾月」問兩次。所以先查有沒有那兩題，有就什麼都不加。
    """
    actor, tenant_id, denied = _guard_tenant(csbot_admin,
                                             (await request.form()).get("tenant_id"))
    if actor is None:
        return denied

    pool = request.app.state.pool
    try:
        form_id = await forms.create_form(
            pool, tenant_id=tenant_id, slug=COLLECT_SLUG, title=COLLECT_TITLE,
            kind=forms.SURVEY, status=forms.DRAFT)
        async with pool.acquire() as conn:
            existing = await conn.fetchrow(_COLLECT_FORM, tenant_id, MONTH_PROMPT,
                                           DAY_PROMPT, COLLECT_SLUG)
        if existing and existing["month_question_id"] and existing["day_question_id"]:
            return _back(notice=(
                f"這個品牌已經有生日收集表單了（表單 {form_id}，"
                f"月＝第 {existing['month_question_id']} 題、"
                f"日＝第 {existing['day_question_id']} 題），這次沒有重複加題。"))

        # 兩題都是 SINGLE（選擇題）。**這裡永遠不會是 forms.DATE**：
        # date 題會把完整生日含年份寫進 form_responses.answers，
        # 而那正是 sql/036「只存月日」這個決定要避免的事。
        month_id = await forms.add_question(
            pool, form_id=form_id, kind=forms.SINGLE, prompt=MONTH_PROMPT,
            options=MONTH_OPTIONS, required=True)
        day_id = await forms.add_question(
            pool, form_id=form_id, kind=forms.SINGLE, prompt=DAY_PROMPT,
            options=DAY_OPTIONS, required=True)
    except forms.FormError as exc:
        # FormError 的訊息本來就是寫給人看的，直接顯示比包一層「操作失敗」有用。
        return _back(error=str(exc))
    except Exception:
        logger.exception("建立生日收集表單失敗 tenant=%s", tenant_id)
        return _back(error="建立失敗，請看伺服器記錄。")

    logger.info("後台建立生日收集表單 tenant=%s form=%s by=%s",
                tenant_id, form_id, actor.username)
    return _back(notice=(
        f"已建立生日收集表單（草稿，表單編號 {form_id}）："
        f"月＝第 {month_id} 題、日＝第 {day_id} 題。"
        "顧客還填不到——確認內容之後到表單維護頁按開放收件。"))


# ------------------------------------------------------- 把回覆同步成生日

@router.post("/collect")
async def collect_answers(request: Request,
                          csbot_admin: str | None = Cookie(default=None)):
    """把收集表單的回覆同步成 members 的生日。

    為什麼這顆按鈕必須存在：沒有它，顧客填完表單之後那兩個數字只會停在
    `form_responses.answers` 裡，members 的生日永遠是空的，於是填答率永遠是 0%
    而今天永遠沒有人生日——一個收得到答案卻不會產生任何結果的功能，
    比沒有這個功能更難查。

    這一支不送任何訊息，只寫 `members.birth_month` / `birth_day`；
    而且是冪等的：同一個人再同步一次只是把同一組月日寫回去。
    """
    actor, tenant_id, denied = _guard_tenant(csbot_admin,
                                             (await request.form()).get("tenant_id"))
    if actor is None:
        return denied

    pool = request.app.state.pool
    async with pool.acquire() as conn:
        row = await conn.fetchrow(_COLLECT_FORM, tenant_id, MONTH_PROMPT,
                                  DAY_PROMPT, COLLECT_SLUG)
    if row is None:
        return _back(error="這個品牌還沒有生日收集表單，請先建立一份。")
    if not (row["month_question_id"] and row["day_question_id"]):
        # 題目被改過或被刪過。這裡 fail-closed 而不是猜哪一題是月：
        # 猜錯的後果是把「日」當成「月」寫進所有人的生日，
        # 而那要等到有人被祝賀了兩次錯誤的生日才會被發現。
        return _back(error="認不出這份表單裡的「月」與「日」是哪兩題，"
                           "為避免把日當成月寫進去，這次沒有同步。")

    try:
        summary = await birthdays.collect_from_form(
            pool, form_id=row["id"],
            month_question_id=row["month_question_id"],
            day_question_id=row["day_question_id"],
            source=f"form:{COLLECT_SLUG}")
    except birthdays.BirthdayError as exc:
        return _back(error=str(exc))

    logger.info("後台同步生日 tenant=%s form=%s 掃描=%s 寫入=%s by=%s",
                tenant_id, row["id"], summary["scanned"], summary["filled"],
                actor.username)
    rejected = len(summary["rejected"])
    return _back(notice=(
        f"掃了 {summary['scanned']} 份回覆，寫入 {summary['filled']} 個人的生日。"
        + (f"另外有 {rejected} 筆沒收進來（月或日沒填，或組合不合法例如 2/30）。"
           if rejected else "")))


# ------------------------------------------------------------------ 祝福名單

@router.get("/greetings", response_class=HTMLResponse)
async def greeting_list(request: Request, tenant_id: str = Query(default=""),
                        csbot_admin: str | None = Cookie(default=None)):
    """今天要祝誰生日快樂的名單。**只產生名單，不送。**

    走 `birthdays.plan_greetings`，而那一支的 `apply=True` 會被直接拒絕
    （它連送得出訊息的模組都沒有 import）。這一頁也一次都沒有傳過 apply——
    有測試用 AST 盯著這件事，因為「後台沒有送出鈕」這種保護最容易在
    某次「順手加個按鈕」的改版中消失。
    """
    actor, tid, denied = _guard_tenant(csbot_admin, tenant_id)
    if actor is None:
        return denied

    plan = await birthdays.plan_greetings(request.app.state.pool, tenant_id=tid,
                                          limit=birthdays.MAX_PAGE)

    rows = "".join(
        f"<tr><td>{_e(p['display_name'] or '（沒有暱稱）')}</td>"
        f"<td>{_e(_mask_identifier(p['external_user_id'] or ''))}</td>"
        f"<td>{p['birth_month']}/{p['birth_day']}</td></tr>"
        for p in plan.recipients) or (
        "<tr><td colspan=3><div class='empty'><b>今天沒有人要祝賀</b>"
        "<span>可能今天真的沒有人生日，也可能今天生日的人今年都已經祝過了"
        "（看下面那個數字）。</span></div></td></tr>")

    box = f"""<div class="card"><h2>今天的祝福名單（{plan.on}）</h2>
<p class="muted"><b>這是一份名單，不是一次送出。</b>打開這一頁沒有送出任何訊息、
沒有扣掉任何額度、也沒有改動任何一筆資料。<br>
要真的送出去，請把這份名單交給<b>群發</b>並由人明確指定收件人——
主動推播只有那一條路。</p>
<div class="actions">
<span class="pill ok">要祝賀 {plan.planned} 人</span>
<span class="pill idle">今年已經祝過、這次跳過 {plan.already_greeted} 人</span>
</div>
<p class="muted">「已經祝過」是比對<b>年份</b>算的，不是「最近 N 天」：
一個人一年只有一個生日，用天數窗會在閏日與跨年的邊界上出錯，
而那種錯一年只出現一次、最難查。顯示出來而不是安靜扣掉，
是因為「今天有 12 個人生日但名單只有 3 個」一定會被問，而答案要看得到。</p>
<table><tr><th>暱稱</th><th>識別碼</th><th>生日</th></tr>{rows}</table>
<div class="actions" style="margin-top:12px">
<form method="post" action="/admin/birthdays/greeting-draft">
<input type="hidden" name="tenant_id" value="{tid}">
<input type="hidden" name="on" value="{plan.on.isoformat()}">
<button>建立祝福草稿</button></form>
<a class="ghost" href="/admin/birthdays">回生日首頁</a></div>
<p class="muted">草稿的收件人存的是「這一天生日」這個條件，不是現在這份名單——
所以之後才填生日的人也會被算進去，而明年同一天也還是對的。
<b>不會送出任何訊息</b>，要發仍然得到分眾群發頁確認並審核。</p></div>"""

    logger.info("後台檢視生日祝福名單 tenant=%s 人數=%s by=%s",
                tid, plan.planned, actor.username)
    return _private_page("生日祝福名單", box + _NO_SEND_NOTICE)


# ------------------------------------------------------- 建立祝福通知草稿
#
# 名單頁在這顆按鈕之前只能看，看完要送就得人工把名字抄到群發頁去。
#
# 這顆按鈕**不送任何訊息**，它建的是一份草稿。而且草稿存的是**條件**
# （這一天生日的人）不是當下那份名單——所以隔天才送、或明年重複使用，
# 挑到的都還是「那一天生日的人」。用名單的話，明年那份名單全錯。

_GREETING_TEXT = ("{{會員姓名}}，生日快樂！🎂\n\n"
                  "謝謝您這段時間的支持，{{品牌名稱}}祝您有美好的一天。\n\n"
                  "（這是自動送出的祝福，不用特別回覆。）")


@router.post("/greeting-draft")
async def greeting_draft(request: Request,
                         csbot_admin: str | None = Cookie(default=None)):
    """替某一天生日的人建一份祝福草稿。

    日期從表單來而不是一律用今天：名單頁本來就可以看未來幾天，
    而「明天有 12 個人生日」最該做的事就是現在先把草稿建好。
    """
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return denied

    form = await request.form()
    raw_tenant = str(form.get("tenant_id") or "").strip()
    if not raw_tenant.isdigit() or not _allowed(actor, int(raw_tenant)):
        return _back(error="你的帳號沒有這個品牌的權限。")

    raw_date = str(form.get("on") or "").strip()
    try:
        on = _dt.date.fromisoformat(raw_date) if raw_date else birthdays.today()
    except ValueError:
        return _back(error=f"看不懂這個日期：{raw_date}。格式要像 2026-03-15。")

    messages = line_messages.as_request(line_messages.text_message(_GREETING_TEXT))
    try:
        campaign_id = await campaign_handoff.campaign_for_birthdays(
            request.app.state.pool, tenant_id=int(raw_tenant), on=on,
            messages=messages, created_by=getattr(actor, "username", "") or "")
    except Exception as exc:
        logger.exception("建立生日祝福草稿失敗 tenant=%s 日期=%s", raw_tenant, on)
        return _back(error=f"建立草稿失敗：{type(exc).__name__}。請看伺服器記錄。")

    logger.info("後台建立生日祝福草稿 tenant=%s 日期=%s campaign=%s by=%s",
                raw_tenant, on, campaign_id, actor.username)
    return _back(notice=(
        f"已建立 {on.month} 月 {on.day} 日的祝福草稿。"
        "收件人存的是「這一天生日」這個條件而不是當下的名單，"
        "所以之後才填生日的人也會被算進去。"
        "草稿還沒有送出——到分眾群發頁確認內容並審核之後才會發。"))
