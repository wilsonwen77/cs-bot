"""貼標規則套用：選一種事件、選一個來源、選一個標籤，按一下，做過那件事的人全部貼上那個標籤。

## 兩個用途

| 用途 | 場景 |
|---|---|
| 新的分組 | 朋友各按一顆「我是媽媽／學生／上班族」→ 貼標 → 用標籤分三檔群發（團隊 2026-09-07 的劇本）|
| 補救 | 表單完成貼標壞掉那段期間（標籤跨品牌、三份全貼失敗只留 warning），填完卻沒被貼標的人一次補回來 |

第二個用途值得寫出來：`member_tags.apply_rule` 的回溯特性不是附加價值，它是「靜默失敗可以被補救」
的唯一途徑——事件早就記在 `member_events`，規則可以事後才寫、寫完立刻套到過去所有資料，
重跑只補新的人。沒有它，那批人就永遠遺失了。所以這一頁**刻意不做「儲存規則」**：那要開新表
（schema、L 級）加排程器，而「需要時按一下」在功能上等價。

## 三件非做不可的事

1. **品牌牆。** 這一頁**寫入**別人的會員標籤，漏了牆不是看到、是改到。品牌清單用 `_allowed()`
   過濾，網址上指定的品牌不在權限內就 `_forbidden()`（與「不存在」同一種回應）。
2. **事件與來源從資料裡撈、分兩層選，不讓人打字。** 打錯字的症狀是「套用了、0 人」，跟「真的
   沒有人符合」長得一模一樣。先選事件種類（`menu_click`、`form_submit`、`link_click`…，
   只列這個品牌實際發生過的），再選那一種底下的來源——`menu:xxx` 與 `form:xxx` 前綴不同，
   混成一張扁平清單會讓人選到不可能配對的組合。標籤只列這個品牌現有、還在用的。
3. **0 要說清楚是哪一種 0。** 套完顯示三個數：符合的人、新貼上的人、本來就有的人。
   「沒有人符合」與「這些人本來就都有這個標籤」是兩種結果，只顯示「新貼上 0 人」會把兩者混成一句。
"""
from __future__ import annotations

import html
import logging
from urllib.parse import urlencode

from fastapi import APIRouter, Cookie, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import forms, member_activity, member_tags
from .admin import (_allowed, _authed, _forbidden, _login_page, _page,
                    actor_from_token, no_brand_empty_state)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/tag-rules")

# 動得了貼標的角色，跟群發同一組：貼標決定誰會收到訊息，守的東西一樣。
_ACT_ROLES = frozenset({"admin", "supervisor"})

# 來源下拉的 value：`event_type` 一個字＝不分來源；`event_type|source`＝只算那個來源。
SEP = "|"
ANY_SOURCE = "全部來源"

# 第一層：這個品牌實際發生過的事件種類，各幾個人做過。people 算「人」不算「次」：
# 同一個人按三次選單是一個人，貼標也只貼一次。品牌牆寫在 JOIN 與 WHERE 兩處，
# 跟 member_tags._APPLY_RULE 同一個形狀。
_EVENT_TYPES = """
    SELECT e.event_type, count(DISTINCT e.member_id)::int AS people
      FROM member_events e
      JOIN members m ON m.id = e.member_id AND m.tenant_id = $1
     WHERE e.tenant_id = $1
     GROUP BY e.event_type
     ORDER BY e.event_type
"""

# 第二層：所選事件種類底下有哪些來源。來源是 NULL 的事件（純聊天的 message）不單獨列——
# 它們沒有來源可以挑，而「全部來源」正是它們的意思。
_SOURCES_OF = """
    SELECT e.source, count(DISTINCT e.member_id)::int AS people
      FROM member_events e
      JOIN members m ON m.id = e.member_id AND m.tenant_id = $1
     WHERE e.tenant_id = $1 AND e.event_type = $2 AND e.source IS NOT NULL
     GROUP BY e.source
     ORDER BY e.source
"""

