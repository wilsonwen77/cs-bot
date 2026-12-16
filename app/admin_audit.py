"""稽核查詢：記得下來，還要查得出來。

後台一直有稽核紀錄，但唯一看得到它的地方是帳號頁上那個
`ORDER BY created_at DESC LIMIT 100` 的清單——沒有搜尋、沒有篩選、沒有分頁。
那等於「有記錄」但答不出任何一個真的會被問到的問題：

    誰看過王小明的手機號碼？
    上週三下午那個管理員動了什麼？
    這半年有沒有人動過群發？

一份查不到的稽核紀錄，在合規上跟沒有紀錄的差別很小——出事的時候，
「我們有記」與「我們查得到」是兩件完全不同的事。這一頁補的是後者。

## 為什麼是新的一頁，不是把舊清單改大

`/admin/accounts` 上那個清單回答的是「最近發生了什麼」，那是巡邏用的，
一眼掃過去就好，一百筆剛剛好。這一頁回答的是「請找出某一件事」，
是調查用的。兩種需求塞進同一個表格，結果通常是兩邊都不好用。
舊清單原封不動留著。

## 個資

稽核列本身不含電話或 Email——`app/admin_members.py` 那一支只記
「看了哪一種（電話／Email）」與「看了誰（member id）」。所以這一頁
顯示完整的 path 是安全的，而且必要：member id 正是「誰看過某某的資料」
這個問題的搜尋鍵。
"""
from __future__ import annotations

import html
import logging
import re
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Cookie, Query, Request
from fastapi.responses import HTMLResponse

from .admin import (_authed, _forbidden, _login_page, _page, _tw_time,
                    actor_from_token)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/audit")

PAGE_SIZE = 100
MAX_PAGE_SIZE = 500

# 個資敏感的 GET 讀取要留稽核：查看某顧客的往來對話，或查看顧客上傳的圖片
# （身分證／醫療照片等）。中介層據此在成功回應後補一筆稽核——這樣
# 「誰在什麼時候看了誰的什麼」查得到（工單卡 admin.py 註解稱『經稽核』，在此才成立）。
# 逐圖讀取走 /admin/media/{id}/content（<img src> 與點開全圖同一條），所以稽核它就涵蓋到
# 實際看到圖的每一次；/admin/media 清單頁本身不吐圖片位元組，不納入。
_SENSITIVE_READ_RE = re.compile(r"/admin/(?:conversations(?:/\d+)?|media/\d+/content)/?")


def is_sensitive_read(method: str, path: str) -> bool:
    return method == "GET" and _SENSITIVE_READ_RE.fullmatch(path) is not None

# 常用的動作分類。稽核的 action 欄位是 HTTP 動詞或自訂字串
# （例如 admin_members 寫的 VIEW_CONTACT:phone），所以這裡不做白名單，
# 只提供幾個常按的捷徑；真正的過濾是自由文字。
SHORTCUTS = (
    ("看個資", "VIEW_CONTACT"),
    ("群發", "/admin/campaigns"),
    ("旅程", "/admin/journeys"),
    ("知識", "/admin/knowledge"),
    ("帳號", "/admin/accounts"),
)


def _e(value) -> str:
    return html.escape("" if value is None else str(value))


def _guard(token: str | None):
    """只有 admin 進得來。

    稽核紀錄會攤開「誰在什麼時候看了哪一位顧客」，那本身就是敏感資訊——
    客服看得到自己的操作沒有意義，看得到別人的則是另一種個資外洩。
    """
    if not _authed(token):
        return None, _login_page()
    actor = actor_from_token(token)
    if actor is None or actor.role != "admin":
        return None, _forbidden()
    return actor, None


def _window(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=max(1, days))


async def _search(pool, *, who: str, what: str, days: int,
                  failures_only: bool, limit: int, offset: int) -> list[dict]:
    """查稽核。

    三個條件都用 ILIKE 而不是等值比對，理由各不相同：
        who   打「wilson」要找得到，不必記得完整帳號。
        what  同一個問題可以從動作（VIEW_CONTACT）或從路徑（/admin/members/42）
              兩邊問，而使用者不會知道自己要搜的是哪一欄——所以兩欄一起比。
        —— 代價是不會用到索引。這是刻意的取捨：稽核表一天長幾百列，
        全表掃描還在毫秒等級，而為了省那幾毫秒逼使用者輸入精確字串，
        換來的是他查不到然後放棄。真的長到痛了再加 trigram 索引。
    """
    clauses = ["created_at >= $1"]
    params: list = [_window(days)]

    if who.strip():
        params.append(f"%{who.strip()}%")
        clauses.append(f"username ILIKE ${len(params)}")
    if what.strip():
        params.append(f"%{what.strip()}%")
        clauses.append(f"(action ILIKE ${len(params)} OR path ILIKE ${len(params)})")
    if failures_only:
        # 被擋下來的操作比成功的更值得看：403 連續出現代表有人在試不該碰的東西。
        clauses.append("status_code >= 400")

    params.extend([limit, offset])
    sql = (f"SELECT username, role, action, path, status_code, ip_address, created_at"
           f"  FROM admin_audit_logs WHERE {' AND '.join(clauses)}"
           f" ORDER BY created_at DESC LIMIT ${len(params) - 1} OFFSET ${len(params)}")
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, *params)
    return [dict(r) for r in rows]


