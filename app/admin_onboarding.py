"""品牌上線清單：每個品牌九格內容哪幾格還空著、去哪裡填。

## 為什麼有這一頁

2026-09-06 把後台缺口盤點分成「工程缺口／營運內容／產品決策」三類之後，
正式庫實查的結果是：四個品牌、十種內容、**四十格裡三十九格是空的**
（其中一種後來確認是幽靈欄，理由見下面 SETTING_CELLS 後面那段）——
沒有標籤、沒有表單、沒有旅程、沒有群發、沒有圖文選單、沒有據點、沒有抽獎，
招呼語與通知信箱四個品牌全空。房子蓋好兩週，一個人都沒搬進去。

原因不是功能沒做（各頁都在、各自有建立的入口），是**沒有一頁告訴人「你還有哪幾格要填、去哪裡填」**。
每個品牌管理者要自己走完九個頁面才知道自己缺什麼，而沒有人會這樣走。
這一頁把那張盤點表變成畫面：一列一個品牌、一欄一格內容，空的那格直接給「去填」的連結。

## 兩個非做不可的區分

**1. 「還沒填」與「查詢失敗」要分開。** 這個 repo 2026-09-06 才為此吃過虧：智慧學習審核台
form=0/button=0，判成「按鈕沒做」；實際是分析腳本的 SQL 有空號參數、每次跑都死在第一個查詢，
頁面從來沒載到過資料。**一頁只會說「0」的清單，會把「表壞了」顯示成「還沒填」**，
然後有人照著去填、填不進去、以為是自己不會用。所以每一格的查詢各自 try，
失敗的格子印「查詢失敗＋原因」，而不是 0。

**2. 品牌牆。** 這一頁一次列出所有品牌的內容狀態，正是最容易外洩的形狀——
「隔壁品牌有沒有做群發」是別人的營運量。品牌清單用 `_allowed()` 過濾，
所有查詢的 `tenant_id = ANY($1)` 只帶過濾後的名單；非全域 admin 看不到別家那一列。

## 為什麼獨立成一個檔

`app/admin.py` 四千多行、多寫者熱檔。這一頁只讀、不改任何東西，
查詢與呈現放在一起最好懂，掛載與側欄連結由主線在 `main.py`／`admin.py` 那一側加。
"""
from __future__ import annotations

import html
import json
import logging

from fastapi import APIRouter, Cookie, Request
from fastapi.responses import HTMLResponse

from .admin import _allowed, _authed, _forbidden, _login_page, _page, actor_from_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/onboarding")

# 品牌層設定（存在 tenants.settings JSONB 裡）。(key, 顯示名, 去填的頁, 空著的後果)
SETTING_CELLS = (
    ("welcome_text", "招呼語", "/admin/tenants",
     "新好友收到的第一句話。空的話用只帶品牌名的通用招呼——通用而正確，好過具體而錯誤。"),
    ("notify_email", "通知信箱", "/admin/tenants",
     "轉真人通知寄去哪。空的話寄到全域信箱，信裡有顧客的聯絡方式與整段對話。"),
)
# 這裡本來還有第三格「不打擾時段」（`quiet_hours`），2026-09-07 拿掉。
#
# 它是從盤點表抄過來的**幽靈欄**：全 repo 只有這個檔把 `quiet_hours` 當成
# `tenants.settings` 的鍵。品牌管理頁沒有這個欄位、`save_tenant` 不寫它，
# 執行期用的是 `message_personalize.DEFAULT_QUIET_HOURS = (21, 8)` 這個
# 寫死的常數，從來不讀設定。
#
# 所以那一格會**永遠**顯示「還沒填」，而「去填」到 /admin/tenants 也填不了——
# 這正是這一頁自己在防的那種東西的下一層：不是「連結指到打不開的頁」，
# 是「連結指到打得開、但那一格在那裡根本不存在」的頁。
#
# 測試抓不到它：`test_e` 問的是「目標路徑底下有沒有任何 POST」，
# 品牌管理頁有「建立品牌／存檔」，所以永遠綠。它沒問
# 「這一格對應的欄位能不能在那一頁寫進去」。
#
# 底層的產品缺口（不打擾時段目前不能按品牌設定）另外記在給 團隊 的清單上。
# 等真的有後台欄位了再把這一格加回來。