# 符合條件的人數（套用前先算，套用後拿它減新貼上的人＝本來就有的人）。
# 條件要跟 member_tags._APPLY_RULE 一模一樣（含 payload status），不然「符合 N 人」
# 會多算候補者，減出來的「本來就有」就是錯的。
_MATCHED = """
    SELECT count(DISTINCT e.member_id)::int
      FROM member_events e
      JOIN members m ON m.id = e.member_id AND m.tenant_id = $1
     WHERE e.tenant_id = $1 AND e.event_type = $2
       AND ($3::text IS NULL OR e.source = $3)
       AND ($4::text IS NULL OR (e.payload::jsonb)->>'status' = $4)
"""


def _status_filter(source: str | None) -> str | None:
    """表單事件只算正取。

    record_form_submit 對正取與候補記的是同一種事件、同一個 source（form:<slug>），
    差別只在 payload.status；而 forms.submit 只給正取貼完成標籤。這一頁「補回表單標籤」
    若不跟著只算正取，候補者會被一起補進「已報名」——那個標籤最常見的用途是發活動通知，
    代價是活動當天多來一群沒座位的人（Codex 2026-09-07 審查 Major 2）。
    選單點擊等事件沒有 status，不過濾。
    """
    if source and source.startswith(member_activity.FORM_PREFIX):
        return forms.SUBMITTED
    return None

_TAGS = """
    SELECT slug, name FROM member_tags
     WHERE tenant_id = $1 AND is_active
     ORDER BY slug
"""


def _e(value) -> str:
    return html.escape("" if value is None else str(value))


def _split_event(raw: str) -> tuple[str, str | None]:
    """把來源下拉的 value 拆回 (event_type, source)。source 為 None＝不分來源。"""
    raw = (raw or "").strip()
    if SEP in raw:
        event_type, source = raw.split(SEP, 1)
        return event_type.strip(), (source.strip() or None)
    return raw, None


def _allowed_tenants(request: Request, actor) -> list:
    return [t for t in request.app.state.tenants.all() if _allowed(actor, t.id)]


def _pick_tenant(tenants: list, raw: str | int | None):
    """網址／表單指定的品牌。不在權限內＝不存在，兩者回同一個 None，由呼叫端 _forbidden()。

    只是「忽略無效參數、顯示第一個」的話，看起來沒事，但它讓人以為自己在看
    A 品牌而其實在對 B 品牌貼標。
    """
    if raw in (None, ""):
        return tenants[0] if tenants else None
    try:
        wanted = int(raw)
    except (TypeError, ValueError):
        return None
    return next((t for t in tenants if t.id == wanted), None)


async def _event_types(pool, tenant_id: int) -> list[dict]:
    async with pool.acquire() as conn:
        return [dict(r) for r in await conn.fetch(_EVENT_TYPES, tenant_id)]


async def _sources_of(pool, tenant_id: int, event_type: str) -> list[dict]:
    async with pool.acquire() as conn:
        return [dict(r) for r in await conn.fetch(_SOURCES_OF, tenant_id, event_type)]


async def _tags(pool, tenant_id: int) -> list[dict]:
    async with pool.acquire() as conn:
        return [dict(r) for r in await conn.fetch(_TAGS, tenant_id)]


def _result_banner(params) -> str:
    """套用之後的三個數。從網址參數來（PRG：按 F5 不會再套一次），只是顯示。"""
    if params.get("done") != "1":
        return ""
    try:
        matched = int(params.get("matched", ""))
        added = int(params.get("added", ""))
    except ValueError:
        return ""
    event = _e(params.get("event", ""))
    tag = _e(params.get("tag", ""))
    already = max(matched - added, 0)
    if matched == 0:
        verdict = "<b>沒有人做過這個事件</b>，所以沒有貼任何人。不是標籤壞了——是條件沒有人符合。"
    elif added == 0:
        verdict = f"這 <b>{matched}</b> 人<b>本來就都有</b>「{tag}」，這次沒有新增任何人。"
    else:
        verdict = (f"符合 <b>{matched}</b> 人，新貼上 <b>{added}</b> 人"
                   + (f"，另外 {already} 人本來就有這個標籤。" if already else "。"))
    return (f"<div class='card'><h2>套用結果</h2><p>事件「{event}」→ 標籤「{tag}」：{verdict}</p>"
            f"<p class='muted'>同一條規則可以隨時再按：它只會補上新做過這件事的人，不會重複貼。</p></div>")


