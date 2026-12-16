"""表單與標籤的後台維護頁：把「只有工程師按得到」的兩個功能交回給使用者。

存在理由：`app/forms.py`（四種範本的表單引擎、含候補名單）與
`app/member_tags.py`（標籤與自動貼標規則）兩個模組都已經跑得動，
`app/admin_members.py` 也已經有唯讀的結果頁——但沒有任何介面可以
**建立**一份表單、**開關**收件、**加**一題、或**建立**一個標籤。
只能用 Python 呼叫函式的功能，對使用者而言等於不存在：
資料表建好了、統計畫面做好了，而永遠不會有第一份表單被建出來。

## 為什麼 prefix 是 /admin/form-setup 而不是 /admin/forms

`/admin/forms` 與 `/admin/forms/{form_id}` 已經被 `app/admin_members.py`
的唯讀結果頁佔用了。若在這裡再宣告一次同名路徑，先掛載的那個 router 會贏，
而「贏的是哪一個」取決於 `app/main.py` 的 include 順序——那是一個
改一行掛載順序就會讓另一頁消失、而且沒有任何錯誤訊息的失敗模式。
更糟的是 `/admin/forms/manage` 這種靜態路徑會先撞上 `/{form_id}`，
FastAPI 拿 "manage" 去轉 int 失敗，使用者看到的是一頁 422 而不是任何線索。
所以這一組頁面自己開一個不會相撞的 prefix，再從畫面上互相連過去；
兩邊的分工是：**form-setup 負責「維護」，forms 負責「看結果」**。

## 這一檔最重要的一個判斷：表單有人填過之後，題目只准加、不准刪也不准改

已經收到的回覆是照**當時那一版**題目填的。`form_responses.answers` 是一份
{"題目id": 答案} 的對照表，所以一份答案能不能被讀懂，完全取決於那個
題目 id 現在還指向不指向同一道題。三種動作對這件事的破壞程度完全不同：

  加一題    不會破壞任何既有答案。舊回覆只是沒有這一題的 key，而
            `forms.results` 本來就逐題回報 `answered` 人數——少掉的那些人
            會誠實地顯示在「N 人作答」的差額裡，不會被藏起來。
  刪一題    會讓舊答案變成孤兒。`forms.results` 對找不到題目的答案是
            `continue`（它的註解寫得很清楚：沒有地方可以放，就跳過），
            所以那些答案不會報錯、不會出現、也不會有人發現它們消失了。
  改一題    最危險，因為它**不會出錯**。答案照樣對得上題目 id，只是題目的
            文字或選項已經換了一套——統計數字看起來完全正常，而它回答的
            是一個沒有人被問過的問題。

考慮過的三種做法與取捨：

  (a) 有回覆就全鎖    太嚴。「我忘了問一題」是真實而且安全的需求，
                      而把它一起擋掉，人只會去開第二份表單，
                      於是同一場活動的統計散成兩份要自己加總。
  (b) 只准加不准刪改  **本檔採用**。守住的不變式只有一句：
                      *一份答案的題目 id，永遠指向當初問他的那一道題。*
                      加題不違反它，刪與改違反它，所以界線就畫在這裡。
  (c) 改了就開新版本  需要一張這一刀不能新增的 form_versions，而且會把
                      「這場活動報名幾人」拆成兩個要人工相加的數字——
                      那正是最容易加錯的一種數字。

實作上這條界線不是靠「畫面上不顯示按鈕」，而是寫進 SQL 的 WHERE：
見 `_DELETE_QUESTION` 與 `_DELETE_FORM` 的 `NOT EXISTS`。按鈕只是畫面，
POST 是誰都能自己發的；而「先 SELECT 數一次再 DELETE」中間那一瞬間，
剛好有人按下送出的話，那份回覆就跟著題目一起沒了。
零回覆的表單則不受限：那時要改一題的方法是刪掉再加一次，
因為沒有任何答案指向它——這也是本檔刻意不提供「修改題目」的原因，
一道題的內容只有一種改法，而它在第一份答案進來的那一刻就被封死。

## 版面

沿用 admin.py 的既有元件（_page / card / pill / empty / stats / actions /
table / grid / danger / ghost / muted），不自己發明一套：後台是同一個系統，
使用者不該在切換頁面時覺得自己換了一個產品。
"""
from __future__ import annotations

import html
import json
import logging
from urllib.parse import quote

from fastapi import APIRouter, Cookie, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import forms as forms_model, member_tags
from .admin import (_allowed, _authed, _forbidden, _login_page, _page,
                    _tw_time, actor_from_token)

logger = logging.getLogger(__name__)

# 見檔頭「為什麼 prefix 是 /admin/form-setup」。
router = APIRouter(prefix="/admin/form-setup")

# 四種範本在畫面上叫什麼，以及一句「什麼時候該選它」。
# 只給中文名稱不夠：survey 與 poll 對第一次用的人來說是同一件事，
# 而選錯的代價是一份問卷做完才發現統計畫面不是想要的那種。
FORM_KINDS = (
    (forms_model.SURVEY, "問卷", "多題、不限人數。想知道大家怎麼想的時候用。"),
    (forms_model.POLL, "投票", "通常一題單選，重點在票數分佈。"),
    (forms_model.SIGNUP, "活動報名", "有名額；額滿的人自動進候補，不會被退件。"),
    (forms_model.APPOINTMENT, "預約", "日期加時段，名額就是每個時段的容量。"),
)

# 題型。第三欄是「這一題還要填什麼」，決定表單上顯示哪一組額外欄位——
# 寫成資料而不是一串 if：新增題型時只會有一個地方要改，
# 而分散在三處的話，漏改的那一處會安靜地產生一題沒有選項的選擇題。
QUESTION_KINDS = (
    (forms_model.SINGLE, "單選", "options"),
    (forms_model.MULTI, "多選", "options"),
    (forms_model.RATING, "數字級距（評分）", "rating"),
    (forms_model.TEXT, "文字", ""),
    (forms_model.DATE, "日期", ""),
    (forms_model.TIME, "時間", ""),
)

# 狀態 → （人看得懂的字, CSS class）。顏色是語意不是裝飾：
# 收件中是綠色（現在真的有人填得到），草稿與已結束都是「不會有人填得到」用預設色。
FORM_STATUS = {
    forms_model.DRAFT: ("草稿", "pill"),
    forms_model.OPEN: ("收件中", "pill ok"),
    forms_model.CLOSED: ("已結束", "pill"),
}

# 標籤分類的中文。key 直接用 member_tags 的常數而不是自己打一次字串——
# 打錯字的話畫面會安靜地顯示英文代碼，而沒有人看得出那是筆誤還是新分類。
TAG_CATEGORIES = (
    (member_tags.MANUAL, "手動"),
    (member_tags.CAMPAIGN, "活動"),
    (member_tags.INTEREST, "產品興趣"),
    (member_tags.BEHAVIOUR, "消費行為"),
    (member_tags.SUPPORT, "客服"),
    (member_tags.RISK, "風險"),
    (member_tags.BASIC, "基礎"),
)

# 一頁最多列幾份表單／幾個標籤。理由同 admin_members._FORM_LIST 的 LIMIT 200：
# 沒有上限的清單在資料長起來之後會把後台拖垮，而且沒有人會捲到第 300 筆。
LIST_LIMIT = 200
TAG_LIMIT = 500


# ------------------------------------------------------------------ 小工具
def _e(value) -> str:
    """所有進到 HTML 的東西都走這裡。

    這幾頁顯示的幾乎全是使用者自己打的字（表單標題、題目、選項、標籤名稱），
    而題目與選項之後會原樣出現在顧客的畫面上。少 escape 一處就是一個儲存型 XSS。
    """
    return html.escape("" if value is None else str(value))