# 各自一張表的內容。(表名, 顯示名, 去填的頁, 空著的後果, 額外條件)
# 表名來自這個固定清單、不來自任何輸入，所以下面組 SQL 用 f-string 是安全的。
TABLE_CELLS = (
    ("member_tags", "標籤", "/admin/form-setup",
     "分眾與群發靠標籤撈人，沒貼標就撈不到任何人。", ""),
    ("forms", "表單", "/admin/form-setup",
     "問卷、報名、預約都是表單；沒有表單就收不到顧客主動留的資料。", ""),
    ("journeys", "自動旅程", "/admin/journeys",
     "加好友後幾天發什麼，沒設就什麼都不會自動發。", ""),
    ("broadcast_campaigns", "群發活動", "/admin/campaigns/new",
     "一檔都沒建過，代表這個品牌還沒主動聯絡過任何人。", ""),
    ("rich_menus", "圖文選單", "/admin/rich-menus",
     "顧客打開聊天室看到的按鈕區；沒有的話顧客只能打字。", "AND deleted_at IS NULL"),
    ("pickup_points", "據點", "/admin/catalog",
     "顧客問「哪裡買」時機器人答不出來。", ""),
    ("lotteries", "抽獎", "/admin/lottery",
     "沒有活動就沒有理由讓顧客回來。", ""),
)

# 查詢失敗時的標記。字面值放常數，測試比對用同一個，不會因為改措辭而漂移。
QUERY_FAILED = "查詢失敗"


def _e(value) -> str:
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


async def _table_counts(pool, table: str, extra_where: str, tenant_ids: list[int]):
    """一張表、各品牌各幾筆。回傳 ({tenant_id: n}, None) 或 ({}, 失敗原因)。

    一張表一句 try：`lotteries` 壞了不該讓「標籤」那一格也顯示不出來，
    而且失敗要回**原因**，不是回 0——0 是「還沒填」的意思，這裡不是。
    """
    sql = (f"SELECT tenant_id, count(*) AS n FROM {table} "
           f"WHERE tenant_id = ANY($1::int[]) {extra_where} GROUP BY tenant_id")
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(sql, tenant_ids)
    except Exception as exc:  # noqa: BLE001 - 這裡的目的就是把任何失敗變成畫面上的一格
        logger.warning("上線清單查 %s 失敗：%s", table, type(exc).__name__)
        return {}, f"{type(exc).__name__}: {str(exc)[:80]}"
    return {r["tenant_id"]: int(r["n"]) for r in rows}, None


