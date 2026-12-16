"""群發活動的後台頁面：讓「按得到什麼」與「按不到什麼」都是刻意的設計。

底層四個模組（segments 挑人、message_compose 組訊息、broadcast 管生命週期、
broadcast_sender 送出）早就跑得動，但只跑得動在 Python 裡——團隊 要發一檔
群發，得請人代跑程式。這一層把那四個模組接上畫面。

## 這一頁最重要的一件事：真的發送只有一條路，而那條路上有三道關卡

    群發送出去收不回來。
    輕用量方案每月 200 則、不可加購。
    一個寫錯的分眾條件可以在三秒內把整個月燒光。

團隊 2026-09-05 明確保留了「第一則真實推播的收件人由他指定」，而
`broadcast_sender.send_campaign` 本來就要求一份明確的 allow_list、空的直接拒絕
（那個模組的 docstring 說得很白：「忘記填」與「故意要發給全部」在程式裡長得
一模一樣，而猜錯的代價不可逆）。

2026-09-05 到 09-07 之間這一版的天花板是**預演**，送出由工程端帶名單呼叫。
**2026-09-07 團隊 要求把送出鈕做出來**，理由是他要拿三個朋友分三組實測分眾
到底有沒有效，而「每次都要找工程師」就不叫快速。

所以現在有送出鈕，但他 09-05 那道保留**沒有被繞過，是被搬進介面裡**：

    送出鈕只出現在**預演結果頁**       沒看過計畫就按不到那顆鈕
    收件人欄位不可為空                 空的被 send_campaign 直接拒絕（不是「發給全部」）
    收件人要一個一個列出來             這就是「收件人由他指定」在介面上的樣子

換句話說：09-05 擋的是「有人可以在沒有名單的情況下發出去」，那件事今天仍然
做不到。改變的只是「誰來執行」——從工程端的一次呼叫，變成看過預演的人按一顆鈕。

這件事在清單頁、詳情頁、預演頁都寫出來，因為「按下去會發生什麼」與
「我以為它只是再算一次」在使用者眼裡長得一樣，必須主動講清楚。

## 為什麼獨立成一個檔而不是塞進 admin.py

admin.py 是四千多行的多寫者熱檔。群發是完整的一條子流程（八個端點、
一組表單、一組狀態語意），塞進去只會讓那個檔更難有第二個人同時動。
獨立 router 由 main.py 掛載，導覽列連結由 admin.py 那一側加。

版面刻意從 `admin._page` 與既有 CSS class（card / grid / pill / muted /
empty / actions / danger）借過來，不自己發明一套：後台是同一個系統，
使用者不該在切換頁面時覺得自己換了一個產品。
"""
from __future__ import annotations

import html
import json
import logging
from urllib.parse import quote

from fastapi import APIRouter, Cookie, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import broadcast, broadcast_sender, message_compose, segments
from .admin import (_allowed, _authed, _forbidden, _login_page, _mask_identifier,
                    _page, _tw_time, actor_from_token, is_emergency_admin, no_brand_empty_state)

logger = logging.getLogger(__name__)

# prefix 只有這個 router 用得到，掛載端不必再包一層。
router = APIRouter(prefix="/admin/campaigns")

# 狀態 → （人看得懂的字, CSS class）。
# 顏色是語意不是裝飾：草稿與已取消都是「不會發生任何事」所以同樣用灰；
# 送出中是黃（正在動、還不能碰）；完成綠、失敗紅。
# 已審核用預設的資訊藍而不是綠——綠會讓人以為已經送完了，
# 而「已審核」真正的意思是「隨時可能被送出去」，那是需要注意不是可以放心。
_STATUS = {
    broadcast.DRAFT: ("草稿", "pill idle"),
    broadcast.APPROVED: ("已審核", "pill"),
    broadcast.SENDING: ("送出中", "pill wait"),
    broadcast.SENT: ("完成", "pill ok"),
    broadcast.FAILED: ("失敗", "pill warn"),
    broadcast.CANCELLED: ("已取消", "pill idle"),
}

# 清單頁最多替幾檔「還沒送」的活動即時算人數。
# 為什麼要有上限：人數要重新跑一次分眾查詢，一檔一次。清單有兩百檔時
# 就是兩百次 count(*)，一頁後台把資料庫壓住。超過的顯示「開啟查看」，
# 誠實地說「這裡沒算」，而不是顯示一個過期的數字讓人拿去做決定。
_LIST_ESTIMATE_LIMIT = 20

# 表單欄位的唯一定義。preview 與 create 收的是同一組東西，
# 各寫一次 FastAPI Form 參數的話，改一邊漏一邊就會出現
# 「預覽看到的」與「真的建立的」不是同一份條件——那正是預覽最該防的事。
_FIELDS = ("tenant_id", "channel_account_id", "name", "exclude_blocked",
           "join_source", "active_within_days", "quiet_for_days",
           "has_contact", "has_tag", "lacks_tag", "markup")

# 每一頁都要出現的那句話。找不到送出鈕的人會以為系統壞了，
# 所以不能只是「不放按鈕」，要主動說為什麼、以及他現在該做什麼。
_SEND_RULES_NOTICE = """<div class="card">
<h2>真的送出之前，這三件事擋在前面</h2>
<p class="muted">群發送出去收不回來，而輕用量方案每月只有 200 則、不可加購——
一個寫錯的分眾條件三秒就能把整個月燒光。所以送出鈕不在這一頁：<br>
<b>一、先預演。</b>送出鈕只出現在預演結果頁。沒看過「發給誰、內容長什麼樣、
花幾則額度、誰會被疲勞控制跳過」，就按不到那顆鈕。<br>
<b>二、收件人要自己列。</b>名單留空不是「發給全部」，是直接拒絕——
「忘記填」與「故意要發給全部」在程式裡長得一模一樣，而猜錯的代價不可逆。<br>
<b>三、送過的人不會再送。</b>同一檔重送時，已經收到的人自動排除；
疲勞控制也會擋下短時間內被敲太多次的人，原因會列在結果表上。</p>
</div>"""


# ------------------------------------------------------------------ 小工具