def _confirm(message: str) -> str:
    """產生一個 onsubmit 確認。

    先做 JS 字串轉義再做 HTML 轉義，順序不能反：反過來的話
    HTML 解碼還原出來的單引號會提前結束 JS 字串，變成一個注入點。

    為什麼不從 app/admin_members.py import 它的同名函式：那是另一個模組的
    私有函式，跨功能模組互相拿私有工具會讓兩邊沒辦法各自改。
    代價是這個轉義順序有兩份，而那是這裡唯一會出事的地方——
    所以 tests/test_admin_forms.py 直接斷言兩份的輸出一致，
    讓「漂移」在測試裡變紅，而不是在某一天變成注入點。
    """
    safe = message.replace("\\", "\\\\").replace("'", "\\'")
    return f"onsubmit=\"return confirm('{html.escape(safe, quote=True)}')\""


def _json_value(value, fallback):
    """asyncpg 沒註冊 JSONB codec 時回字串、有註冊時回 Python 物件，兩種都要吃。

    理由與 forms._decode_json 同一條：選項若以字串 '["A","B"]' 的形態流進來，
    後面每一個「逐項顯示」都會變成逐字元顯示。這個模組不該對呼叫端的
    連線池設定有意見，所以在邊界上解一次。
    """
    if isinstance(value, (str, bytes)):
        try:
            return json.loads(value)
        except ValueError:
            return fallback
    return fallback if value is None else value


def _changed(result: str) -> bool:
    """asyncpg 的 execute 回的是 'DELETE 1' / 'UPDATE 0' 這種字串。

    回 False 代表 WHERE 沒有對到任何一列——在這一檔裡，那從來不是
    「沒事發生」，而是「守門條件擋下來了」，所以每個呼叫點都要把它翻成一句話。
    """
    return result.rsplit(" ", 1)[-1] != "0"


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
    query = "?error=" + quote(error) if error else \
            "?notice=" + quote(notice) if notice else ""
    return RedirectResponse("/admin/form-setup" + query, status_code=303)


def _to_form(form_id: int, notice: str = "", error: str = "") -> RedirectResponse:
    query = "?error=" + quote(error) if error else \
            "?notice=" + quote(notice) if notice else ""
    return RedirectResponse(f"/admin/form-setup/forms/{form_id}{query}", status_code=303)


def _positive_int(raw: str, label: str) -> int | None:
    """空的＝不設限；填了就一定要是正整數。

    不做「看不懂就當沒填」：使用者打了「五十人」而我們安靜地當成不限名額，
    他會以為活動有限額，然後來了兩百個人。
    """
    text = (raw or "").strip()
    if not text:
        return None
    if not text.isdigit() or int(text) <= 0:
        raise forms_model.FormError(f"{label}要填正整數，收到的是「{text}」；不設限請留空。")
    return int(text)


# ------------------------------------------------------------------ 權限
def _guard(csbot_admin: str | None):
    """回 (actor, 錯誤回應)，兩者必有一個是 None。

    抽成一個函式的理由與 admin_members._guard 相同：這段「沒登入給登入頁、
    登入了但沒有 actor 給 403」要在八個端點裡各寫一次，而寫錯一次就是一個 IDOR。
    """
    if not _authed(csbot_admin):
        return None, _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return None, _forbidden()
    return actor, None


def _allowed_tenants(request: Request, actor) -> list:
    return [t for t in request.app.state.tenants.all() if _allowed(actor, t.id)]


async def _form_tenant(request: Request, form_id: int) -> int | None:
    """這份表單屬於哪個品牌。

    這一句是防 IDOR 的關鍵：form_id 是流水號，網址上改個數字就是別家的表單。
    所以順序必須是**先查出這一列屬於哪個品牌，再比對 actor 的權限**——
    反過來（信任表單欄位裡送上來的 tenant_id）等於讓對方自己宣告他有權限。
    """
    async with request.app.state.pool.acquire() as conn:
        return await conn.fetchval("SELECT tenant_id FROM forms WHERE id = $1", form_id)


async def _owned_form(request: Request, csbot_admin: str | None, form_id: int):
    """單份表單的共同關卡：登入 → 找得到 → 是你家品牌的。

    回 (actor, tenant_id, None) 或 (None, None, 錯誤回應)。
    五個以 form_id 定址的端點都走這一支，因為「每個端點各抄一次權限檢查」
    正是 2026-09-01 稽核在 tenants/save 抓到 IDOR 的形狀。
    「不存在」與「不是你的」刻意回同一個 _forbidden()：分得出來的話，
    這個端點就變成一台用連號 id 掃出別家品牌有幾份表單的探測器。
    """
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return None, None, denied
    tenant_id = await _form_tenant(request, form_id)
    if tenant_id is None or not _allowed(actor, tenant_id):
        return None, None, _forbidden()
    return actor, tenant_id, None


# --------------------------------------------------------------------- SQL
# 題數與回覆數一起查出來，因為清單頁要靠這兩個數字說話：
# 「0 題」的表單開不了（見 _SET_STATUS），「有回覆」的表單刪不掉也刪不了題。
# 兩個數字都用子查詢而不是 JOIN + GROUP BY：兩個不同的計數用 GROUP BY 會互相
# 放大（一份表單 3 題 5 回覆會數成 15），而那種錯看起來只是「數字有點大」。
_FORM_LIST = """
    SELECT f.id, f.tenant_id, f.slug, f.title, f.kind, f.status, f.capacity,
           f.completion_tag_slug, f.created_at,
           (SELECT count(*)::int FROM form_questions q WHERE q.form_id = f.id) AS questions,
           (SELECT count(*)::int FROM form_responses r WHERE r.form_id = f.id) AS responses
      FROM forms f
     WHERE f.tenant_id = ANY($1::int[])
     ORDER BY f.created_at DESC
     LIMIT {limit}
"""

_FORM_ROW = """
    SELECT f.id, f.tenant_id, f.slug, f.title, f.kind, f.status, f.capacity,
           f.completion_tag_slug, f.created_at,
           (SELECT count(*)::int FROM form_responses r WHERE r.form_id = f.id) AS responses
      FROM forms f WHERE f.id = $1
"""

_QUESTIONS = """
    SELECT id, position, kind, prompt, options, required
      FROM form_questions WHERE form_id = $1 ORDER BY position
"""

# 標籤清單。這裡直接下 SQL 而不是在 member_tags.py 加一支列表函式：
# app/admin_members.py 讀標籤選項時走的就是同樣的直查（「SELECT slug, name
# FROM member_tags WHERE tenant_id = $1」），而 member_tags.py 是別的寫者的檔案，
# 為了一句唯讀查詢去動它，換來的是一個多寫者衝突。
# 人數用子查詢：貼在誰身上是 member_tag_links 的事，而 LEFT JOIN + GROUP BY
# 會讓「還沒貼給任何人」的標籤在某些寫法下整個消失，那正是最需要被看到的一種。
_TAG_LIST = """
    SELECT t.id, t.tenant_id, t.slug, t.name, t.category, t.is_system, t.is_active,
           (SELECT count(*)::int FROM member_tag_links l WHERE l.tag_id = t.id) AS members
      FROM member_tags t
     WHERE t.tenant_id = ANY($1::int[])
     ORDER BY t.tenant_id, t.category, t.slug
     LIMIT {limit}
"""

# 開放收件的前提：至少有一題。
# 為什麼把它寫進 UPDATE 的 WHERE 而不是先查再改：沒有題目的表單一旦開放，
# 先看到連結的人會送出一份空回覆（forms.submit 會拒絕，但顧客看到的是一則錯誤），
# 而 forms.py 的註解已經說過——那份回覆之後永遠分不出是「答錯」還是「當時沒那一題」。
# $2 不是 'open' 時條件恆真，所以關閉與退回草稿永遠做得到；
# 影響 0 列就只有一種意思：想開一份沒有題目的表單。
_SET_STATUS = """
    UPDATE forms SET status = $2
     WHERE id = $1
       AND ($2 <> 'open'
            OR EXISTS (SELECT 1 FROM form_questions q WHERE q.form_id = $1))
"""