async def _settings_of(pool, tenant_ids: list[int]) -> dict[int, dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, settings FROM tenants WHERE id = ANY($1::int[])", tenant_ids)
    return {r["id"]: _as_dict(r["settings"]) for r in rows}


def _setting_filled(settings: dict, key: str) -> bool:
    value = settings.get(key)
    if isinstance(value, str):
        return bool(value.strip())
    return value is not None


def _cell_html(*, filled: bool, count: int | None, href: str, failure: str | None) -> str:
    if failure:
        # 壞了就說壞了。連結照給——人到了那一頁會看到同一個錯，那才是對的。
        return (f"<span class='pill warn' title='{_e(failure)}'>{QUERY_FAILED}</span>"
                f"<br><small class='muted'>{_e(failure)}</small>")
    if filled:
        label = f"已填 {count}" if count is not None else "已填"
        return f"<span class='pill ok'>{label}</span>"
    # 一個元素、字要短。原本是「還沒填」藥丸＋另起的「去填 →」連結，九欄擠在 1073px 裡
    # 每格折成兩行，列高 79px；第一版改成「還沒填 → 去填」加 nowrap，九顆各 110px 反而
    # 撐爆表格、品牌名被擠成三行、列高變 121 還多出橫向捲軸（2026-09-07 兩次實測）。
    # 所以藥丸只剩兩個字，「還沒填」這個狀態由頁首圖例與 title 說。
    return (f"<a class='pill idle' href='{href}' title='這一格還沒填，按這裡去填'>去填 →</a>")


@router.get("", response_class=HTMLResponse)
async def onboarding_page(request: Request, csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _forbidden()
    tenants = [t for t in request.app.state.tenants.all() if _allowed(actor, t.id)]
    if not tenants:
        # 沒有任何品牌可看的帳號。不是錯誤，是這個人還沒被授權任何品牌。
        return _page("品牌上線清單", """<div class="card"><h2>品牌上線清單</h2>
<div class="empty"><b>你的帳號還沒有被授權任何品牌</b>
<span>請管理員在「帳號與稽核」把品牌指派給你，指派之後這裡就會列出來——那一頁只有管理員開得了，所以這裡不放連結。</span></div></div>""")

    pool = request.app.state.pool
    tenant_ids = [t.id for t in tenants]
    settings = await _settings_of(pool, tenant_ids)
    counts: dict[str, tuple[dict[int, int], str | None]] = {}
    for table, _label, _href, _why, extra in TABLE_CELLS:
        counts[table] = await _table_counts(pool, table, extra, tenant_ids)

    head = "".join(f"<th>{_e(label)}</th>" for _k, label, _h, _w in SETTING_CELLS) + \
        "".join(f"<th>{_e(label)}</th>" for _t, label, _h, _w, _x in TABLE_CELLS)
    rows = []
    filled_total = 0
    failed_total = 0
    for t in tenants:
        cells = []
        s = settings.get(t.id, {})
        for key, _label, href, _why in SETTING_CELLS:
            ok = _setting_filled(s, key)
            filled_total += ok
            # 2026-09-07：品牌設定頁一次列全部品牌、只展開一張；帶 ?brand= 讓「去填」
            # 直接展開這一列的品牌，而不是展開第一家、要人自己往下找。
            here = f"{href}?brand={_e(t.slug)}#{_e(t.slug)}"
            cells.append(f"<td>{_cell_html(filled=ok, count=None, href=here, failure=None)}</td>")
        for table, _label, href, _why, _x in TABLE_CELLS:
            per_tenant, failure = counts[table]
            n = per_tenant.get(t.id, 0)
            if failure:
                failed_total += 1
            else:
                filled_total += n > 0
            cells.append(f"<td>{_cell_html(filled=n > 0, count=n, href=href, failure=failure)}</td>")
        rows.append(f"<tr><td><b>{_e(t.name)}</b><div class='muted'>{_e(t.slug)}</div></td>"
                    f"{''.join(cells)}</tr>")

    total_cells = len(tenants) * (len(SETTING_CELLS) + len(TABLE_CELLS))
    legend = "".join(
        f"<li><b>{_e(label)}</b>：{_e(why)}</li>"
        for _k, label, _h, why in SETTING_CELLS
    ) + "".join(
        f"<li><b>{_e(label)}</b>：{_e(why)}</li>"
        for _t, label, _h, why, _x in TABLE_CELLS
    )
    failed_note = ""
    if failed_total:
        failed_note = (f"<p class='muted'><span class='pill warn'>{QUERY_FAILED}</span> 的格子是"
                       f"<b>查詢本身壞了</b>，不是還沒填——把游標移上去看原因，並通知維運。"
                       f"這一格不算進「已填」也不算進「還沒填」。</p>")

    return _page("品牌上線清單", f"""<div class="card"><h2>品牌上線清單</h2>
<p class="muted">一列一個品牌、一欄一種內容。<span class="pill idle">還沒填</span> 的格子按「去填」就到能建的那一頁；
<span class="pill ok">已填</span> 後面的數字是現在有幾筆。你只會看到自己管得到的品牌。</p>
<p class="muted">{len(tenants)} 個品牌、{total_cells} 格，已填 <b>{filled_total}</b> 格。</p>
{failed_note}
<table><tr><th>品牌</th>{head}</tr>{''.join(rows)}</table></div>
<div class="card"><h2>每一格空著會怎樣</h2>
<ul style="margin:0;padding-left:20px">{legend}</ul></div>""")