def _e(value) -> str:
    """所有進到 HTML 的東西都走這裡。

    群發頁面顯示的幾乎全是使用者自己打的字（活動名稱、標籤、訊息內容）與
    顧客的暱稱，兩者都是外部輸入。少 escape 一處就是一個儲存型 XSS。
    """
    return html.escape("" if value is None else str(value))


def _as_dict(value) -> dict:
    """asyncpg 的 JSONB 有時回 dict 有時回 str，兩種都要能吃。"""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return json.loads(value)
        except ValueError:
            return {}
    return {}


async def _line_token_for(pool, tenant_id: int) -> str:
    """取這個品牌啟用中的 LINE 推播憑證。取不到回空字串，由呼叫端說人話。

    JOIN 條件跟 admin._handoff_delivery_row 一樣只有 tenant/kind/is_active，
    而 sql/040 之後一個品牌只准有一個啟用中的 LINE 帳號，所以「拿到哪一列
    算哪一列」這件事在資料庫那一層已經被擋住了。
    """
    async with pool.acquire() as conn:
        raw = await conn.fetchval("""
            SELECT credentials FROM tenant_channels
             WHERE tenant_id = $1 AND kind = 'line' AND is_active
             LIMIT 1
        """, tenant_id)
    if not raw:
        return ""
    creds = json.loads(raw) if isinstance(raw, str) else dict(raw)
    return str(creds.get("channel_token") or "")


def _status_pill(status: str) -> str:
    label, css = _STATUS.get(status, (status, "pill"))
    return f"<span class='{css}'>{_e(label)}</span>"


def _time(value) -> str:
    return _tw_time(value) if value else "—"


def _raw_form(form) -> dict[str, str]:
    """把送上來的表單收斂成一組乾淨字串，缺的欄位一律當空字串。

    收成 dict 而不是一長串 Form 參數：preview 與 create 必須收一模一樣的欄位，
    分兩份宣告遲早會漂移（見 _FIELDS 的說明）。
    """
    return {key: str(form.get(key, "") or "").strip() for key in _FIELDS}


def _positive_int(raw: str, label: str) -> int | None:
    """空的＝這個條件不指定；填了就一定要是正整數。

    不做「看不懂就當沒填」：使用者打了「七天」而我們安靜地當成沒設定，
    他會以為自己有在篩選，然後對全體發出去。
    """
    if not raw:
        return None
    if not raw.isdigit() or int(raw) <= 0:
        raise broadcast.BroadcastError(f"{label}要填正整數天數，收到的是「{raw}」。")
    return int(raw)


def _criteria_from_form(raw: dict[str, str]) -> tuple[int, segments.Criteria]:
    """把表單變成分眾條件。回傳 (tenant_id, Criteria)。

    刻意只開放最常用的幾個條件，不是能力不足：分眾模組支援的條件更多，
    但名單是要拿去打擾真人的，而「說不清楚這群是誰」的名單發錯了也查不出
    哪一段條件寫壞。這裡每一個欄位都能用一句中文講完。
    """
    tenant_raw = raw["tenant_id"]
    if not tenant_raw.isdigit() or int(tenant_raw) <= 0:
        raise broadcast.BroadcastError("請先選一個品牌——沒有品牌的名單會跨品牌發出去。")
    tenant_id = int(tenant_raw)

    account_raw = raw["channel_account_id"] or "0"
    if not account_raw.isdigit():
        raise broadcast.BroadcastError(f"官方帳號座標要是 0 或正整數，收到「{account_raw}」。")

    has_contact: bool | None = None
    if raw["has_contact"] == "yes":
        has_contact = True
    elif raw["has_contact"] == "no":
        has_contact = False

    criteria = segments.Criteria(
        tenant_id=tenant_id,
        channel_account_id=int(account_raw),
        # 預設就排除封鎖，而且要**主動勾掉**才會關掉：
        # 封鎖是顧客明確說「不要再發給我」，預設值站在他那邊。
        exclude_blocked=raw["exclude_blocked"] != "off",
        join_source=raw["join_source"] or None,
        active_within_days=_positive_int(raw["active_within_days"], "「最近 N 天有互動」"),
        quiet_for_days=_positive_int(raw["quiet_for_days"], "「最近 N 天沒互動」"),
        has_contact=has_contact,
        has_tag=raw["has_tag"] or None,
        lacks_tag=raw["lacks_tag"] or None,
    )
    # 這裡就先驗一次而不是等 create：矛盾條件（既七天內有互動又七天內沒互動）
    # 在預覽階段當場講，比讓人建了草稿再發現 0 人便宜得多。
    criteria.validate()
    return tenant_id, criteria


def _criteria_summary(raw: dict) -> str:
    """把存下來的條件講成一排人看得懂的短句。

    清單頁不重跑分眾也要看得出「這一檔是發給誰」——只顯示人數的話，
    兩檔都是 300 人的活動在畫面上長得一模一樣。
    """
    bits: list[str] = []
    if raw.get("exclude_blocked", True):
        bits.append("排除封鎖")
    if raw.get("join_source"):
        bits.append(f"來源：{raw['join_source']}")
    if raw.get("active_within_days"):
        bits.append(f"{raw['active_within_days']} 天內有互動")
    if raw.get("quiet_for_days"):
        bits.append(f"{raw['quiet_for_days']} 天內沒互動")
    if raw.get("has_contact") is True:
        bits.append("有留電話或 Email")
    elif raw.get("has_contact") is False:
        bits.append("沒留電話或 Email")
    if raw.get("has_tag"):
        bits.append(f"有標籤「{raw['has_tag']}」")
    if raw.get("lacks_tag"):
        bits.append(f"沒有標籤「{raw['lacks_tag']}」")
    return " ".join(f"<span class='pill'>{_e(b)}</span>" for b in bits) or \
        "<span class='pill'>全部會員</span>"