# ⚠️ 這兩句的 NOT EXISTS 是整個模組的保護，理由見檔頭。
#
# 為什麼寫進 WHERE 而不是「先數一次回覆再刪」：
#     先數再刪之間有一個空隙，而那個空隙剛好是報名最擠的時候——
#     有人在這一瞬間按下送出，我們就把他的回覆連同題目一起刪掉了，
#     而且刪得非常安靜（沒有錯誤、沒有紀錄、統計數字只是少一點）。
#     寫進同一句 SQL 之後，「有沒有回覆」與「刪不刪」是同一個原子動作，
#     不存在那個空隙。
# 影響 0 列的意思也因此只有一種：這份表單已經有人填過了。
_DELETE_QUESTION = """
    DELETE FROM form_questions
     WHERE id = $1 AND form_id = $2
       AND NOT EXISTS (SELECT 1 FROM form_responses r WHERE r.form_id = $2)
"""

_DELETE_FORM = """
    DELETE FROM forms
     WHERE id = $1
       AND NOT EXISTS (SELECT 1 FROM form_responses r WHERE r.form_id = $1)
"""


# ------------------------------------------------------------------ 首頁
@router.get("", response_class=HTMLResponse)
async def setup_home(request: Request, notice: str = Query(default=""),
                     error: str = Query(default=""),
                     csbot_admin: str | None = Cookie(default=None)):
    """表單與標籤的維護首頁：列出來、建新的。

    兩件事放同一頁而不是兩頁，是因為它們在使用上是連著的：
    建表單時要選「完成後自動貼哪個標籤」，而那個標籤必須先存在。
    分成兩頁的話，第一次用的人會在建表單的下拉選單裡看到一片空白，
    然後不知道該去哪裡補。
    """
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return denied
    tenants = _allowed_tenants(request, actor)
    names = {t.id: t.name for t in tenants}
    if not names:
        return _page("表單與標籤", "<div class='card'><div class='empty'>"
                                   "<b>你還沒有被指派任何品牌</b>"
                                   "<span>表單與標籤都一定綁在某一個品牌底下，"
                                   "所以沒有授權品牌就沒有東西可以建。<br>"
                                   "請管理員在「帳號與稽核」指派——那一頁只有管理員開得了，所以這裡不放連結。"
                                   "</span></div></div>")

    async with request.app.state.pool.acquire() as conn:
        forms = [dict(r) for r in await conn.fetch(
            _FORM_LIST.format(limit=LIST_LIMIT), list(names))]
        tags = [dict(r) for r in await conn.fetch(
            _TAG_LIST.format(limit=TAG_LIMIT), list(names))]

    open_count = sum(1 for f in forms if f["status"] == forms_model.OPEN)
    stats = (f"<div class='stats'>"
             f"<div class='stat'><b>{len(forms)}</b><span>表單總數</span></div>"
             f"<div class='stat'><b>{open_count}</b><span>正在收件</span></div>"
             f"<div class='stat'><b>{len(tags)}</b><span>標籤總數</span></div></div>")

    kind_names = {value: label for value, label, _hint in FORM_KINDS}

    def form_row(f: dict) -> str:
        label, cls = FORM_STATUS.get(f["status"], (f["status"], "pill"))
        # 「0 題」要看得出來，因為它是唯一開不了的原因（見 _SET_STATUS）。
        questions = (f"{f['questions']} 題" if f["questions"]
                     else "<span class='pill warn'>還沒有題目</span>")
        # 有回覆時就地講出「題目鎖住了」，而不是等使用者點進去找不到刪除鈕。
        locked = ("<span class='pill'>題目已鎖定</span>" if f["responses"]
                  else "<span class='muted'>可自由增刪題目</span>")
        seats = ("<span class='muted'>不限名額</span>" if f["capacity"] is None
                 else f"{f['capacity']} 個名額")
        return (f"<tr><td><a href='/admin/form-setup/forms/{f['id']}'>"
                f"<b>{_e(f['title'])}</b></a>"
                f"<div class='muted'>{_e(f['slug'])}</div></td>"
                f"<td>{_e(names.get(f['tenant_id'], ''))}</td>"
                f"<td>{_e(kind_names.get(f['kind'], f['kind']))}</td>"
                f"<td><span class='{cls}'>{_e(label)}</span></td>"
                f"<td>{questions}<div class='meta-chips'>{locked}</div></td>"
                f"<td>{f['responses']}</td><td>{seats}</td>"
                f"<td><a href='/admin/forms/{f['id']}'>看結果</a></td></tr>")

    form_body = "".join(form_row(f) for f in forms) or (
        "<tr><td colspan='8'><div class='empty'><b>還沒有任何表單</b>"
        "<span>問卷、投票、活動報名、預約是同一套引擎的四種範本。<br>"
        "用下面那張表建第一份——建出來是<b>草稿</b>，沒有人填得到，"
        "要先加完題目才開得起來。</span></div></td></tr>")

    def tag_row(t: dict) -> str:
        system = " <span class='pill'>系統</span>" if t["is_system"] else ""
        # 退役的標籤在這張清單上**留著**，只加註記。它跟下面那個下拉不同：
        # 這裡回答的是「這個品牌有哪些標籤」，而退役不是刪除——已經貼在人身上的
        # 那些原封不動，舊分眾照樣撈得到他們。清單上藏起來的話，
        # 客服會照著一份缺一塊的檔案判斷，然後答不出顧客「我為什麼收到這封信」。
        retired = "" if t.get("is_active", True) else " <span class='pill'>已退役</span>"
        return (f"<tr><td><b>{_e(t['name'] or t['slug'])}</b>{system}{retired}"
                f"<div class='muted'>{_e(t['slug'])}</div></td>"
                f"<td>{_e(names.get(t['tenant_id'], ''))}</td>"
                f"<td>{_e(dict(TAG_CATEGORIES).get(t['category'], t['category']))}</td>"
                f"<td>{t['members']}</td></tr>")

    tag_body = "".join(tag_row(t) for t in tags) or (
        "<tr><td colspan='4'><div class='empty'><b>這些品牌還沒有任何標籤</b>"
        "<span>標籤是分眾撈人的依據——沒有標籤，群發就只能發給「全部會員」。<br>"
        "先建一個（例如「九月活動報名」），表單就能設定成填完自動貼上它。</span>"
        "</div></td></tr>")

    # 2026-09-11 團隊：「表單設定 我看不懂」。頁首先講「這頁拿來做什麼、照什麼順序做」，
    # 規則細節收進下拉；原本的說明文字一字不刪，只是不再一開頁就佔掉半個畫面。
    return _page("表單與標籤", f"""
{_flash(notice, error)}
<div class="card"><h2>表單與標籤</h2>
<p class="muted">在這裡做<b>給顧客填的表單</b>——問卷、投票、活動報名、預約四種；
也管理<b>會員標籤</b>，填完表單的人可以自動貼上標籤，之後群發就能只發給這群人。</p>
<details class="help-fold"><summary>第一次用？照這三步</summary>
<ol><li>（可選）到頁面最下面的標籤卡片新增一個標籤，例如「九月講座報名」。</li>
<li>在下方的新表單卡片選品牌、範本，建出來是<b>草稿</b>，顧客還看不到。</li>
<li>點表單標題進去加題目，加完按「開始收件」；結果在「看結果」。</li></ol>
<p>問卷、投票、活動報名、預約共用同一套引擎，所以列在同一頁。
點標題進去加題目、開關收件；「看結果」是唯讀的統計畫面。<br>
<b>一份表單有人填過之後，題目就只能加、不能刪也不能改</b>——已經收到的答案是照
當時那一版題目填的，改掉題目會讓那些答案對到一道沒有人被問過的問題。</p></details>
<div class="actions"><a href="/admin/forms">表單結果總覽</a>
<a href="/admin/members">會員清單</a></div></div>
{stats}
<div class="card"><h2>表單</h2>
<table><tr><th>表單</th><th>品牌</th><th>類型</th><th>狀態</th><th>題目</th>
<th>回覆數</th><th>名額</th><th></th></tr>{form_body}</table></div>

{_new_form_card(tenants, tags)}

<div class="card"><h2>標籤</h2>
<p class="muted">標籤決定分眾撈不撈得到一個人，也決定表單填完之後要把人歸到哪一群。
代稱（slug）建立後就是程式與表單設定用的鍵，會被轉成小寫；名稱可以隨時改成中文。</p>
<table><tr><th>標籤</th><th>品牌</th><th>分類</th><th>已貼給幾人</th></tr>{tag_body}</table></div>

{_new_tag_card(tenants)}""")