@router.get("", response_class=HTMLResponse)
async def tag_rules_page(request: Request, csbot_admin: str | None = Cookie(default=None),
                         tenant_id: str = Query(default=""), event_type: str = Query(default="")):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _forbidden()
    tenants = _allowed_tenants(request, actor)
    if not tenants:
        # 2026-09-09 異質審查（F2）：原本不分角色一律說「你的帳號還沒有被授權」。
        # 這一頁全角色看得到，**管理員也會走到這裡**——而他的空白代表
        # 「一個啟用中的品牌都沒有」，叫他去請管理員授權是循環指路。
        empty = no_brand_empty_state(actor, "貼標規則綁在品牌上，沒有品牌就沒有規則可設。")
        return _page("貼標規則",
                     f'<div class="card"><h2>貼標規則</h2>{empty}</div>')
    tenant = _pick_tenant(tenants, tenant_id)
    if tenant is None:
        return _forbidden()

    pool = request.app.state.pool
    types = await _event_types(pool, tenant.id)
    tags = await _tags(pool, tenant.id)
    # 第一層：指定的事件種類不在這個品牌發生過的清單裡就退回第一種——它不是權限問題，
    # 只是打錯或那種事件還沒發生；退回第一種讓頁面照樣能用，而不是空白。
    chosen = next((t["event_type"] for t in types if t["event_type"] == event_type.strip()),
                  types[0]["event_type"] if types else "")
    sources = await _sources_of(pool, tenant.id, chosen) if chosen else []

    brand_links = " ".join(
        f"<a class='pill {'ok' if t.id == tenant.id else 'idle'}' href='/admin/tag-rules?tenant_id={t.id}'>{_e(t.name)}</a>"
        for t in tenants)
    can_act = actor.role in _ACT_ROLES

    if not types:
        # 2026-09-09：原本最後一句是「還沒有選單的話先到『圖文選單』建一個」。
        # `/admin/rich-menus` 在 `HIDDEN_HREFS` 裡（行銷功能暫時關閉），
        # **那句話叫人去一個側欄與總覽都找不到的頁**——跟 form-setup 是同一種形狀。
        # 改成指向現在真的打得開、也真的是前置條件的那一頁。
        form = ("<div class='empty'><b>這個品牌還沒有任何事件紀錄</b>"
                "<span>顧客填過表單、說過話、按過選單之後，這裡才會有事件可以選。"
                "空白通常代表還沒有人互動過，不是故障。<br>"
                "如果確定有顧客來過，先到 <a href='/admin/tenants'>品牌管理</a> "
                "確認這個品牌的 LINE 或網頁通道有接上。</span></div>")
    elif not tags:
        form = ("<div class='empty'><b>這個品牌還沒有標籤</b>"
                "<span>先到 <a href='/admin/form-setup'>表單設定</a> 底下建一個標籤，回來這裡就選得到。</span></div>")
    elif not can_act:
        form = ("<div class='empty'><b>你的角色看得到、套不了</b>"
                "<span>貼標決定誰會收到群發，與群發同一組角色（管理員、主管）才能套用。</span></div>")
    else:
        type_links = " ".join(
            f"<a class='pill {'ok' if t['event_type'] == chosen else 'idle'}' "
            f"href='/admin/tag-rules?{urlencode({'tenant_id': tenant.id, 'event_type': t['event_type']})}'>"
            f"{_e(t['event_type'])}（{t['people']} 人）</a>"
            for t in types)
        total = next(t["people"] for t in types if t["event_type"] == chosen)
        source_opts = (f"<option value='{_e(chosen)}'>{ANY_SOURCE}（{total} 人）</option>"
                       + "".join(f"<option value='{_e(chosen + SEP + s['source'])}'>"
                                 f"{_e(s['source'])}（{s['people']} 人）</option>" for s in sources))
        tag_opts = "".join(
            f"<option value='{_e(t['slug'])}'>{_e(t['name'] or t['slug'])}（{_e(t['slug'])}）</option>"
            for t in tags)
        form = f"""<p class="muted">1. 事件種類：{type_links}</p>
<form method="post" action="/admin/tag-rules/apply">
<input type="hidden" name="tenant_id" value="{tenant.id}">
<div class="grid">
<label><span>2. 做過「{_e(chosen)}」的人，來源</span><select name="event">{source_opts}</select></label>
<label><span>3. 貼上這個標籤</span><select name="tag_slug">{tag_opts}</select></label>
</div>
<div class="actions" style="margin-top:12px"><button>套用</button>
<span class="muted">回溯套到過去所有資料；再按一次只補新的人，不會重複貼。</span></div>
</form>"""

    return _page("貼標規則", f"""{_result_banner(request.query_params)}
<div class="card"><h2>貼標規則 <span class="muted">{_e(tenant.name)}</span></h2>
<p class="muted">品牌：{brand_links}</p>
<p class="muted">先選事件種類、再選來源、再選要貼的標籤，按套用。清單只列這個品牌實際發生過的事件；
選單按鈕的來源是 <code>menu:&lt;按鈕代號&gt;</code>、表單是 <code>form:&lt;表單代號&gt;</code>，括號裡是做過的人數。
表單貼標曾經壞過一段時間——填完卻沒被貼標的人，選「form_submit」＋那份表單、按套用，<b>正取的人</b>就補回來
（候補不貼，跟表單完成貼標同一條規矩）。</p>
{form}</div>""")