def _row(entry: dict) -> str:
    failed = entry["status_code"] >= 400
    return (f"<tr><td>{_tw_time(entry['created_at'])}</td>"
            f"<td><b>{_e(entry['username'])}</b>"
            f"<div class='muted'>{_e(entry['role'])}</div></td>"
            f"<td>{_e(entry['action'])}</td>"
            f"<td class='muted'>{_e(entry['path'])}</td>"
            f"<td><span class='pill{' warn' if failed else ' ok'}'>"
            f"{entry['status_code']}</span></td>"
            f"<td class='muted'>{_e(entry['ip_address'] or '—')}</td></tr>")


def _form(who: str, what: str, days: int, failures_only: bool) -> str:
    chips = " ".join(
        f"<a class='ghost' href='/admin/audit?what={_e(value)}&amp;days={days}'>{_e(label)}</a>"
        for label, value in SHORTCUTS)
    return f"""<div class="card"><h2>查稽核紀錄</h2>
<form method="get" action="/admin/audit">
<div class="actions">
<label><span>誰做的</span>
<input name="who" value="{_e(who)}" placeholder="帳號，可以只打一部分"></label>
<label><span>動作或路徑</span>
<input name="what" value="{_e(what)}" placeholder="例如 VIEW_CONTACT 或 /admin/members/42"></label>
<label><span>最近幾天</span>
<input name="days" type="number" min="1" max="3650" value="{days}"></label>
<label><span>只看被擋下的</span>
<input type="checkbox" name="failures_only" value="1"
 {'checked' if failures_only else ''}></label>
<button>查詢</button>
</div></form>
<p class="muted">常查的：{chips}</p>
<p class="muted">要回答「誰看過某一位顧客的聯絡方式」，在「動作或路徑」填那個人的
會員編號（例如 <code>/admin/members/42</code>）；只想看查閱個資的動作就填
<code>VIEW_CONTACT</code>。</p></div>"""


@router.get("", response_class=HTMLResponse)
async def audit_search(request: Request,
                       csbot_admin: str | None = Cookie(default=None),
                       who: str = Query(default=""),
                       what: str = Query(default=""),
                       days: int = Query(default=30),
                       failures_only: bool = Query(default=False),
                       page: int = Query(default=1)):
    actor, denied = _guard(csbot_admin)
    if actor is None:
        return denied

    days = max(1, min(days, 3650))
    page = max(1, page)
    limit = min(PAGE_SIZE, MAX_PAGE_SIZE)
    # 多查一列，用來判斷「還有沒有下一頁」。這比再下一句 count(*) 便宜，
    # 而使用者要的答案只是「還有沒有」，不是「總共幾筆」。
    rows = await _search(request.app.state.pool, who=who, what=what, days=days,
                         failures_only=failures_only, limit=limit + 1,
                         offset=(page - 1) * limit)
    has_more = len(rows) > limit
    rows = rows[:limit]

    if rows:
        body = ("<table><tr><th>時間</th><th>誰</th><th>動作</th><th>路徑</th>"
                "<th>結果</th><th>來源 IP</th></tr>"
                + "".join(_row(r) for r in rows) + "</table>")
    else:
        body = ("<div class='empty'><b>這段期間沒有符合的紀錄</b>"
                "<span>先把天數放大再試一次——預設只看最近 30 天，"
                "而稽核紀錄從系統啟用那天就開始累積了。</span></div>")

    nav = []
    if page > 1:
        nav.append(f"<a class='ghost' href='/admin/audit?who={_e(who)}&amp;what={_e(what)}"
                   f"&amp;days={days}&amp;page={page - 1}'>上一頁</a>")
    if has_more:
        nav.append(f"<a class='ghost' href='/admin/audit?who={_e(who)}&amp;what={_e(what)}"
                   f"&amp;days={days}&amp;page={page + 1}'>下一頁</a>")
    pager = f"<div class='actions' style='margin-top:12px'>{''.join(nav)}</div>" if nav else ""

    # 查稽核本身也要留下稽核（由 main.py 的中介層負責記 GET 以外的動作，
    # 這裡補一筆 log）：能查全站操作紀錄的人，自己被查的時候也該有紀錄。
    logger.info("查詢稽核紀錄 by=%s who=%r what=%r days=%s failures_only=%s",
                actor.username, who, what, days, failures_only)

    return _page("稽核查詢",
                 _form(who, what, days, failures_only)
                 + f"<div class='card'><h2>第 {page} 頁</h2>{body}{pager}</div>")