def _tenant_options(tenants) -> str:
    return "".join(f"<option value='{t.id}'>{_e(t.name)}（{_e(t.slug)}）</option>"
                   for t in tenants)


def _new_form_card(tenants, tags) -> str:
    """建立表單的表單。

    刻意只收「建立一份草稿」必要的欄位：品牌、代稱、標題、範本、名額、完成標籤。
    開放與截止時間沒有放進來——收不收件在這一版由狀態按鈕控制，
    多一組時間欄位就多一種「填了但時區想錯」的失敗方式，而那種錯要到
    截止那一刻才會被發現。
    """
    kinds = "".join(
        f"<option value='{value}'>{_e(label)}──{_e(hint)}</option>"
        for value, label, hint in FORM_KINDS)
    # 退役的標籤不進這個下拉。退役承諾的是「不要再貼新的」——上面那張清單
    # 仍然列得出它們（見 tag_row），因為那張表回答的是「有哪些標籤」，
    # 而這個下拉問的是「這份新表單填完要貼哪一個」，那是**貼新的**。
    # 兩個問題不同，同一份資料在兩個地方就該有不同的答案。
    pickable = [t for t in tags if t.get("is_active", True)]
    # 依品牌分組。一份表單只屬於一個品牌，而這份清單來自「這個人看得到的
    # 所有品牌」——不分組的話，兩個品牌各有一個「九月活動」在下拉裡長得
    # 一模一樣，選錯了要等到活動辦完、標籤還是空的才會有人發現。
    # 為什麼不是「選了品牌就只剩那個品牌的標籤」：那要 JS，而這個檔案
    # 刻意不用 JS（見 tests/test_admin_forms.py 的 no-JS 那條）。
    # 所以這裡做的是讓每個標籤自己說出它屬於誰；真正擋下來的是
    # forms.create_form 的品牌檢查——畫面只負責讓人不必用猜的。
    tag_options = "".join(
        f"<optgroup label='{_e(tenant.name)}'>"
        + "".join(f"<option value='{_e(t['slug'])}'>{_e(t['name'] or t['slug'])}"
                  f"（{_e(t['slug'])}）</option>"
                  for t in pickable if t["tenant_id"] == tenant.id)
        + "</optgroup>"
        for tenant in tenants
        if any(t["tenant_id"] == tenant.id for t in pickable))
    tag_field = (f"<label><span>填完自動貼的標籤（可留空）</span>"
                 f"<select name='completion_tag_slug'><option value=''>不貼標籤</option>"
                 f"{tag_options}</select>"
                 f"<span class='muted'>只能選<b>上面那個品牌</b>底下的標籤。"
                 f"選到別家品牌的會被擋下來，表單不會被建立。</span></label>"
                 ) if pickable else (
        # 兩種空法要分開講。「一個都沒有」的下一步是去建一個；
        # 「全被退役了」的下一步是去恢復一個，而叫他再建一個只會多出一個
        # 意思相同、代號不同的標籤——然後既有的分眾兩邊都撈不齊。
        "<label><span>填完自動貼的標籤</span>"
        "<span class='muted'>"
        + ("這些品牌的標籤都退役了。到「標籤管理」恢復一個，"
           "之後回到這裡就會出現在選單裡。" if tags else
           "這些品牌還沒有標籤。先在下面建一個，"
           "之後回到這裡就會出現在選單裡。")
        + "</span></label>")

    return f"""<div class="card"><h2>建立表單</h2>
<p class="muted">建出來一定是<b>草稿</b>：沒有人填得到，也不會有任何連結生效。
加完題目之後再按「開始收件」——沒有題目的表單開不起來，
因為收到的回覆會是空的，而且永遠說不清當時問了什麼。</p>
<form method="post" action="/admin/form-setup/forms">
<div class="grid">
<label><span>品牌</span><select name="tenant_id" required>
<option value="">請選擇</option>{_tenant_options(tenants)}</select></label>
<label><span>代稱 slug（程式與連結用，建立後別再改）</span>
<input name="slug" maxlength="60" placeholder="例如 sep-signup"></label>
<label><span>標題（後台與顧客看到的字）</span>
<input name="title" maxlength="120" placeholder="例如 九月保養講座報名"></label>
<label><span>範本</span><select name="kind">{kinds}</select></label>
<label><span>名額（留空＝不限）</span>
<input name="capacity" size="6" placeholder="留空＝不限名額"></label>
{tag_field}
</div>
<div class="actions" style="margin-top:12px"><button>建立草稿</button>
<span class="muted">名額只對報名與預約有意義；額滿的人會進候補，不會被退件。</span>
</div></form></div>"""


def _new_tag_card(tenants) -> str:
    categories = "".join(f"<option value='{value}'>{_e(label)}</option>"
                         for value, label in TAG_CATEGORIES)
    return f"""<div class="card"><h2>建立標籤</h2>
<p class="muted">同一個品牌用同一個代稱重複建立不會出錯、也不會蓋掉既有的名稱——
它會回到原本那一個。所以這裡沒有「已存在」的錯誤，只有「已經有了」。</p>
<form method="post" action="/admin/form-setup/tags">
<div class="grid">
<label><span>品牌</span><select name="tenant_id" required>
<option value="">請選擇</option>{_tenant_options(tenants)}</select></label>
<label><span>代稱 slug（會轉成小寫）</span>
<input name="slug" maxlength="60" placeholder="例如 sep-signup"></label>
<label><span>名稱（顯示用，可用中文）</span>
<input name="name" maxlength="60" placeholder="例如 九月講座報名"></label>
<label><span>分類</span><select name="category">{categories}</select></label>
</div>
<div class="actions" style="margin-top:12px"><button>建立標籤</button></div>
</form></div>"""


# -------------------------------------------------------------- 建立表單
@router.post("/forms")
async def create_form(request: Request,
                      csbot_admin: str | None = Cookie(default=None)):
    """建立一份草稿表單。

    tenant_id 是從表單欄位送上來的，所以它是外部輸入：一定要對 actor 的權限
    比對過才能用（見 admin_campaigns.create_campaign 的同一道關卡）。
    沒有這一關，任何登入者都能在別家品牌底下建一份表單。
    """
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return denied
    raw = await request.form()

    tenant_text = str(raw.get("tenant_id", "") or "").strip()
    if not tenant_text.isdigit() or not _allowed(actor, int(tenant_text)):
        # 沒選品牌與選了別家品牌回同一個結果：分開回應的話，
        # 這支端點就變成一台探測「有哪些品牌存在」的工具。
        return _forbidden()
    tenant_id = int(tenant_text)

    try:
        capacity = _positive_int(str(raw.get("capacity", "") or ""), "名額")
        slug = str(raw.get("slug", "") or "").strip()
        # create_form 對同品牌同 slug 是冪等的：重複建立會回到既有那一份，
        # 而且不會覆蓋標題。這裡先查一次，只為了把結果講成一句人話——
        # 否則使用者會以為自己建了新的一份，然後對著舊表單的舊題目納悶。
        # 先查再建之間的空隙不需要處理：真的撞上了，create_form 的冪等
        # 會讓兩邊都拿到同一個 id，而使用者被送到的正是那份表單的編輯頁。
        async with request.app.state.pool.acquire() as conn:
            existing = await conn.fetchval(
                "SELECT id FROM forms WHERE tenant_id = $1 AND slug = $2",
                tenant_id, slug.lower())
        if existing:
            return _to_form(existing, error=(
                f"代稱「{slug}」在這個品牌底下已經有一份表單了，"
                "已經帶你到那一份。要另開一份請換一個代稱。"))

        form_id = await forms_model.create_form(
            request.app.state.pool,
            tenant_id=tenant_id,
            slug=slug,
            title=str(raw.get("title", "") or "").strip() or None,
            kind=str(raw.get("kind", "") or forms_model.SURVEY),
            capacity=capacity,
            completion_tag_slug=str(raw.get("completion_tag_slug", "") or "") or None,
        )
    except ValueError as exc:
        # FormError 是 ValueError 的子類，訊息本身就是給使用者看的一句話
        # （「表單類型只能是…」「名額要是正整數…」），原樣轉出去比「操作失敗」有用。
        return _home(error=str(exc))

    logger.info("後台建立表單 form=%s tenant=%s by=%s",
                form_id, tenant_id, actor.username)
    return _to_form(form_id, notice="草稿已建立。接下來加題目，加完再開始收件。")