@router.post("/apply")
async def apply_tag_rule(request: Request, csbot_admin: str | None = Cookie(default=None),
                         tenant_id: str = Form(default=""), event: str = Form(default=""),
                         tag_slug: str = Form(default="")):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None or actor.role not in _ACT_ROLES:
        return _forbidden()
    # GET 可以有預設品牌（沒帶就顯示第一個，是體貼）；POST 不可以。表單一定會帶 tenant_id，
    # 沒帶就是不正常的請求——這時候猜一個等於替使用者決定要寫到哪裡，而成功訊息跟貼對了
    # 長得一模一樣。多品牌的主管會中：貼到「有權限的第一個品牌」而不自知。
    if not tenant_id.strip():
        return _forbidden()
    tenant = _pick_tenant(_allowed_tenants(request, actor), tenant_id)
    if tenant is None or not _allowed(actor, tenant.id):
        return _forbidden()
    event_type, source = _split_event(event)
    if not event_type or not tag_slug.strip():
        page = _page("貼標規則", "<div class='card'><h2>貼標規則</h2><p>事件與標籤都要選。</p></div>")
        page.status_code = 400
        return page

    pool = request.app.state.pool
    status = _status_filter(source)
    try:
        async with pool.acquire() as conn:
            matched = await conn.fetchval(_MATCHED, tenant.id, event_type, source, status)
        added = await member_tags.apply_rule(
            pool, tenant_id=tenant.id, tag_slug=tag_slug, event_type=event_type,
            event_source=source, payload_status=status,
            # 「誰貼的」記到來源那一層：日後要撤銷「按了媽媽鈕的人」這條，靠的就是它。
            source=f"rule:{event_type}" + (f":{source}" if source else ""))
    except ValueError as exc:
        # 標籤不在這個品牌裡（下拉是從資料撈的，走到這裡多半是手打的請求）。
        page = _page("貼標規則", f"<div class='card'><h2>貼標規則</h2><p>{_e(exc)}</p></div>")
        page.status_code = 400
        return page
    logger.info("貼標規則套用 tenant=%s event=%s source=%s tag=%s matched=%s added=%s by=%s",
                tenant.id, event_type, source, tag_slug, matched, added, actor.username)
    query = urlencode({"tenant_id": tenant.id, "event_type": event_type, "done": "1",
                       "event": event, "tag": tag_slug, "matched": matched, "added": added})
    return RedirectResponse(f"/admin/tag-rules?{query}", status_code=303)