def _warning_block(warnings) -> str:
    """組訊息的警告區。

    這一塊是整個預覽最重要的東西：warnings 講的是「你以為做了按鈕，其實沒有」
    ——訊息本身合法所以擋不下來，但不講的話人會照著錯誤的想像按下建立。
    寫成紅色區塊而不是灰色小字，因為它要贏過旁邊的「幾人、幾則」。
    """
    if not warnings:
        return ("<p class='muted'>沒有需要注意的地方：這段內容裡沒有用到 LINE 不支援的寫法。</p>")
    items = "".join(f"<li>{_e(w)}</li>" for w in warnings)
    return (f"<div class='card' style='border-color:var(--st-danger)'>"
            f"<h2>⚠️ 內容警告（{len(warnings)}）</h2>"
            f"<p class='muted'>這些寫法送出去不會照你想的呈現。訊息本身仍然發得出去，"
            f"所以系統不會擋你——但顧客看到的會跟你現在腦中想的不一樣。</p>"
            f"<ul>{items}</ul></div>")


async def _load_campaign(pool, campaign_id: int) -> dict | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM broadcast_campaigns WHERE id=$1", campaign_id)
    return dict(row) if row else None


async def _guard_view(request: Request, token: str | None, campaign_id: int):
    """看一檔活動的關卡：登入 → 找得到 → 是你家品牌的。

    回傳 (actor, row) 或 (None, response)。詳情頁走這一支；會改狀態的端點走
    下面的 _guard_act。原本四個端點共用一支 `_guard`，因為「每個端點各抄一次
    權限檢查」正是 2026-09-01 稽核抓到 IDOR 的形狀——那個理由還在，
    所以這裡仍然是唯一一處做登入與歸屬比對的地方。
    順序刻意是「先查再擋」但**擋在任何輸出之前**：連「這個編號存不存在」
    都不能洩漏給沒有權限的人。
    """
    if not _authed(token):
        return None, _login_page()
    actor = actor_from_token(token)
    if actor is None:
        return None, _forbidden()
    row = await _load_campaign(request.app.state.pool, campaign_id)
    if row is None or not _allowed(actor, row["tenant_id"]):
        # 不存在與沒權限回同一種結果：分得出來的話，這個端點就變成
        # 「用編號掃出別家品牌有哪些活動」的工具。
        return None, _forbidden()
    return actor, row


# 動得了群發的角色。跟 knowledge_changes 的 approve／reject 同一組：
# 同品牌的一般客服改不了知識庫，卻核准得了群發，這講不通——群發守的東西
# 更不可逆（2026-09-05 Codex 指出、cs-bot-71 複驗屬實）。
_ACT_ROLES = frozenset({"admin", "supervisor"})


async def _guard_act(request: Request, token: str | None, campaign_id: int):
    """改一檔活動的關卡：_guard_view 之上再要求 supervisor 或 admin。

    刻意分成兩支而不是在一支裡加 `need_role` 參數：下一個人新增端點時
    必須**選一支**，而選擇會逼他想一次「這個端點是看還是做」。
    合在一支裡的話，預設值會替他決定，而預設值不會問問題。

    角色檢查放在歸屬比對之後、也回同一個 _forbidden()：一般客服拿別家的
    編號來按，看到的仍然是同一種 403，探不出「存在但你角色不夠」。
    """
    actor, row = await _guard_view(request, token, campaign_id)
    if actor is None:
        return None, row
    if actor.role not in _ACT_ROLES:
        return None, _forbidden()
    return actor, row


def _back(notice: str = "", error: str = "") -> RedirectResponse:
    query = ""
    if error:
        query = "?error=" + quote(error)
    elif notice:
        query = "?notice=" + quote(notice)
    return RedirectResponse("/admin/campaigns" + query, status_code=303)


def _flash(notice: str, error: str) -> str:
    if error:
        return (f"<div class='card' style='border-color:var(--st-danger)'>"
                f"<b>沒有完成：</b>{_e(error)}</div>")
    if notice:
        return f"<div class='card'><b>{_e(notice)}</b></div>"
    return ""


# ------------------------------------------------------------------ 活動清單