# -------------------------------------------------------------- 單份表單
@router.get("/forms/{form_id}", response_class=HTMLResponse)
async def edit_form(form_id: int, request: Request, notice: str = Query(default=""),
                    error: str = Query(default=""),
                    csbot_admin: str | None = Cookie(default=None)):
    """單份表單的編輯頁：看題目、加題目、開關收件。

    這一頁把「已經有人填過」這件事講到不能再明顯，因為它決定了
    這一頁一半的按鈕在不在（見檔頭的判斷）。使用者按不到刪除鈕時，
    畫面上必須同時說得出**為什麼**，否則他會以為系統壞了。
    """
    actor, tenant_id, denied = await _owned_form(request, csbot_admin, form_id)
    if denied is not None:
        return denied

    async with request.app.state.pool.acquire() as conn:
        row = await conn.fetchrow(_FORM_ROW, form_id)
        if row is None:
            # 查到品牌之後、讀資料之前這份表單被刪掉了。極罕見，
            # 但 dict(None) 會炸成一頁 500，而 500 對使用者什麼都沒說。
            return _forbidden()
        form = dict(row)
        questions = [dict(q) for q in await conn.fetch(_QUESTIONS, form_id)]
        # 只撈**這份表單自己品牌**的標籤。這一頁跟首頁不一樣：首頁的下拉還不知道
        # 使用者要建在哪個品牌底下，這裡已經知道了，所以這個下拉是真的過濾過的，
        # 別家品牌的標籤連出現的機會都沒有。
        tags = [dict(r) for r in await conn.fetch(
            _TAG_LIST.format(limit=TAG_LIMIT), [tenant_id])]

    locked = form["responses"] > 0
    label, cls = FORM_STATUS.get(form["status"], (form["status"], "pill"))
    kind_label = dict((v, l) for v, l, _h in FORM_KINDS).get(form["kind"], form["kind"])

    lock_note = (
        f"<div class='card' style='border-color:var(--st-danger)'>"
        f"<h2>題目已鎖定（已經有 {form['responses']} 份回覆）</h2>"
        f"<p class='muted'>已經收到的答案是照<b>現在這一版</b>題目填的。"
        f"刪掉一題，那些人的答案會變成沒有題目可以對照的孤兒，統計時安靜消失；"
        f"改掉一題的文字或選項，答案照樣對得上題號，但它回答的已經是"
        f"另一個問題了——數字看起來完全正常，而那正是最糟的地方。<br>"
        f"所以這份表單只剩下<b>加題</b>：加一題不會動到任何既有答案，"
        f"舊回覆只是沒有那一題，而結果頁的「N 人作答」會誠實顯示這個差額。<br>"
        f"<b>真的要換一套題目：</b>建一份新表單（換一個代稱），"
        f"把舊的按「停止收件」封存起來——這樣兩份的統計各自完整，不會混在一起。</p>"
        f"</div>") if locked else (
        "<div class='card'><h2>還沒有人填過，題目可以自由增刪</h2>"
        "<p class='muted'>要改一道題的文字或選項，就把它刪掉再加一次——"
        "本頁刻意沒有「修改」，因為一道題只有在還沒有任何答案指向它的時候才改得動，"
        "而那個時候刪掉重加跟修改是同一件事。<br>"
        "<b>第一份回覆進來的那一刻，上面這條路就會關閉。</b></p></div>")

    return _page(f"表單設定：{form['title']}", f"""
{_flash(notice, error)}
<div class="card"><h2>{_e(form['title'])}
<span class="muted">{_e(form['slug'])}</span></h2>
<p class="muted"><span class="{cls}">{_e(label)}</span>　{_e(kind_label)}
　<a href="/admin/form-setup">← 回表單與標籤</a>
　<a href="/admin/forms/{form_id}">看結果統計</a></p>
<div class="grid">
<div><span class="muted">題目數</span><br><b>{len(questions)}</b></div>
<div><span class="muted">已收到的回覆</span><br><b>{form['responses']}</b></div>
<div><span class="muted">名額</span><br>
{'不限' if form['capacity'] is None else form['capacity']}</div>
<div><span class="muted">填完自動貼的標籤</span><br>
{_completion_tag_cell(form['completion_tag_slug'], tags)}</div>
<div><span class="muted">建立時間</span><br>{_time(form['created_at'])}</div>
</div>
<div class="actions" style="margin-top:14px">
{_status_buttons(form, len(questions))}</div></div>

{lock_note}

<div class="card"><h2>題目（{len(questions)}）</h2>
<table><tr><th>#</th><th>題目</th><th>題型</th><th>選項／範圍</th>
<th>必填</th><th></th></tr>
{_question_rows(form_id, questions, locked)}</table></div>

{_completion_tag_card(form_id, form['completion_tag_slug'], tags)}

{_add_question_card(form_id, locked)}

{_delete_form_card(form_id, form)}""")


def _status_buttons(form: dict, question_count: int) -> str:
    """狀態按鈕。哪一顆出現由現在的狀態決定，不是三顆都放著。

    三顆都放的話，使用者要自己看懂「現在是草稿，所以該按哪一顆」，
    而按錯的成本是一份表單在活動進行中被關掉。
    """
    form_id = form["id"]
    if form["status"] == forms_model.OPEN:
        # 停止收件是可逆的（還能再開），但對正在填的顧客不可逆——
        # 他按下送出的那一刻會收到「這份表單已經結束收件」。所以要問一次。
        ask = _confirm("確定停止收件？顧客現在按下送出會收到「已結束收件」，"
                       "已經填到一半的內容不會被保留。之後仍可以重新開放。")
        return (f"<form method='post' action='/admin/form-setup/forms/{form_id}/status' "
                f"{ask}>"
                f"<input type='hidden' name='status' value='{forms_model.CLOSED}'>"
                f"<button class='danger'>停止收件</button></form>"
                f"<span class='muted'>正在收件中，顧客填得到。</span>")

    if not question_count:
        # 開不了的時候顯示的是「為什麼」與「該做什麼」，不是一顆按下去會失敗的鈕。
        return ("<span class='pill warn'>還不能開始收件</span>"
                "<span class='muted'>這份表單還沒有題目。沒有題目的表單收到的回覆是空的，"
                "而且永遠說不清當時問了什麼——先在下面加至少一題。</span>")

    verb = "開始收件" if form["status"] == forms_model.DRAFT else "重新開放收件"
    return (f"<form method='post' action='/admin/form-setup/forms/{form_id}/status'>"
            f"<input type='hidden' name='status' value='{forms_model.OPEN}'>"
            f"<button>{verb}</button></form>"
            f"<span class='muted'>開放之後顧客就填得到，這是唯一會讓回覆進來的開關。</span>")


def _question_rows(form_id: int, questions: list[dict], locked: bool) -> str:
    kind_names = {value: label for value, label, _extra in QUESTION_KINDS}

    def options_cell(q: dict) -> str:
        options = _json_value(q["options"], [])
        if q["kind"] == forms_model.RATING and isinstance(options, dict):
            return f"{_e(options.get('min', 1))} ～ {_e(options.get('max', 5))} 分"
        if isinstance(options, list) and options:
            return " ".join(f"<span class='pill'>{_e(o)}</span>" for o in options)
        return "<span class='muted'>—</span>"

    def row(q: dict) -> str:
        if locked:
            # 鎖定時不放一顆按下去會被 SQL 擋掉的按鈕：那只會讓人以為系統壞了。
            # 真正的防線在 _DELETE_QUESTION 的 NOT EXISTS，這裡只是別誤導。
            action = "<span class='muted'>已鎖定</span>"
        else:
            ask = _confirm(f"確定刪掉第 {q['position']} 題？"
                           "刪掉之後這一題就不存在了，要救回來只能重新加一次。")
            action = (
                f"<form method='post' "
                f"action='/admin/form-setup/forms/{form_id}/questions/{q['id']}/delete' "
                f"{ask}>"
                f"<button class='ghost'>刪掉</button></form>")
        # 上下移永遠可以按，即使表單已經鎖定：換位置不影響任何一份既有答案
        # （答案是靠題目 id 對齊的），只影響下一個人看到的排列順序。
        move = "".join(
            f"<form method='post' action='/admin/form-setup/forms/{form_id}"
            f"/questions/{q['id']}/move' style='display:inline'>"
            f"<input type='hidden' name='direction' value='{d}'>"
            f"<button class='ghost' title='{t}'>{label}</button></form>"
            for d, label, t in (("up", "↑", "往前移一格"), ("down", "↓", "往後移一格")))
        return (f"<tr><td>{q['position']}<div class='actions'>{move}</div></td>"
                f"<td>{_e(q['prompt'])}</td>"
                f"<td>{_e(kind_names.get(q['kind'], q['kind']))}</td>"
                f"<td>{options_cell(q)}</td>"
                f"<td>{'必填' if q['required'] else '選填'}</td>"
                f"<td>{action}</td></tr>")

    return "".join(row(q) for q in questions) or (
        "<tr><td colspan='6'><div class='empty'><b>這份表單還沒有題目</b>"
        "<span>沒有題目就開不了收件。用下面那張表加第一題——"
        "題目的順序就是顧客看到的順序，新加的一題會排在最後。</span></div></td></tr>")


def _completion_tag_cell(current: str | None, tags: list) -> str:
    """摘要區那一格：現在會貼哪個標籤，以及它到底貼不貼得上去。

    「貼不上」一定要在這裡就說出來。這一欄沒有外鍵（見 sql/027），
    所以一個不屬於本品牌的 slug 存得進去、畫面上看起來也很正常，
    而它的後果是每一份回覆都貼標失敗——後台只會看到活動標籤一直是空的，
    跟「還沒有人填」分不出來。那正是這一格要負責戳破的事。
    """
    if not current:
        return "<span class='muted'>不貼</span>"
    known = {t["slug"] for t in tags}
    if current not in known:
        return (f"{_e(current)} <span class='pill warn'>貼不上</span>")
    return _e(current)


def _completion_tag_card(form_id: int, current: str | None, tags: list) -> str:
    """改「填完自動貼的標籤」。刻意跟題目分開，而且刻意不受回覆數鎖定。

    為什麼可以改：標籤只影響**下一個**填完的人，既有的回覆一個欄位都不會動
    （對照檔頭：題目改了會讓既有答案對到一道沒有人被問過的問題）。
    沒有這張卡的話，選錯一個下拉的唯一救法是把整份表單連題目刪掉重建，
    而重建出來的是另一份統計——代價完全不成比例。

    下拉只有這個品牌的標籤，因為這一頁已經知道表單屬於誰了。
    退役的標籤不進選單（同 _new_form_card：這個下拉問的是「要貼新的哪一個」），
    但如果目前設定的正好是一個已退役的自家標籤，它會留在選單裡並且被選起來——
    不留的話，使用者一按送出就會把它安靜換成「不貼」。
    """
    known = {t["slug"] for t in tags}
    broken = bool(current) and current not in known
    pickable = [t for t in tags
                if t.get("is_active", True) or t["slug"] == current]
    options = "".join(
        f"<option value='{_e(t['slug'])}'"
        f"{' selected' if t['slug'] == current else ''}>"
        f"{_e(t['name'] or t['slug'])}（{_e(t['slug'])}）"
        f"{'' if t.get('is_active', True) else '──已退役'}</option>"
        for t in pickable)
    if not pickable:
        return ("<div class='card'><h2>填完自動貼的標籤</h2>"
                "<p class='muted'>這個品牌還沒有任何標籤，所以沒有東西可以貼。"
                "先到「表單與標籤」建一個，再回到這一頁選它。</p>"
                + (_broken_tag_note(current) if broken else "") + "</div>")
    return (f"<div class='card'><h2>填完自動貼的標籤</h2>"
            f"{_broken_tag_note(current) if broken else ''}"
            f"<p class='muted'>填完並且是<b>正取</b>的人會被貼上這個標籤"
            f"（候補的不貼，理由是那群人還沒有座位）。"
            f"隨時可以改，也可以改成不貼——標籤只影響<b>之後</b>填完的人，"
            f"已經收到的回覆一份都不會被動到。<br>"
            f"選單裡只有<b>這份表單自己品牌</b>的標籤。</p>"
            f"<form method='post' action='/admin/form-setup/forms/{form_id}"
            f"/completion-tag'>"
            f"<label><span>標籤</span><select name='completion_tag_slug'>"
            f"<option value=''{'' if current else ' selected'}>不貼標籤</option>"
            f"{options}</select></label>"
            f"<div class='actions' style='margin-top:12px'><button>存起來</button>"
            f"</div></form></div>")


def _broken_tag_note(current: str | None) -> str:
    """目前設定的標籤不在這個品牌裡時的紅字。

    這段字是給「已經踩到的人」看的：資料庫裡本來就有這種列
    （這道檢查是 2026-09-07 才補的），而他們現在唯一看得到的症狀是
    「標籤一直沒有人」。不講出來的話，他們會繼續以為活動沒人參加。
    """
    return (f"<p class='muted' style='color:var(--st-danger)'>"
            f"<b>現在設定的「{_e(current)}」不是這個品牌的標籤，所以貼不上去。</b>"
            f"從設定成這樣到現在，每一份填完的回覆都貼標失敗了——"
            f"回覆本身都在（看結果統計那一頁），但標籤是空的，"
            f"而空的標籤跟沒有人填在畫面上長得一模一樣。<br>"
            f"下面改成自己品牌的標籤之後，只有<b>之後</b>填完的人會被貼到；"
            f"先前那些人要補，得照結果頁的名單手動貼。</p>")


def _add_question_card(form_id: int, locked: bool) -> str:
    """加題表單。鎖定時仍然顯示，因為加題在任何時候都是安全的（見檔頭）。"""
    kinds = "".join(f"<option value='{value}'>{_e(label)}</option>"
                    for value, label, _extra in QUESTION_KINDS)
    warning = ("<p class='muted' style='color:var(--st-danger)'>"
               "這份表單已經有人填過。<b>新加的這一題，之前那些人沒有答過</b>——"
               "結果頁上它的「N 人作答」會比總回覆數少，那不是資料掉了。</p>"
               ) if locked else ""
    return f"""<div class="card"><h2>加一題</h2>
<p class="muted">新的題目會排在最後。單選與多選請一行填一個選項（至少兩個，
不能重複）；數字級距填最小與最大分；文字、日期、時間不用填選項。</p>
{warning}
<form method="post" action="/admin/form-setup/forms/{form_id}/questions">
<div class="grid">
<label><span>題型</span><select name="kind">{kinds}</select></label>
<label><span>必填</span><label class="pill" style="cursor:pointer">
<input type="checkbox" name="required" value="on"> 一定要回答</label></label>
<label><span>數字級距：最小分</span><input name="rating_min" size="4" placeholder="1"></label>
<label><span>數字級距：最大分</span><input name="rating_max" size="4" placeholder="5"></label>
</div>
<label><span>題目</span>
<input name="prompt" maxlength="200" placeholder="例如：你最想聽哪一個主題？"></label>
<label><span>選項（單選／多選用，一行一個）</span>
<textarea name="options" rows="4" placeholder="鞋墊保養
足弓量測
客製鞋墊體驗"></textarea></label>
<div class="actions" style="margin-top:12px"><button>加上這一題</button>
<span class="muted">必填設錯會讓顧客卡在表單前面直接關掉，而那個人不會回來。</span>
</div></form></div>"""