@router.get("", response_class=HTMLResponse)
async def campaign_list(request: Request, notice: str = Query(default=""),
                        error: str = Query(default=""),
                        csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _forbidden()

    tenants = [t for t in request.app.state.tenants.all() if _allowed(actor, t.id)]
    names = {t.id: t.name for t in tenants}
    if not tenants:
        return _page("群發活動", _SEND_RULES_NOTICE + """<div class="card">""" + no_brand_empty_state(
            actor, "群發一定綁在某一個品牌底下，沒有品牌就沒有活動可以看。") + "</div>")

    async with request.app.state.pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT id, tenant_id, name, status, criteria, created_by, created_at,
                      approved_by, sent_count, failed_count, finished_at
                 FROM broadcast_campaigns
                WHERE tenant_id = ANY($1::int[])
                ORDER BY created_at DESC LIMIT 200""",
            [t.id for t in tenants])

    # 還沒送出的活動才即時算人數：條件存的是條件不是名單，人數每天都在變，
    # 而已經送完的活動要看的是「當時真的送出去幾筆」，不是「現在符合的有幾人」。
    counted: dict[int, int] = {}
    budget = _LIST_ESTIMATE_LIMIT
    for row in rows:
        if row["status"] not in (broadcast.DRAFT, broadcast.APPROVED) or budget <= 0:
            continue
        try:
            counted[row["id"]] = await segments.estimate(
                request.app.state.pool,
                segments.Criteria(**_as_dict(row["criteria"])))
        except (segments.SegmentError, TypeError):
            # 舊資料的條件欄位可能對不上現在的 Criteria 欄位。算不出來就說算不出來，
            # 顯示 0 會被當成「這一檔沒有人」而被誤刪。
            logger.warning("清單估算人數失敗 campaign=%s", row["id"], exc_info=True)
        budget -= 1

    def audience(row) -> str:
        if row["status"] in (broadcast.SENT, broadcast.FAILED, broadcast.SENDING):
            return (f"送出 {row['sent_count']}"
                    f"{f' · 失敗 {row['failed_count']}' if row['failed_count'] else ''}")
        if row["id"] in counted:
            return f"目前符合 {counted[row['id']]} 人"
        return "<span class='muted'>開啟查看</span>"

    def line(row) -> str:
        return (f"<tr><td><a href='/admin/campaigns/{row['id']}'>"
                f"<b>{_e(row['name'])}</b></a>"
                f"<div class='meta-chips'>{_criteria_summary(_as_dict(row['criteria']))}</div></td>"
                f"<td>{_status_pill(row['status'])}</td>"
                f"<td>{audience(row)}</td>"
                f"<td>{_e(row['created_by'])}<div class='muted'>{_time(row['created_at'])}</div></td>"
                f"<td>{_e(row['approved_by']) if row['approved_by'] else '—'}</td>"
                f"<td>{_time(row['finished_at'])}</td></tr>")

    blocks = []
    for tenant in tenants:
        mine = [r for r in rows if r["tenant_id"] == tenant.id]
        body = "".join(line(r) for r in mine) or (
            "<tr><td colspan=6><div class='empty'>"
            "<b>這個品牌還沒有任何群發活動</b>"
            "<span>群發是拿來把「已經加入的人」再叫回來的工具，"
            "而它從一份草稿開始：先挑人、再寫內容、預覽確認，最後才審核。<br>"
            "按下面的<a href='/admin/campaigns/new'>建立群發活動</a>開第一檔——"
            "建立草稿不會發出任何訊息，也不會佔用額度。</span></div></td></tr>")
        blocks.append(
            f"<div class='card'><h2>{_e(tenant.name)}"
            f"<span class='muted'> {_e(tenant.slug)}</span></h2>"
            f"<table><tr><th>活動</th><th>狀態</th><th>對象</th>"
            f"<th>建立者</th><th>審核者</th><th>結束時間</th></tr>"
            f"{body}</table></div>")

    head = (f"<div class='card'><h2>群發活動</h2>"
            f"<p class='muted'>一檔群發的一生：草稿 → 已審核 → （由工程端帶名單送出）→ 完成。"
            f"每一步都看得到發給誰、花幾則。</p>"
            f"<div class='actions'><a href='/admin/campaigns/new'>建立群發活動</a></div></div>")
    return _page("群發活動", head + _flash(notice, error) + _SEND_RULES_NOTICE + "".join(blocks))


# ------------------------------------------------------------------ 建立表單

def _new_page(tenants, raw: dict[str, str], *, error: str = "",
              preview_block: str = "") -> HTMLResponse:
    """建立頁。預覽結果就長在同一張表單上，不是另一頁。

    為什麼不做成「填表 → 跳到預覽頁 → 再跳回來改」：預覽最常見的結果是
    「人數不對，改條件再看一次」。分成兩頁的話每改一個字要來回兩次，
    而來回麻煩的預覽會被跳過——那時我們就有了一個沒人看的預覽。

    「建立草稿」鈕用 HTML 的 form/formaction 指回同一張表單，
    所以送出去建立的一定是畫面上這一組值，不必再抄一份 hidden 欄位
    （抄一份就會有兩份會漂移的真相，而預覽最該防的就是那個）。
    """
    options = "".join(
        f"<option value='{t.id}'{' selected' if raw['tenant_id'] == str(t.id) else ''}>"
        f"{_e(t.name)}（{_e(t.slug)}）</option>" for t in tenants)
    contact_options = "".join(
        f"<option value='{value}'{' selected' if raw['has_contact'] == value else ''}>{label}</option>"
        for value, label in (("", "不限"), ("yes", "有留電話或 Email"),
                             ("no", "沒留電話或 Email")))
    checked = " checked" if raw["exclude_blocked"] != "off" else ""

    form = f"""<div class="card"><h2>建立群發活動</h2>
<p class="muted">這一頁的送出鈕是<b>「建立草稿」，不是發送</b>。草稿不會碰到任何顧客、
也不會佔用額度；建立之後還要經過審核，而真正的送出由工程端帶名單執行。</p>
<form id="campaign-form" method="post" action="/admin/campaigns/preview">
<div class="grid">
<label><span>品牌</span><select name="tenant_id">
<option value="">請選擇</option>{options}</select></label>
<label><span>活動名稱（之後在清單裡要認得出是哪一檔）</span>
<input name="name" maxlength="120" value="{_e(raw['name'])}"
 placeholder="例如：九月保養提醒"></label>
<label><span>官方帳號座標（只有一個帳號就填 0）</span>
<input name="channel_account_id" value="{_e(raw['channel_account_id'] or '0')}" size="4"></label>
</div>
<h2 style="margin-top:18px">要發給誰</h2>
<p class="muted">條件之間是「而且」。留空的欄位代表這個條件不篩選，不是「篩選出 0 人」。</p>
<div class="grid">
<label><span>封鎖的人</span><label class="pill" style="cursor:pointer">
<input type="checkbox" name="exclude_blocked" value="on"{checked}> 排除（建議保持勾選）</label></label>
<label><span>加入來源</span>
<input name="join_source" maxlength="60" value="{_e(raw['join_source'])}"
 placeholder="留空＝不限；例如 qr、web"></label>
<label><span>最近 N 天有互動</span>
<input name="active_within_days" value="{_e(raw['active_within_days'])}" size="4"
 placeholder="留空＝不限"></label>
<label><span>最近 N 天沒互動（喚回沉睡顧客）</span>
<input name="quiet_for_days" value="{_e(raw['quiet_for_days'])}" size="4"
 placeholder="留空＝不限"></label>
<label><span>聯絡方式</span><select name="has_contact">{contact_options}</select></label>
<label><span>有這個標籤</span>
<input name="has_tag" maxlength="60" value="{_e(raw['has_tag'])}" placeholder="標籤代稱，留空＝不限"></label>
<label><span>沒有這個標籤</span>
<input name="lacks_tag" maxlength="60" value="{_e(raw['lacks_tag'])}" placeholder="標籤代稱，留空＝不限"></label>
</div>
<h2 style="margin-top:18px">要發什麼</h2>
<p class="muted">寫的順序就是顧客看到的順序。只有這五個寫法有效：<br>
<code>#&nbsp;標題</code>　一般文字　<code>![說明](圖片網址)</code>
<code>[按鈕文字](連結網址)</code>　<code>---</code>（分成下一則／輪播的下一張）<br>
LINE 訊息沒有粗體、顏色、表格——寫了也不會生效，預覽會把這種寫法列成警告。</p>
<label><span>訊息內容</span>
<textarea name="markup" rows="10" placeholder="# 秋季保養提醒
鞋墊用滿六個月了嗎？
![](https://example.com/a.jpg)
[看保養方案](https://example.com/p)">{_e(raw['markup'])}</textarea></label>
<div class="actions" style="margin-top:12px"><button>預覽這一檔</button>
<span class="muted">先看過人數與內容，再決定要不要建立草稿。</span></div>
</form></div>"""

    banner = (f"<div class='card' style='border-color:var(--st-danger)'>"
              f"<b>還沒有建立：</b>{_e(error)}</div>") if error else ""
    return _page("建立群發活動", banner + form + preview_block)


@router.get("/new", response_class=HTMLResponse)
async def new_campaign(request: Request,
                       csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _forbidden()
    tenants = [t for t in request.app.state.tenants.all() if _allowed(actor, t.id)]
    if not tenants:
        return _forbidden()
    return _new_page(tenants, {key: "" for key in _FIELDS})


# ------------------------------------------------------------------ 即時預覽

async def _build_preview(pool, raw: dict[str, str]) -> tuple[int, str]:
    """算出這一組表單會變成什麼。回傳 (tenant_id, 預覽 HTML)。

    順序是「先分眾、再組訊息、最後算帳」，因為三者都可能退件，
    而愈早退件的錯誤愈便宜——條件寫錯時不必先花力氣解析一段標記。
    """
    tenant_id, criteria = _criteria_from_form(raw)
    messages, warnings = message_compose.compose(raw["markup"])
    preview = await segments.preview(pool, criteria)
    estimate = broadcast.estimate_cost(preview["total"], len(messages))

    sample = "".join(
        f"<tr><td>{_e(r['display_name'] or '（沒有暱稱）')}</td>"
        f"<td>{_e(_mask_identifier(r['external_user_id'] or ''))}</td>"
        f"<td>{_e(r['join_source'] or '—')}</td>"
        f"<td>{_time(r['last_seen_at'])}</td></tr>"
        for r in preview["sample"]) or (
        "<tr><td colspan=4><div class='empty'><b>這組條件目前對不到任何人</b>"
        "<span>常見原因：標籤代稱打錯（大小寫與空白會被正規化，但錯字不會）、"
        "或同時設了「N 天內有互動」與「N 天內沒互動」。<br>"
        "先放寬一個條件再預覽一次，看是哪一個把人濾光的。</span></div></td></tr>")

    # 額度警告與內容警告分開放：前者是「這一次會花多少、發不發得出去」，
    # 後者是「顧客看到的跟你想的不一樣」。混在一起的話，
    # 「粗體不會生效」會被夾在數字中間滑過去。
    quota_warnings = "".join(
        f"<li>{_e(w)}</li>" for w in estimate.warnings)
    quota_block = (f"<div class='card' style='border-color:var(--st-wait)'>"
                   f"<h2>發送條件提醒</h2><ul>{quota_warnings}</ul></div>"
                   ) if quota_warnings else ""

    block = f"""{_warning_block(warnings)}
<div class="card"><h2>預覽結果</h2>
<div class="actions">
<span class="pill">對象 {preview['total']} 人</span>
<span class="pill">訊息 {estimate.message_objects} 則物件</span>
<span class="pill{' warn' if estimate.quota_cost else ''}">預估花 {estimate.quota_cost} 則額度</span>
<span class="pill{' ok' if estimate.narrowcast_ready else ' idle'}">
{'可用分眾推播' if estimate.narrowcast_ready else '人數未達 50，改逐一推播'}</span>
</div>
<p class="muted">一次送出裡塞幾個訊息物件都只算一則，所以「花幾則」等於「發給幾個人」。</p>
<h2 style="margin-top:18px">顧客會看到什麼</h2>
<pre>{_e(message_compose.preview_text(messages))}</pre>
<h2 style="margin-top:18px">抽樣看看是不是這群人</h2>
<table><tr><th>暱稱</th><th>識別碼</th><th>加入來源</th><th>最近互動</th></tr>{sample}</table>
<p class="muted">識別碼刻意只顯示頭尾：確認「是不是同一個人」夠用，
而完整的 LINE userId 沒有必要攤在後台畫面上。</p>
<div class="actions" style="margin-top:14px">
<button form="campaign-form" formaction="/admin/campaigns/create">建立草稿</button>
<span class="muted">建立草稿只是把上面這組條件與內容存起來，一則訊息都不會送出去。</span>
</div></div>
{quota_block}"""
    return tenant_id, block


@router.post("/preview", response_class=HTMLResponse)
async def preview_campaign(request: Request,
                           csbot_admin: str | None = Cookie(default=None)):
    """即時預覽：只查詢、不建立、不送出。

    這一支刻意做成「沒有任何寫入」的端點——預覽是拿來反覆試的，
    試一次就在資料庫留一列草稿的話，人會為了不留垃圾而少試幾次。
    """
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _forbidden()
    tenants = [t for t in request.app.state.tenants.all() if _allowed(actor, t.id)]
    raw = _raw_form(await request.form())

    # 權限先於一切：沒有這一關，任何登入者都能拿別家品牌的 tenant_id
    # 預覽出對方的會員名單與人數（2026-09-01 稽核抓過同型 IDOR）。
    if raw["tenant_id"].isdigit() and not _allowed(actor, int(raw["tenant_id"])):
        return _forbidden()

    try:
        _, block = await _build_preview(request.app.state.pool, raw)
    except ValueError as exc:
        # ComposeError / MessageError / SegmentError / BroadcastError 都是 ValueError。
        # 一起接是因為對使用者而言它們是同一件事：「這一組還不能用，原因是這句話」。
        return _new_page(tenants, raw, error=str(exc))
    return _new_page(tenants, raw, preview_block=block)


# ------------------------------------------------------------------ 建立草稿

@router.post("/create")
async def create_campaign(request: Request,
                          csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _forbidden()
    tenants = [t for t in request.app.state.tenants.all() if _allowed(actor, t.id)]
    raw = _raw_form(await request.form())

    # 與 preview 同一道關卡，而且是**這個端點自己**檢查，不是靠前一頁檢查過了。
    # 前一頁的檢查擋不住直接對這支端點送表單的人。
    if raw["tenant_id"].isdigit() and not _allowed(actor, int(raw["tenant_id"])):
        return _forbidden()

    try:
        tenant_id, criteria = _criteria_from_form(raw)
        if not _allowed(actor, tenant_id):
            return _forbidden()
        messages, _warnings = message_compose.compose(raw["markup"])
        campaign_id = await broadcast.create_campaign(
            request.app.state.pool,
            tenant_id=tenant_id,
            name=raw["name"],
            criteria=criteria,
            messages=messages,
            created_by=actor.username,
            channel_account_id=int(raw["channel_account_id"] or 0),
        )
    except ValueError as exc:
        return _new_page(tenants, raw, error=str(exc))
    logger.info("後台建立群發草稿 campaign=%s tenant=%s by=%s",
                campaign_id, tenant_id, actor.username)
    return RedirectResponse(f"/admin/campaigns/{campaign_id}", status_code=303)


# ------------------------------------------------------------------ 活動詳情

@router.get("/{campaign_id}", response_class=HTMLResponse)
async def campaign_detail(campaign_id: int, request: Request,
                          notice: str = Query(default=""),
                          error: str = Query(default=""),
                          csbot_admin: str | None = Cookie(default=None)):
    # 看，不做：一般客服要查得到這一檔給了誰、預估多少人，才有辦法回顧客的問題。
    actor, row = await _guard_view(request, csbot_admin, campaign_id)
    if actor is None:
        return row

    try:
        plan = await broadcast.preview_campaign(request.app.state.pool, campaign_id)
        estimate = plan["estimate"]
        body = f"""<div class="actions">
<span class="pill">對象 {estimate['recipients']} 人</span>
<span class="pill">訊息 {estimate['message_objects']} 則物件</span>
<span class="pill{' warn' if estimate['quota_cost'] else ''}">預估花 {estimate['quota_cost']} 則額度</span>
</div>
<pre>{_e(message_compose.preview_text(plan['messages']))}</pre>"""
    except ValueError as exc:
        # 條件或內容在存進去之後才變得解析不了（例如標籤被刪掉）。
        # 詳情頁還是要開得起來——開不起來的話，連「取消它」都做不到。
        body = (f"<div class='empty'><b>這一檔的預覽算不出來</b>"
                f"<span>{_e(exc)}<br>內容仍在資料庫裡，你可以直接取消它。</span></div>")

    criteria = _criteria_summary(_as_dict(row["criteria"]))
    can_act = row["status"] in (broadcast.DRAFT, broadcast.APPROVED)

    actions = []
    if row["status"] == broadcast.DRAFT:
        actions.append(
            f"<form method='post' action='/admin/campaigns/{campaign_id}/approve'>"
            f"<button>審核通過</button></form>")
    if can_act:
        # 取消要 confirm：它是這一頁唯一「按下去就回不去」的動作。
        # 已審核的活動被取消掉，等於一份寫好的內容要重寫一次。
        actions.append(
            f"<form method='post' action='/admin/campaigns/{campaign_id}/cancel' "
            f"onsubmit=\"return confirm('確定取消這一檔群發？取消後不能再審核或送出，"
            f"要重發必須重新建立一檔。')\">"
            f"<input type='hidden' name='reason' value='後台人工取消'>"
            f"<button class='danger'>取消這一檔</button></form>")
    actions.append(
        f"<form method='post' action='/admin/campaigns/{campaign_id}/dry-run'>"
        f"<button class='ghost'>預演（不會送出）</button></form>")

    error_row = (f"<p class='muted'>最後一次錯誤：{_e(row['last_error'])}</p>"
                 if row["last_error"] else "")

    head = f"""<div class="card"><h2>{_e(row['name'])} {_status_pill(row['status'])}</h2>
<p>{criteria}</p>
<p class="muted">建立：{_e(row['created_by'])} · {_time(row['created_at'])}　|
審核：{_e(row['approved_by']) if row['approved_by'] else '尚未審核'} · {_time(row['approved_at'])}　|
結束：{_time(row['finished_at'])}　|　送出 {row['sent_count']} · 失敗 {row['failed_count']}</p>
{error_row}
{body}
<div class="actions" style="margin-top:14px">{''.join(actions)}
<a href="/admin/campaigns">回活動清單</a></div>
<p class="muted">這一頁沒有送出鈕。要真的發出去，請把<b>活動編號 {campaign_id}</b>
與收件人名單交給工程端。</p></div>"""
    return _page(f"群發：{row['name']}", _flash(notice, error) + head + _SEND_RULES_NOTICE)


# ------------------------------------------------------------------ 審核

@router.post("/{campaign_id}/approve")
async def approve_campaign(campaign_id: int, request: Request,
                           csbot_admin: str | None = Cookie(default=None)):
    actor, row = await _guard_act(request, csbot_admin, campaign_id)
    if actor is None:
        return row
    if is_emergency_admin(actor):
        # 審核的全部價值就是「出事時查得到是誰按的」，而緊急權杖的稽核 user_id
        # 是 NULL、權杖不會過期也撤銷不掉。用它審核等於在紀錄上簽一個查不到的名字。
        # 比照 admin.py 對知識發布與班表的處置：救援可以看，不可以背書。
        return _forbidden()
    try:
        await broadcast.approve(request.app.state.pool, campaign_id, actor.username)
    except broadcast.BroadcastError as exc:
        return RedirectResponse(f"/admin/campaigns/{campaign_id}?error={quote(str(exc))}",
                                status_code=303)
    logger.info("後台審核群發 campaign=%s by=%s", campaign_id, actor.username)
    return RedirectResponse(
        f"/admin/campaigns/{campaign_id}?notice="
        + quote("已審核。提醒：審核不會送出任何訊息，真正的送出仍由工程端帶名單執行。"),
        status_code=303)


# ------------------------------------------------------------------ 取消

@router.post("/{campaign_id}/cancel")
async def cancel_campaign(campaign_id: int, request: Request,
                          csbot_admin: str | None = Cookie(default=None)):
    actor, row = await _guard_act(request, csbot_admin, campaign_id)
    if actor is None:
        return row
    form = await request.form()
    reason = str(form.get("reason", "") or "後台人工取消").strip()[:200]
    try:
        await broadcast.cancel(request.app.state.pool, campaign_id,
                               f"{reason}（{actor.username}）")
    except broadcast.BroadcastError as exc:
        return RedirectResponse(f"/admin/campaigns/{campaign_id}?error={quote(str(exc))}",
                                status_code=303)
    logger.info("後台取消群發 campaign=%s by=%s", campaign_id, actor.username)
    return _back(notice=f"已取消「{row['name']}」。")


# ------------------------------------------------------------------ 預演

@router.post("/{campaign_id}/dry-run", response_class=HTMLResponse)
async def dry_run_campaign(campaign_id: int, request: Request,
                           csbot_admin: str | None = Cookie(default=None)):
    """預演：把真的送出去會發生的事整個算一遍，然後什麼都不做。

    這是後台能走到的最遠一步。呼叫的是與真實送出**同一支**函式
    （broadcast_sender.send_campaign），只是不帶 apply——這一點很重要：
    另外寫一套「預演邏輯」的話，預演與實際遲早會不一致，而不一致的預演
    比沒有預演更危險，因為人會照著它按下送出。

    apply 這裡寫死成 False 而不是接參數。接參數的話，這支端點就只差
    一個表單欄位就能變成真的送出鈕，而那個欄位遲早會有人加。
    """
    actor, row = await _guard_act(request, csbot_admin, campaign_id)
    if actor is None:
        return row

    form = await request.form()
    # 收件人有兩個來源：勾選框與貼上的識別碼。
    #
    # 勾選框是主要的那個，理由是 2026-09-07 團隊 說「我截圖給你他們的暱稱」——
    # 那句話本身就說明了問題：**推播要的是 userId，而人記得住的是暱稱。**
    # 做一個要人手貼機器識別碼的欄位，等於把翻譯工作丟給使用者，
    # 而他會拿一個翻不出來的東西（暱稱）來試。
    #
    # 貼上那個欄位留著，但降級成 details 裡的次要入口：名單很長時複製貼上仍然快。
    picked = [str(v).strip() for v in form.getlist("pick") if str(v).strip()]
    extra = [line.strip()
             for line in str(form.get("allow_list_typed", "") or "").splitlines()
             if line.strip()]
    # 順序去重：勾選在前、貼上在後，同一個人只算一次。
    typed = list(dict.fromkeys(picked + extra))

    pool = request.app.state.pool
    try:
        # 先把整組分眾名單抓出來：一來要拿暱稱把識別碼翻成人看得懂的名字，
        # 二來「沒有指定名單」時的預演對象就是它。
        # 注意這只是**預演**的預設，真實送出永遠要有人明確給名單——
        # send_campaign 對空名單是拒絕，不是「發給全部」。
        recipients = await broadcast.recipients_for(pool, campaign_id)
        names = {r["external_user_id"]: (r["display_name"] or "") for r in recipients}
        allow = typed or [r["external_user_id"] for r in recipients]
        report = await broadcast_sender.send_campaign(
            pool, campaign_id, allow_list=allow, apply=False)
    except ValueError as exc:
        return RedirectResponse(f"/admin/campaigns/{campaign_id}?error={quote(str(exc))}",
                                status_code=303)

    # 勾選清單：一列一個人，看得到的是暱稱，值是 userId。
    # 上限 200：分眾幾千人時把每個人都畫出來，頁面會比報表頁還長，
    # 而「挑幾個人試發」這件事本來就不會在幾千人裡挑。超過就說清楚只列了前面幾個。
    _PICK_LIMIT = 200
    picked_set = set(typed)
    picker = "".join(
        f"<label style='display:block;padding:2px 0'>"
        f"<input type='checkbox' name='pick' "
        f"value='{_e(r['external_user_id'])}'"
        f"{' checked' if r['external_user_id'] in picked_set else ''}> "
        f"{_e(r['display_name'] or '（沒有暱稱）')}"
        f" <span class='muted'>{_e(_mask_identifier(r['external_user_id']))}</span></label>"
        for r in recipients[:_PICK_LIMIT])
    if not recipients:
        picker = ("<p class='muted'>這組分眾目前算不到任何人，所以沒有人可以勾。"
                  "先回活動詳情確認條件。</p>")
    elif len(recipients) > _PICK_LIMIT:
        picker += (f"<p class='muted'>分眾共 {len(recipients)} 人，這裡只列出前 "
                   f"{_PICK_LIMIT} 個可勾選。要對整組預演就一個都不要勾。</p>")

    def line(item: dict) -> str:
        user_id = item.get("external_user_id", "")
        skipped = item.get("status") == broadcast_sender.SKIPPED
        return (f"<tr><td>{_e(names.get(user_id) or '（沒有暱稱）')}</td>"
                f"<td>{_e(_mask_identifier(user_id))}</td>"
                f"<td><span class='pill {'idle' if skipped else 'ok'}'>"
                f"{'會被跳過' if skipped else '會收到'}</span></td>"
                f"<td>{_e(item.get('reason') or '—')}</td></tr>")

    rows_html = "".join(line(d) for d in report.details) or (
        "<tr><td colspan=4><div class='empty'><b>這一次預演對不到任何人</b>"
        "<span>可能是分眾條件現在對不到人，或你填的收件人名單與分眾結果沒有交集。<br>"
        "先回活動詳情看「對象 N 人」，再確認名單裡的識別碼是不是這個品牌的。</span>"
        "</div></td></tr>")

    scope = (f"你指定的 {len(typed)} 個收件人" if typed
             else f"整組分眾（{len(recipients)} 人）")
    box = f"""<div class="card"><h2>預演結果：{_e(row['name'])}</h2>
<p class="muted">預演對象：{_e(scope)}。<b>這一次沒有送出任何訊息、沒有扣任何額度、
也沒有在送達紀錄裡寫任何一筆。</b></p>
<div class="actions">
<span class="pill">計畫 {report.planned} 人</span>
<span class="pill idle">會被跳過 {report.skipped} 人</span>
<span class="pill warn">真的送出時會花 {max(report.planned - report.skipped, 0)} 則額度</span>
<span class="pill ok">實際已花 {report.quota_used} 則</span>
</div>
<p class="muted">「會被跳過」是疲勞控制擋下來的：同一個人短時間內被主動敲太多次，
訊息會愈來愈像騷擾。原因欄寫的就是之後顧客問「為什麼我沒收到」時的答案。</p>
<table><tr><th>暱稱</th><th>識別碼</th><th>預演結果</th><th>原因</th></tr>{rows_html}</table>
<h2 style="margin-top:18px">挑收件人，再預演一次</h2>
<p class="muted">勾誰就對誰預演，一個都不勾＝對整組分眾預演。
先勾自己，就能確認「真的送出時我會不會收到」。<br>
<b>看得到暱稱就不必碰識別碼</b>——底下的勾選框會自己帶上對應的 LINE userId。</p>
<form method="post" action="/admin/campaigns/{campaign_id}/dry-run">
<div style="max-height:220px;overflow-y:auto;border:1px solid var(--line);border-radius:6px;padding:8px">{picker}</div>
<details style="margin-top:8px"><summary class="muted">或直接貼識別碼（一行一個）</summary>
<textarea name="allow_list_typed" rows="3"
 placeholder="U0000000000000000000000000000000">{_e(chr(10).join(extra))}</textarea>
<p class="muted">名單裡沒有的人貼在這裡也沒用：分眾算不到的人本來就不會收到。
這個欄位是給「名單很長、想用複製貼上」的情況。</p></details>
<div class="actions" style="margin-top:8px"><button>依上面的選擇再預演一次</button>
<a href="/admin/campaigns/{campaign_id}">回活動詳情</a></div></form></div>"""
    # 送出鈕只長在這一頁，而且只在「這次預演有指定收件人」時才出現。
    #
    # 為什麼綁在 typed 而不是永遠顯示：預演可以不指定收件人（那時對整組分眾算），
    # 而那份計畫**不是**按下去會送的那份。永遠顯示一顆鈕的話，看完「整組 300 人」
    # 的預演、按下去卻只送給空名單（被拒絕）——或更糟，哪天有人「順手」讓它
    # 預設帶整組，那顆鈕就變成一鍵發給所有人。
    # 綁在 typed 上，畫面上看到的名單與按下去會送的名單永遠是同一份。
    send_box = ""
    if typed:
        will_send = max(report.planned - report.skipped, 0)
        rows_list = "".join(f"<li>{_e(names.get(u) or '（沒有暱稱）')}"
                            f" <span class='muted'>{_e(_mask_identifier(u))}</span></li>"
                            for u in typed)
        send_box = f"""<div class="card" style="border-color:var(--st-danger)">
<h2>真的送出給上面這 {len(typed)} 個人</h2>
<p class="muted">按下去會**立刻**用這個品牌的 LINE 官方帳號推播，送出去收不回來，
而且會花掉 <b>{will_send}</b> 則額度。已經收到過這一檔的人不會再收到。</p>
<ul style="margin:0 0 10px 20px">{rows_list}</ul>
<form method="post" action="/admin/campaigns/{campaign_id}/send">
<input type="hidden" name="allow_list" value="{_e(chr(10).join(typed))}">
<div class="actions"><button class="danger">確定送出給這 {len(typed)} 個人</button>
<a href="/admin/campaigns/{campaign_id}">先不要，回活動詳情</a></div></form></div>"""
    return _page(f"預演：{row['name']}", box + send_box + _SEND_RULES_NOTICE)


@router.post("/{campaign_id}/send", response_class=HTMLResponse)
async def send_campaign_now(campaign_id: int, request: Request,
                            csbot_admin: str | None = Cookie(default=None)):
    """真的送出。**這是整個後台唯一一個會讓顧客手機響的端點。**

    走的是與預演**同一支** `broadcast_sender.send_campaign`，只差 apply=True。
    另寫一套送出邏輯的話，預演與實際遲早不一致，而不一致的預演比沒有預演更危險
    ——人會照著它按下送出。

    收件人只從表單來，而且空的直接擋在這裡。底層本來就會拒絕空名單，
    這裡再擋一次不是重複：底層拒絕時人看到的是一句程式錯誤，
    這裡擋下來時人看到的是「你還沒指定要發給誰」。
    """
    actor, row = await _guard_act(request, csbot_admin, campaign_id)
    if actor is None:
        return row

    form = await request.form()
    allow = [line.strip() for line in str(form.get("allow_list", "") or "").splitlines()
             if line.strip()]
    if not allow:
        return RedirectResponse(
            f"/admin/campaigns/{campaign_id}?error="
            + quote("沒有指定收件人。請先預演並在名單欄填上要收到的人。"),
            status_code=303)

    pool = request.app.state.pool
    token = await _line_token_for(pool, row["tenant_id"])
    if not token:
        return RedirectResponse(
            f"/admin/campaigns/{campaign_id}?error="
            + quote("這個品牌還沒設定 LINE 官方帳號憑證，送不出去。請先到品牌管理填。"),
            status_code=303)

    try:
        report = await broadcast_sender.send_campaign(
            pool, campaign_id, allow_list=allow, apply=True, access_token=token)
    except ValueError as exc:
        return RedirectResponse(f"/admin/campaigns/{campaign_id}?error={quote(str(exc))}",
                                status_code=303)

    logger.info("群發送出 campaign=%s by=%s 指定 %s 人、實際送 %s 則",
                campaign_id, actor.username, len(allow), report.quota_used)
    sent = max(report.planned - report.skipped, 0)
    lines = "".join(
        f"<tr><td>{_e(_mask_identifier(d.get('external_user_id', '')))}</td>"
        f"<td>{_e(d.get('status', ''))}</td><td>{_e(d.get('reason', '') or '—')}</td></tr>"
        for d in report.details)
    box = f"""<div class="card"><h2>已送出：{_e(row['name'])}</h2>
<div class="grid">
<span class="pill ok">送出 {sent} 人</span>
<span class="pill idle">跳過 {report.skipped} 人</span>
<span class="pill warn">花掉 {report.quota_used} 則額度</span>
</div>
<p class="muted">「跳過」不是失敗：可能是他已經收過這一檔，也可能是疲勞控制擋下來的
——原因欄寫的就是之後顧客問「為什麼我沒收到」時的答案。</p>
<table><tr><th>識別碼</th><th>結果</th><th>原因</th></tr>{lines}</table>
<div class="actions" style="margin-top:12px">
<a href="/admin/campaigns/{campaign_id}">回活動詳情</a></div></div>"""
    return _page(f"已送出：{row['name']}", box + _SEND_RULES_NOTICE)