def _delete_form_card(form_id: int, form: dict) -> str:
    """刪除整份表單。有回覆就不給刪，而且理由要說出來。"""
    if form["responses"]:
        return (f"<div class='card'><h2>刪除這份表單</h2>"
                f"<p class='muted'>不能刪：已經有 {form['responses']} 份回覆。"
                f"刪掉表單會連同這些人的答案一起消失，而那是顧客給我們的東西，"
                f"不是我們的草稿。<br>"
                f"不想再收件請按上面的<b>停止收件</b>——表單會留著，統計也留著，"
                f"只是沒有人填得到。</p></div>")
    return (f"<div class='card'><h2>刪除這份表單</h2>"
            f"<p class='muted'>這份表單還沒有任何回覆，所以刪掉不會弄丟任何人的答案。"
            f"通常是代稱打錯了——代稱建立之後不能改，重建一份是唯一的辦法。</p>"
            f"<form method='post' action='/admin/form-setup/forms/{form_id}/delete' "
            f"{_confirm('確定刪掉整份表單？題目會一起刪掉，而且救不回來。')}>"
            f"<button class='danger'>刪掉整份表單</button></form></div>")


# ---------------------------------------------------------- 開關收件
@router.post("/forms/{form_id}/status")
async def set_status(form_id: int, request: Request,
                     csbot_admin: str | None = Cookie(default=None)):
    """開放或停止收件。這是唯一會讓回覆開始／停止進來的開關。"""
    actor, tenant_id, denied = await _owned_form(request, csbot_admin, form_id)
    if denied is not None:
        return denied

    raw = await request.form()
    status = str(raw.get("status", "") or "").strip()
    if status not in forms_model.STATUSES:
        # 只吃引擎認得的三種狀態。放行任意字串的話，資料庫的 CHECK 會擋下來，
        # 但使用者看到的是一頁 500 而不是任何線索。
        return _to_form(form_id, error=f"沒有「{status}」這種狀態。")

    async with request.app.state.pool.acquire() as conn:
        result = await conn.execute(_SET_STATUS, form_id, status)
    if not _changed(result):
        # 影響 0 列只有一種意思（見 _SET_STATUS 的註解）。
        return _to_form(form_id, error=(
            "這份表單還沒有任何題目，不能開放收件——收到的回覆會是空的，"
            "而且永遠說不清當時問了什麼。請先加至少一題。"))

    logger.info("後台切換表單狀態 form=%s status=%s by=%s",
                form_id, status, actor.username)
    said = {forms_model.OPEN: "已開放收件，顧客現在填得到了。",
            forms_model.CLOSED: "已停止收件。表單與統計都留著，只是沒有人填得到。",
            forms_model.DRAFT: "已退回草稿。"}
    return _to_form(form_id, notice=said.get(status, "狀態已更新。"))


# ------------------------------------------------- 改填完自動貼的標籤
@router.post("/forms/{form_id}/completion-tag")
async def set_completion_tag(form_id: int, request: Request,
                             csbot_admin: str | None = Cookie(default=None)):
    """改（或清掉）填完自動貼的標籤。

    刻意不看「有沒有人填過」：這一欄跟題目不一樣，改它不會動到任何一份
    既有的回覆，只決定**下一個**填完的人被貼到什麼（見 _completion_tag_card）。

    值得不得了的一句話是 forms.set_completion_tag 裡的品牌檢查：
    這支端點的 form_id 已經過 _owned_form（這份表單是你家的），
    但標籤 slug 仍然是使用者送上來的字串——擋不住的話，這裡就是
    另一個「存得進去、然後每一份都貼標失敗」的入口。
    """
    actor, tenant_id, denied = await _owned_form(request, csbot_admin, form_id)
    if denied is not None:
        return denied

    raw = await request.form()
    slug = str(raw.get("completion_tag_slug", "") or "").strip()
    try:
        saved = await forms_model.set_completion_tag(
            request.app.state.pool, form_id=form_id,
            completion_tag_slug=slug or None)
    except ValueError as exc:
        # forms 的訊息本身就是給人看的一句話（「這個品牌底下沒有標籤…」），
        # 原樣轉出去比「更新失敗」有用得多。
        return _to_form(form_id, error=str(exc))

    logger.info("後台改表單完成標籤 form=%s tag=%s by=%s",
                form_id, saved, actor.username)
    return _to_form(form_id, notice=(
        f"之後填完的人會被貼上「{saved}」。已經填過的人不受影響。" if saved
        else "已改成不貼標籤。已經貼過的標不會被撕掉。"))


# ---------------------------------------------------------- 加一題
def _options_from_form(kind: str, raw) -> object | None:
    """把表單欄位變成 forms.add_question 要的 options。

    三種題型三種形狀，而且**不能給錯**：forms._normalise_options 對
    「文字題卻帶了選項」是直接拒絕（它的註解說得很白——那代表出題的人
    以為這題是選擇題，安靜忽略的話他會一直等著那些選項出現在畫面上）。
    所以這裡對不吃選項的題型一律回 None，而不是回一個空陣列。
    """
    if kind in forms_model.CHOICE_KINDS:
        # 一行一個。空行忽略；「至少兩個、不能重複」交給 forms 判斷，
        # 不在這裡再寫一次規則——兩套規則會漂移，而漂移的那天沒有人會發現。
        return [line.strip() for line in
                str(raw.get("options", "") or "").splitlines() if line.strip()]
    if kind == forms_model.RATING:
        low = str(raw.get("rating_min", "") or "").strip() or "1"
        high = str(raw.get("rating_max", "") or "").strip() or "5"
        return {"min": low, "max": high}
    return None


@router.post("/forms/{form_id}/questions")
async def add_question(form_id: int, request: Request,
                       csbot_admin: str | None = Cookie(default=None)):
    """加一題。

    刻意**不**檢查「這份表單有沒有回覆」：加題在任何時候都是安全的，
    理由見檔頭——它不會動到任何既有答案，舊回覆只是沒有這一題，
    而 forms.results 逐題回報的 answered 人數會誠實顯示這個差額。
    真正需要守的是刪與改，而它們的防線在 _DELETE_QUESTION 的 NOT EXISTS。
    """
    actor, tenant_id, denied = await _owned_form(request, csbot_admin, form_id)
    if denied is not None:
        return denied

    raw = await request.form()
    kind = str(raw.get("kind", "") or "").strip()
    try:
        question_id = await forms_model.add_question(
            request.app.state.pool,
            form_id=form_id,
            kind=kind,
            prompt=str(raw.get("prompt", "") or ""),
            options=_options_from_form(kind, raw),
            required=str(raw.get("required", "") or "") == "on",
        )
    except ValueError as exc:
        # forms 的錯誤訊息本身就是給人看的一句話（「single 題至少要有兩個選項」
        # 「評分範圍的 min 要小於 max」），原樣轉出去比「新增失敗」有用得多。
        return _to_form(form_id, error=str(exc))

    logger.info("後台加題 form=%s question=%s by=%s",
                form_id, question_id, actor.username)
    return _to_form(form_id, notice="題目已加上，排在最後。")


# ---------------------------------------------------------- 刪一題
@router.post("/forms/{form_id}/questions/{question_id}/delete")
async def delete_question(form_id: int, question_id: int, request: Request,
                          csbot_admin: str | None = Cookie(default=None)):
    """刪一題——只有在這份表單一份回覆都還沒收到的時候。

    保護寫在 _DELETE_QUESTION 的 NOT EXISTS 裡，不是寫在這裡的 if：
    畫面上不顯示按鈕只擋得住滑鼠，POST 是誰都能自己發的；
    而「先查一次有沒有回覆再刪」中間那個空隙，剛好是報名最擠的那一刻。
    """
    actor, tenant_id, denied = await _owned_form(request, csbot_admin, form_id)
    if denied is not None:
        return denied

    async with request.app.state.pool.acquire() as conn:
        result = await conn.execute(_DELETE_QUESTION, question_id, form_id)
    if not _changed(result):
        # 兩種情況會走到這裡：已經有回覆了，或這一題不屬於這份表單（網址被改過）。
        # 前者是絕大多數，而且它才是使用者需要讀懂的那一句。
        return _to_form(form_id, error=(
            "沒有刪掉。這份表單已經有人填過了——已經收到的答案是照這一版題目填的，"
            "刪掉題目會讓那些答案變成沒有題目可以對照的孤兒，統計時安靜消失。"
            "要換一套題目請建一份新表單。"))

    logger.info("後台刪題 form=%s question=%s by=%s",
                form_id, question_id, actor.username)
    return _to_form(form_id, notice="題目已刪掉。")


# ---------------------------------------------------------- 刪整份表單
@router.post("/forms/{form_id}/delete")
async def delete_form(form_id: int, request: Request,
                      csbot_admin: str | None = Cookie(default=None)):
    """刪掉整份表單——同樣只有在一份回覆都沒有的時候。

    回覆是顧客給我們的東西，不是我們的草稿；一份表單被刪掉，
    連同它的題目與所有人的答案都會被資料庫的 ON DELETE CASCADE 帶走，
    而那是這整個後台最不可逆的一個動作。
    """
    actor, tenant_id, denied = await _owned_form(request, csbot_admin, form_id)
    if denied is not None:
        return denied

    async with request.app.state.pool.acquire() as conn:
        result = await conn.execute(_DELETE_FORM, form_id)
    if not _changed(result):
        return _to_form(form_id, error=(
            "沒有刪掉。這份表單已經有人填過了，刪掉會連同他們的答案一起消失。"
            "不想再收件請按「停止收件」——表單與統計都會留著。"))

    logger.info("後台刪除表單 form=%s by=%s", form_id, actor.username)
    return _home(notice="表單已刪掉。")


# ---------------------------------------------------------- 建立標籤
@router.post("/tags")
async def create_tag(request: Request,
                     csbot_admin: str | None = Cookie(default=None)):
    """建立標籤。同品牌同代稱重複建立是冪等的，不會蓋掉既有的名稱。

    權限與 create_form 同一道：tenant_id 是表單欄位送上來的外部輸入，
    一定要對 actor 比對過。沒有這一關，任何登入者都能在別家品牌底下建標籤，
    而標籤是分眾撈人的依據——多一個標籤就多一條撈到別人顧客的路。
    """
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return denied
    raw = await request.form()

    tenant_text = str(raw.get("tenant_id", "") or "").strip()
    if not tenant_text.isdigit() or not _allowed(actor, int(tenant_text)):
        return _forbidden()
    tenant_id = int(tenant_text)

    try:
        tag_id = await member_tags.create_tag(
            request.app.state.pool,
            tenant_id=tenant_id,
            slug=str(raw.get("slug", "") or ""),
            name=str(raw.get("name", "") or "").strip() or None,
            category=str(raw.get("category", "") or member_tags.MANUAL),
        )
    except ValueError as exc:
        return _home(error=str(exc))

    logger.info("後台建立標籤 tag=%s tenant=%s by=%s",
                tag_id, tenant_id, actor.username)
    return _home(notice="標籤已建立，現在可以在建表單時選它，也可以拿去做分眾。")


# ------------------------------------------------------------------ 調整順序
#
# 題目順序會影響回答品質：先問「你最在意什麼」再問「要不要留電話」，
# 跟反過來問，留資率差很多。但加題只能往後接，所以「我漏問了一題、
# 它應該在第二題」目前只能整份重建——而重建就會失去已經收到的回覆。
#
# 為什麼是「跟上一題／下一題交換」而不是「拖曳排序」：
#     拖曳要 JS，而這個檔案的測試禁止 <script>（見檔頭）。更重要的是
#     交換只動兩列、語義單一，出錯了下一次點擊就能還原；一次送出整份
#     新順序的話，中途有人加了一題就會把它擠到不知道哪裡去。
#
# `UNIQUE (form_id, position)` 讓交換不能直接做，因為中途一定會有一瞬間
# 兩列的位置相同。我原本以為一句 CASE 就過得了——理由是「PostgreSQL 對單一
# UPDATE 語句內的唯一約束在語句結束後才檢查」。**那是錯的**，測試當場打臉：
#     duplicate key value violates unique constraint
#     "form_questions_form_id_position_key"
# 非 deferrable 的唯一約束是逐列即時檢查的，同一句 UPDATE 也一樣。
#
# 所以改成三步，包在同一個交易裡：先把自己挪到負數（不可能跟任何既有位置撞，
# 因為位置都是正的），讓出格子；鄰居搬進來；自己再搬到鄰居原本的格子。
# 三步都在交易內，中途失敗會整組回滾——不會留下一題卡在負數位置，
# 而那種狀態最糟：清單看起來少一題，但資料還在。
#
# 另一條路是把約束改成 DEFERRABLE INITIALLY DEFERRED，一句就夠。
# 不走那條是因為它要動既有 schema，而那個約束正在保護的是「兩題不會同號」——
# 為了一個後台操作放寬一條隨時在生效的保護，代價不對等。
_LIFT_ASIDE = """
    UPDATE form_questions SET position = -position
     WHERE id = $1 AND form_id = $2
"""

_PLACE_AT = """
    UPDATE form_questions SET position = $3::int
     WHERE id = $1 AND form_id = $2
"""

# 找相鄰的那一題。方向用同一句 SQL 處理：往前找「position 比我小的裡面最大的」，
# 往後找「比我大的裡面最小的」。分成兩句的話，兩句的品牌牆要各寫一次，
# 而漏掉一次就是一個可以改到別人家表單的洞。
_NEIGHBOUR = """
    SELECT id, position FROM form_questions
     WHERE form_id = $1
       AND ($3 AND position < $2 OR NOT $3 AND position > $2)
     ORDER BY CASE WHEN $3 THEN -position ELSE position END
     LIMIT 1
"""

_ONE_QUESTION = """
    SELECT id, position FROM form_questions WHERE id = $1 AND form_id = $2
"""


@router.post("/forms/{form_id}/questions/{question_id}/move")
async def move_question(form_id: int, question_id: int, request: Request,
                        csbot_admin: str | None = Cookie(default=None)):
    """把一題往前或往後移一格。

    有人填過也可以移動——這是刻意的，與「不准改題目」不衝突：
    順序不影響答案對得上哪一題（那是靠題目 id），只影響下一個人看到的排列。
    改內容會讓舊答案安靜地變成在回答另一個問題；換位置不會。
    """
    # `_owned_form` 回三個值。這裡原本只用兩個接，於是這個端點在做任何事
    # 之前就 ValueError: too many values to unpack——按鈕按下去必定 500。
    # 我為這一刀寫的測試全在比對 SQL 常數與原始碼片段，沒有一條真的呼叫
    # 這個端點，所以連函式簽名對不上都測不到。Codex 異質審查抓到的。
    actor, _tenant_id, denied = await _owned_form(request, csbot_admin, form_id)
    if actor is None:
        return denied

    payload = await request.form()
    direction = str(payload.get("direction") or "").strip()
    if direction not in ("up", "down"):
        return _to_form(form_id, error="只能往上或往下移一格。")
    up = direction == "up"

    async with request.app.state.pool.acquire() as conn:
        mine = await conn.fetchrow(_ONE_QUESTION, question_id, form_id)
        if mine is None:
            # 與「不是你家的」回同一句：分得出來的話，這個端點就變成
            # 用編號掃出別家品牌有哪些題目的工具。
            return _to_form(form_id, error="找不到這一題。")
        neighbour = await conn.fetchrow(_NEIGHBOUR, form_id, mine["position"], up)
        if neighbour is None:
            return _to_form(form_id, notice="已經在最前面了。" if up else "已經在最後面了。")
        async with conn.transaction():
            await conn.execute(_LIFT_ASIDE, question_id, form_id)
            await conn.execute(_PLACE_AT, neighbour["id"], form_id, mine["position"])
            await conn.execute(_PLACE_AT, question_id, form_id, neighbour["position"])

    logger.info("後台調整題目順序 form=%s question=%s %s by=%s",
                form_id, question_id, direction, actor.username)
    return _to_form(form_id, notice="順序調整好了。")
