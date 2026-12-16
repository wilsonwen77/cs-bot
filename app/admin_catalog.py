"""商品與據點的後台：把兩個「只有工程師按得到」的能力交回給行銷。

`app/product_cards.py`（商品輪播卡）與 `app/pickup_points.py`（代購點查詢）
兩個模組都跑得動、測試也綠，但在這一刀之前**沒有任何畫面可以填第一筆資料**。
只能用 Python 呼叫函式的功能，對使用者而言等於不存在：資料表建好了、
卡片組得出來了，而永遠不會有第一個商品被建出來。這一頁補的就是那一段。

## 兩條紅線，這一頁一條都不繞過

**價格只有一個出口：`product_cards.price_text()`。**
沒填價格的商品，畫面上不出現價格那一行——不是顯示「請洽詢 NT$1,000 起」，
也不是拿同類商品代打。理由寫在 `app/product_cards.py` 開頭：一旦允許
「沒有價格時說點什麼」，那句話遲早會長出數字，而顧客會把它當成報價。
所以本檔案裡**唯一**會產生價格字串的地方是 `_price_cell`，而它只是把
`price_text()` 的回傳值放進 HTML；回空字串時印的是一句沒有任何數字的話。

**每一句 SQL 自己帶 tenant_id。**
本檔案不自己寫 SQL，全部走那兩個模組的資料層函式，而它們每一句都硬帶
`tenant_id = $1`。連編輯頁的網址都用 `/{tenant_id}/{slug}` 定址而不是流水號 id：
用 id 定址就得先查「這一列屬於誰」，那句查詢照定義帶不了品牌條件，
而且 id 是連號的——網址上改個數字就是別家品牌的商品（2026-09-01 稽核在
tenants/save 抓過同型 IDOR）。改用 (品牌, 代號) 定址之後，權限檢查是
`_allowed(actor, tenant_id)`，而品牌牆由 SQL 自己守著，兩者都不必靠人記得。

## 營業時間為什麼只有一份輸入

`sql/038` 選擇了「hours_text 是主、hours(JSONB) 是選填的附加品」，並且明白
寫下代價：兩欄會漂移——文字寫 09:00-18:00、JSONB 寫 10:00-19:00，顧客看到的是
前者，「現在有沒有開」算的是後者，而沒有人會發現。

後台這一側的做法不是再加一條「請填一致」的規則（那種規則只會被違反），
而是**不給人漂移的機會**：表單只收一份班表，
`pickup_points.hours_from_schedule()` 把它變成 JSONB，
`pickup_points.describe_hours()` 把同一份 JSONB 講成那句人看的話。
兩欄同源，而且這一頁沒有任何一個介面可以只改其中一欄。

裝不進格子的營業時間（「每週三公休，其餘另行公告」）走純文字模式：
只寫 hours_text、hours 留 NULL，此時 `is_open_now()` 回「不知道」——
那是設計裡本來就備好的安全值。逼人為了填表而編一份不準的班表，
換來的是顧客白跑一趟。

已經漂移的舊資料則由 `pickup_points.hours_drift()` 在清單與編輯頁**明白警告**，
不自動改寫任何一欄：安靜地幫人選一邊，等於替一個沒有人核可過的營業時間背書。

## 版面

沿用 `admin._page` 與既有 CSS class（card / pill / empty / stats / actions /
table / grid / muted / ghost），不自己發明一套：後台是同一個系統，
使用者不該在換頁時覺得自己換了一個產品。獨立成一個 router 而不是塞進
`admin.py`，理由同 `admin_journeys`：那個檔已經好幾千行、而且是多寫者熱檔。
掛載由 `app/main.py` 決定，導覽列連結由 `admin.py` 那一側加——兩者都不在本檔。
"""
from __future__ import annotations

import html
import logging
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from fastapi import APIRouter, Cookie, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import pickup_points, product_cards
from .admin import (_allowed, _authed, _forbidden, _login_page, _page,
                    actor_from_token, no_brand_empty_state)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/catalog")

# 後台要看見下架與停業的東西，所以清單一律 include_inactive。
# 上限比顧客那一側大得多：顧客看的是輪播（最多 10 張），這裡看的是整份目錄。
LIST_LIMIT = 200

# 幣別選單。只列真的用得到的幾種，而不是整份 ISO 4217：
# 選單越長，選錯的機會越大，而選錯幣別是「數字看起來完全正常」的那種錯。
CURRENCIES = (("TWD", "新台幣 TWD"), ("USD", "美元 USD"), ("JPY", "日圓 JPY"))

# ISO 週次 → 中文。1=週一，跟 app/service_hours.py 同一套編號，
# 不另立一套 0=週日 的編號——兩套編號並存的話，錯開一天的班表看起來完全正常。
WEEKDAY_NAMES = ((1, "一"), (2, "二"), (3, "三"), (4, "四"),
                 (5, "五"), (6, "六"), (7, "日"))

# 資料庫約束名稱 → 給人看的一句話。
#
# 為什麼要翻：asyncpg 把 CHECK 違反原樣丟出來時，畫面上會出現
# 「new row for relation "product_cards" violates check constraint
#   "product_cards_price_upper_needs_lower"」——那句話對填表的人沒有任何用處，
# 它甚至沒說是哪一欄。而這幾條約束擋下來的都是**看起來很合理的填法**
# （只填上限、上下限寫反），所以人一定會撞到，而且會反覆撞。
#
# 翻譯裡要講的是「為什麼不准」而不只是「不准」，否則下一步就是想辦法繞過去。
_CONSTRAINT_MESSAGES = {
    "product_cards_price_upper_needs_lower": (
        "只填了價格上限、沒有下限。半個價格沒有任何正確的顯示方式——"
        "卡片面對它時最自然的動作就是補一個看起來合理的下限，那就是編造價格。"
        "請把下限也填上（區間），或只填下限（會顯示「1,280 起」），"
        "或兩欄都留空（表示這個商品沒有公開價，卡片上就不出現價格那一行）。"),
    "product_cards_price_range_ordered": (
        "價格上限比下限低。這樣印在卡片上會是「NT$1,880–1,280」，"
        "顧客看到的是我們連自己的價目表都沒對過。請把兩個數字對調。"),
    "product_cards_name_check": "商品名稱要 1–40 個字（40 是 LINE 卡片標題的上限）。",
    "product_cards_blurb_check": "一句話說明要 1–60 個字（60 是 LINE 卡片內文的上限）。",
    "product_cards_image_url_check": (
        "圖片網址必須以 https:// 開頭。LINE 不收 http 的圖，而且不會報錯——"
        "它會安靜地不顯示，顧客看到的是一張破圖。"),
    "product_cards_link_url_check": "「看詳情」的連結必須以 https:// 開頭（理由同圖片網址）。",
    "product_cards_currency_check": "幣別要是三個字母的 ISO 代碼，例如 TWD。",
    "pickup_points_coords_both_or_neither": (
        "經緯度只填了一半。只有一半的座標會被當成 (0, 0)——幾內亞灣外海的那個點"
        "離所有人都一樣遠，而且它會贏得每一次「離你最近」的比較。"
        "要嘛兩個都填，要嘛兩個都留空（留空的據點仍然列得出來、搜尋得到，"
        "只是不參與「最近的幾個」排序）。"),
    "pickup_points_latitude_check": "緯度要在 -90 到 90 之間。最常見的原因是經緯度寫反了。",
    "pickup_points_longitude_check": "經度要在 -180 到 180 之間。最常見的原因是經緯度寫反了。",
    "pickup_points_hours_is_object": "營業時間的結構化資料格式不對，請改用表單上的班表欄位填寫。",
    "pickup_points_name_check": "據點名稱要 1–60 個字。",
    "pickup_points_address_check": (
        "地址要 1–200 個字，而且不能留空：顧客拿著地址自己找得到，拿著座標不行。"),
}


# ------------------------------------------------------------------ 小工具

def _e(value) -> str:
    """所有進到 HTML 的東西都走這裡。

    這一頁顯示的幾乎全是使用者自己打的字（商品名稱、說明、據點地址、備註），
    而且同一批字之後會原樣出現在顧客的 LINE 卡片上。少 escape 一處就是一個
    儲存型 XSS，而且是「後台看得到、顧客也看得到」的那種。
    """
    return html.escape("" if value is None else str(value))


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
    會再送一次同一個請求——在「上下架」這種切換動作上，重送等於把它切回去。
    """
    query = "?error=" + quote(error) if error else \
            "?notice=" + quote(notice) if notice else ""
    return RedirectResponse("/admin/catalog" + query, status_code=303)


def _guard(csbot_admin: str | None):
    """登入關卡。回 (actor, 錯誤回應)，兩者必有一個是 None。

    抽成一支的理由與 `admin_forms._guard` 相同：這段要在八個端點各寫一次，
    而寫錯一次就是一個 IDOR。
    """
    if not _authed(csbot_admin):
        return None, _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return None, _forbidden()
    return actor, None


def _guard_tenant(request: Request, csbot_admin: str | None, tenant_id):
    """登入 ＋ 這個品牌是不是你的。回 (actor, tenant, None) 或 (None, None, 回應)。

    「沒有這個品牌」與「這個品牌不是你的」刻意回一模一樣的 403：
    分得出來的話，這組端點就變成一台用連號品牌編號掃出「系統上有哪些品牌」
    的探測器。
    """
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return None, None, denied
    try:
        wanted = int(tenant_id)
    except (TypeError, ValueError):
        return None, None, _forbidden()
    if not _allowed(actor, wanted):
        return None, None, _forbidden()
    tenant = next((t for t in request.app.state.tenants.all() if t.id == wanted), None)
    if tenant is None:
        return None, None, _forbidden()
    return actor, tenant, None


def _allowed_tenants(request: Request, actor) -> list:
    return [t for t in request.app.state.tenants.all() if _allowed(actor, t.id)]


def _friendly_db_error(exc: Exception) -> str:
    """把資料庫的約束違反翻成人話；翻不出來就回空字串（交給呼叫端記 log）。

    先看 asyncpg 的 `constraint_name` 屬性，因為那是準的；再退回在訊息裡找
    約束名稱，因為不是每一版、每一種連線設定都會把那個屬性填上。
    刻意不 import asyncpg：這個模組不該對呼叫端的連線池實作有意見，
    而測試用的假連線池丟出來的東西也走得過這一支。
    """
    name = str(getattr(exc, "constraint_name", "") or "")
    if name in _CONSTRAINT_MESSAGES:
        return _CONSTRAINT_MESSAGES[name]
    text = str(exc)
    for key, message in _CONSTRAINT_MESSAGES.items():
        if key in text:
            return message
    return ""


def _money(raw, label: str):
    """價格欄：空的＝沒有公開價；填了就一定要是數字。

    不做「看不懂就當沒填」：使用者打了「一千二」而我們安靜地當成沒有價格，
    他會以為卡片上有標價，而卡片上其實少了一行。
    """
    text = str(raw or "").strip().replace(",", "")
    if not text:
        return None
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise product_cards.ProductCardError(
            f"{label}要填數字，收到「{text}」。沒有公開價請整欄留空。") from exc
    if value < 0:
        raise product_cards.ProductCardError(f"{label}不能是負數，收到「{text}」。")
    return value


def _int(raw, label: str, default: int) -> int:
    text = str(raw or "").strip()
    if not text:
        return default
    try:
        return int(text)
    except ValueError as exc:
        raise product_cards.ProductCardError(f"{label}要填整數，收到「{text}」。") from exc


def _coord(raw, label: str):
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError as exc:
        raise pickup_points.PickupPointError(f"{label}要填數字，收到「{text}」。") from exc


def _checked(raw) -> bool:
    """HTML 的 checkbox 沒勾就整個欄位不會出現在表單裡，所以「不在」就是 False。"""
    return str(raw or "").strip() not in ("", "0", "false", "off")


# --------------------------------------------------------------------- 商品

def _price_cell(product: dict) -> str:
    """價格欄。**唯一**的價格字串來源是 `product_cards.price_text()`。

    這裡不自己組（例如 `f"NT${product['price_min']}"`），理由是
    `app/product_cards.py` 開頭那條紅線：沒填價格的商品，卡片上不出現價格那一行，
    而不是換一句話代替。後台若自己組一次，就會出現「後台顯示 NT$0、
    顧客卡片上沒有價格」這種兩邊各說各話的狀態，然後有人會去「修好」顧客那一側。

    所以沒有價格時，這裡印的是一句**不含任何數字**的話。
    """
    price = product_cards.price_text(product)
    if price:
        return f"<b>{_e(price)}</b>"
    return "<span class='pill idle'>未設定公開價</span>"


def _product_row(tenant, product: dict) -> str:
    state = ("<span class='pill ok'>上架中</span>" if product["is_active"]
             else "<span class='pill idle'>已下架</span>")
    want = "0" if product["is_active"] else "1"
    label = "下架" if product["is_active"] else "上架"
    base = f"/admin/catalog/products/{tenant.id}/{quote(str(product['slug']))}"
    return (f"<tr><td><a href='{base}'><b>{_e(product['name'])}</b></a>"
            f"<div class='muted'>{_e(product['slug'])}</div></td>"
            f"<td>{_e(product['blurb'])}</td>"
            f"<td>{_price_cell(product)}</td>"
            f"<td>{state}</td>"
            f"<td><form method='post' action='{base}/sort' class='actions'>"
            f"<input name='sort_order' size='4' value='{_e(product['sort_order'])}'>"
            f"<button class='ghost'>套用</button></form></td>"
            f"<td><div class='actions'>"
            f"<form method='post' action='{base}/active'>"
            f"<input type='hidden' name='is_active' value='{want}'>"
            f"<button>{label}</button></form>"
            f"<a class='ghost' href='{base}'>編輯</a></div></td></tr>")


def _product_form(tenant, product: dict | None) -> str:
    """新增／編輯共用同一張表單，因為底層就是同一支 `upsert_product`。

    分成兩張表單的話，「新增」與「編輯」對同一個欄位的驗證遲早會不一樣，
    而不一樣的那一邊會讓一筆存得進去、另一邊存不進去的資料出現。
    代號（slug）在編輯時鎖住：它是按鈕 postback 與後台認人用的鍵，
    改掉等於新增一個商品，而舊的那一個會安靜留著繼續發給顧客。
    """
    p = product or {}
    editing = bool(product)
    slug_field = (f"<input type='hidden' name='slug' value='{_e(p.get('slug'))}'>"
                  f"<label><span>代號 slug（建立後不能改）</span>"
                  f"<input value='{_e(p.get('slug'))}' disabled></label>"
                  if editing else
                  "<label><span>代號 slug（程式與按鈕用，建立後別再改）</span>"
                  "<input name='slug' maxlength='60' placeholder='例如 insole-pro'></label>")
    currency = (p.get("currency") or "TWD").upper()
    options = "".join(
        f"<option value='{code}'{' selected' if code == currency else ''}>{_e(label)}</option>"
        for code, label in CURRENCIES)
    active = "" if editing and not p.get("is_active") else " checked"
    return f"""<div class="card"><h2>{'編輯商品' if editing else '新增商品'}</h2>
<p class="muted">存檔前會先把這一筆組成一張卡片試一次。組不出來就存不進去——
組不起來的商品存進去只是一顆地雷，它會在某次群發按下送出時才爆，
而那時候沒有人記得是誰在三週前填了那一行。</p>
<form method="post" action="/admin/catalog/products">
<input type="hidden" name="tenant_id" value="{tenant.id}">
<div class="grid">
{slug_field}
<label><span>商品名稱（卡片標題，最多 40 字）</span>
<input name="name" maxlength="40" value="{_e(p.get('name'))}"></label>
<label><span>一句話說明（卡片內文，最多 60 字）</span>
<input name="blurb" maxlength="60" value="{_e(p.get('blurb'))}"></label>
<label><span>圖片網址（https，可留空）</span>
<input name="image_url" value="{_e(p.get('image_url'))}" placeholder="https://..."></label>
<label><span>「看詳情」連結（https，可留空）</span>
<input name="link_url" value="{_e(p.get('link_url'))}" placeholder="留空就改用免費的 postback"></label>
<label><span>價格下限（留空＝沒有公開價）</span>
<input name="price_min" value="{_e(p.get('price_min'))}" placeholder="例如 1280"></label>
<label><span>價格上限（留空＝顯示「起」）</span>
<input name="price_max" value="{_e(p.get('price_max'))}" placeholder="留空就顯示「1,280 起」"></label>
<label><span>幣別</span><select name="currency">{options}</select></label>
<label><span>排序（小的排前面，預設 100）</span>
<input name="sort_order" value="{_e(p.get('sort_order', 100))}"></label>
<label><span>上架狀態</span>
<input type="checkbox" name="is_active" value="1"{active}> 立即上架</label>
</div>
<p class="muted"><b>價格怎麼填：</b>兩欄都留空＝這個商品沒有公開價，
卡片上就<b>不會出現價格那一行</b>（不是顯示「請洽詢」再附一個約略數字）。
只填下限＝「NT$1,280 起」。兩欄都填＝區間。
只填上限存不進去：半個價格沒有任何正確的顯示方式。</p>
<div class="actions"><button>{'儲存變更' if editing else '新增商品'}</button>
<a class="ghost" href="/admin/catalog">回目錄</a></div></form></div>"""


# --------------------------------------------------------------------- 據點

def _point_row(tenant, point: dict) -> str:
    state = ("<span class='pill ok'>營運中</span>" if point["is_active"]
             else "<span class='pill idle'>已停用</span>")
    want = "0" if point["is_active"] else "1"
    label = "停用" if point["is_active"] else "啟用"
    base = f"/admin/catalog/points/{tenant.id}/{quote(str(point['slug']))}"
    coords = ("<span class='muted'>沒有座標，不參與「最近的據點」</span>"
              if point["latitude"] is None
              else f"{point['latitude']:.5f}, {point['longitude']:.5f}")
    drift = pickup_points.hours_drift(point)
    hours = _e(point["hours_text"] or "") or "<span class='muted'>沒有填</span>"
    if drift:
        hours += f"<div class='pill warn'>{_e(drift)}</div>"
    elif point["hours"]:
        hours += "<div class='muted'>可回答「現在有沒有開」</div>"
    else:
        hours += "<div class='muted'>不回答「現在有沒有開」（會答「不確定」）</div>"
    return (f"<tr><td><a href='{base}'><b>{_e(point['name'])}</b></a>"
            f"<div class='muted'>{_e(point['slug'])}</div></td>"
            f"<td>{_e(point['address'])}"
            f"<div class='muted'>{_e(point['phone'] or '沒有電話')}</div></td>"
            f"<td>{hours}</td><td>{coords}</td><td>{state}</td>"
            f"<td><div class='actions'>"
            f"<form method='post' action='{base}/active'>"
            f"<input type='hidden' name='is_active' value='{want}'>"
            f"<button>{label}</button></form>"
            f"<a class='ghost' href='{base}'>編輯</a></div></td></tr>")


def _weekday_boxes(selected) -> str:
    chosen = set(selected or ())
    return "".join(
        f"<label style='display:inline-block;margin-right:8px'>"
        f"<input type='checkbox' name='weekdays' value='{value}'"
        f"{' checked' if value in chosen else ''}> {name}</label>"
        for value, name in WEEKDAY_NAMES)


def _point_form(tenant, point: dict | None) -> str:
    """新增／編輯據點。營業時間只有一份輸入（見檔頭）。

    班表的預設值刻意填好（週一至五 09:00–18:00）而不是留空：留空的話，
    大部分人會直接切到純文字模式，於是「現在有沒有開」永遠答不出來——
    而那正是這兩個欄位存在的理由。
    """
    p = point or {}
    editing = bool(point)
    hours = p.get("hours")
    structured = pickup_points.describe_hours(hours)
    # 表單那幾格的長相只有一份定義，而且跟 hours_from_schedule 對稱（見那一支）。
    fields = pickup_points.schedule_fields(hours)
    slug_field = (f"<input type='hidden' name='slug' value='{_e(p.get('slug'))}'>"
                  f"<label><span>代號 slug（建立後不能改）</span>"
                  f"<input value='{_e(p.get('slug'))}' disabled></label>"
                  if editing else
                  "<label><span>代號 slug（建立後別再改）</span>"
                  "<input name='slug' maxlength='60' placeholder='例如 taichung-main'></label>")
    active = "" if editing and not p.get("is_active") else " checked"
    text_mode = " checked" if editing and not hours else ""
    schedule_mode = "" if text_mode else " checked"
    drift = pickup_points.hours_drift(p) if editing else ""
    drift_box = (f"<p class='pill warn'>{_e(drift)}</p>" if drift else "")
    return f"""<div class="card"><h2>{'編輯據點' if editing else '新增據點'}</h2>
<form method="post" action="/admin/catalog/points">
<input type="hidden" name="tenant_id" value="{tenant.id}">
<div class="grid">
{slug_field}
<label><span>據點名稱（最多 60 字）</span>
<input name="name" maxlength="60" value="{_e(p.get('name'))}"></label>
<label><span>地址（必填）</span>
<input name="address" maxlength="200" value="{_e(p.get('address'))}"></label>
<label><span>電話（可留空）</span>
<input name="phone" value="{_e(p.get('phone'))}"></label>
<label><span>緯度（可留空）</span>
<input name="latitude" value="{_e(p.get('latitude'))}" placeholder="例如 24.15"></label>
<label><span>經度（可留空）</span>
<input name="longitude" value="{_e(p.get('longitude'))}" placeholder="例如 120.65"></label>
<label><span>備註（可留空）</span>
<input name="note" value="{_e(p.get('note'))}"></label>
<label><span>排序（小的排前面）</span>
<input name="sort_order" value="{_e(p.get('sort_order', 100))}"></label>
<label><span>營運狀態</span>
<input type="checkbox" name="is_active" value="1"{active}> 對顧客顯示</label>
</div>
<h2>營業時間</h2>
{drift_box}
<p class="muted">這裡只收<b>一份</b>輸入，顧客看到的那句話與「現在有沒有開」都從它產生，
所以兩者不可能對不起來。目前這個據點：
{_e(structured) or '沒有結構化班表（問「現在有沒有開」會誠實回答不確定）'}</p>
<div class="grid">
<label><span><input type="radio" name="hours_mode" value="schedule"{schedule_mode}>
用班表填（可以回答「現在有沒有開」）</span>
<span class="muted">營業日：{_weekday_boxes(fields['weekdays'])}</span></label>
<label><span>開始營業</span>
<input name="open_at" value="{_e(fields['open'])}" placeholder="09:00"></label>
<label><span>打烊</span>
<input name="close_at" value="{_e(fields['close'])}" placeholder="18:00"></label>
<label><span>休息開始（可留空）</span>
<input name="break_start" value="{_e(fields['break_start'])}" placeholder="12:00"></label>
<label><span>休息結束（可留空）</span>
<input name="break_end" value="{_e(fields['break_end'])}" placeholder="13:00"></label>
</div>
<div class="grid">
<label><span><input type="radio" name="hours_mode" value="text"{text_mode}>
只用文字填（裝不進格子的營業時間走這裡）</span>
<input name="hours_text" value="{_e(p.get('hours_text'))}"
 placeholder="例如 每週三公休，其餘 10:00-20:00"></label>
</div>
<p class="muted">選「只用文字填」時，系統<b>不會</b>去猜這個據點現在有沒有開，
顧客問起時會誠實回答不確定，並附上這句營業時間與電話。
猜錯的代價是顧客白跑一趟，而「我不確定」從來沒有害過任何人。</p>
<div class="actions"><button>{'儲存變更' if editing else '新增據點'}</button>
<a class="ghost" href="/admin/catalog">回目錄</a></div></form></div>"""


# ------------------------------------------------------------------ 目錄首頁

@router.get("", response_class=HTMLResponse)
async def catalog_home(request: Request, notice: str = Query(default=""),
                       error: str = Query(default=""),
                       csbot_admin: str | None = Cookie(default=None)):
    """商品與據點列在同一頁。

    兩者放同一頁而不是兩頁，是因為它們回答的是顧客同一段話裡的兩個問題
    （「你們有什麼、我在哪裡拿得到」），而且兩邊都空的時候，
    使用者需要一次看懂「這兩個功能都還沒有資料，所以顧客問了也拿不到東西」。
    """
    actor, denied = _guard(csbot_admin)
    if denied is not None:
        return denied
    tenants = _allowed_tenants(request, actor)
    if not tenants:
        return _page("商品與據點", "<div class='card'>" + no_brand_empty_state(
            actor, "商品與據點都一定綁在某一個品牌底下，沒有品牌就沒有東西可以填。") + "</div>")

    pool = request.app.state.pool
    blocks = []
    total_products = total_active = total_points = 0
    for tenant in tenants:
        products = await product_cards.list_products(
            pool, tenant.id, include_inactive=True, limit=LIST_LIMIT)
        points = await pickup_points.list_points(
            pool, tenant.id, include_inactive=True, limit=LIST_LIMIT)
        total_products += len(products)
        total_active += sum(1 for p in products if p["is_active"])
        total_points += len(points)

        product_body = "".join(_product_row(tenant, p) for p in products) or (
            "<tr><td colspan='6'><div class='empty'><b>這個品牌還沒有任何商品</b>"
            "<span>顧客問「有什麼產品」時，機器人現在只回得出一段文字。<br>"
            "在下面加第一個商品之後，同一個問題會回一張有圖、有價格、"
            "可以點進去的卡片。</span></div></td></tr>")
        point_body = "".join(_point_row(tenant, p) for p in points) or (
            "<tr><td colspan='6'><div class='empty'><b>這個品牌還沒有任何據點</b>"
            "<span>顧客傳一個位置訊息過來時，機器人現在回不出「離你最近的是哪一個」。<br>"
            "填了據點（含經緯度）之後，那個問題就有答案了。</span></div></td></tr>")

        blocks.append(
            f"<div class='card'><h2>{_e(tenant.name)}"
            f"<span class='muted'> {_e(tenant.slug)}</span></h2>"
            f"<h2>商品（{len(products)} 個）</h2>"
            f"<table><tr><th>商品</th><th>一句話說明</th><th>價格</th><th>狀態</th>"
            f"<th>排序</th><th></th></tr>{product_body}</table>"
            f"<h2>取貨據點（{len(points)} 個）</h2>"
            f"<table><tr><th>據點</th><th>地址與電話</th><th>營業時間</th>"
            f"<th>座標</th><th>狀態</th><th></th></tr>{point_body}</table></div>"
            + _product_form(tenant, None) + _point_form(tenant, None))

    head = f"""<div class="stats">
<div class="stat"><b>{total_products}</b><span>商品總數</span></div>
<div class="stat"><b>{total_active}</b><span>其中上架中</span></div>
<div class="stat"><b>{total_points}</b><span>取貨據點</span></div></div>
<div class="card"><h2>商品與取貨據點</h2>
<p class="muted">這一頁的東西會直接出現在顧客眼前：問「有什麼產品」時回的是這裡的商品卡，
傳一個位置訊息過來時回的是這裡的據點。<br>
<b>價格</b>只有這裡填得出來，機器人自己不會講價——沒填價格的商品，
卡片上就不會有價格那一行（這是刻意的，見下方說明）。<br>
輪播一次最多 {product_cards.MAX_CARDS} 張，超過就要靠排序與上下架決定給顧客看哪幾個。</p></div>"""
    return _page("商品與據點", _flash(notice, error) + head + "".join(blocks))


# ------------------------------------------------------------------ 商品端點

@router.post("/products")
async def save_product(request: Request, csbot_admin: str | None = Cookie(default=None)):
    """新增或更新一個商品。

    tenant_id 是從表單欄位送上來的，所以它是外部輸入，一定要對 actor 的權限
    比對過才能用——沒有這一關，任何登入者都能在別家品牌底下塞一個商品，
    而那個商品會被唸給那家品牌的顧客聽。
    """
    form = await request.form()
    actor, tenant, denied = _guard_tenant(request, csbot_admin, form.get("tenant_id"))
    if denied is not None:
        return denied

    slug = str(form.get("slug") or "").strip()
    try:
        await product_cards.upsert_product(
            request.app.state.pool,
            tenant_id=tenant.id,
            slug=slug,
            name=str(form.get("name") or ""),
            blurb=str(form.get("blurb") or ""),
            image_url=str(form.get("image_url") or "") or None,
            link_url=str(form.get("link_url") or "") or None,
            price_min=_money(form.get("price_min"), "價格下限"),
            price_max=_money(form.get("price_max"), "價格上限"),
            currency=str(form.get("currency") or "TWD"),
            sort_order=_int(form.get("sort_order"), "排序", 100),
            is_active=_checked(form.get("is_active")))
    except product_cards.ProductCardError as exc:
        # ProductCardError 的訊息本來就是寫給人看的（含差幾個字、少了什麼），
        # 原樣轉出去比包一層「操作失敗」有用得多。
        return _home(error=str(exc))
    except Exception as exc:
        friendly = _friendly_db_error(exc)
        if friendly:
            return _home(error=friendly)
        logger.exception("後台儲存商品失敗 tenant=%s slug=%s", tenant.id, slug)
        return _home(error="儲存失敗，請看伺服器記錄。")

    logger.info("後台儲存商品 tenant=%s slug=%s by=%s", tenant.id, slug, actor.username)
    return _home(notice=f"已儲存商品「{slug}」。")


@router.get("/products/{tenant_id}/{slug}", response_class=HTMLResponse)
async def edit_product(tenant_id: int, slug: str, request: Request,
                       notice: str = Query(default=""), error: str = Query(default=""),
                       csbot_admin: str | None = Cookie(default=None)):
    """單一商品的編輯頁。查詢本身帶著 tenant_id，所以品牌牆由 SQL 守著。"""
    actor, tenant, denied = _guard_tenant(request, csbot_admin, tenant_id)
    if denied is not None:
        return denied
    product = await product_cards.get_product(request.app.state.pool, tenant.id, slug)
    if product is None:
        return _home(error=f"這個品牌底下找不到代號「{slug}」的商品。")
    # 預覽用的是**真的組卡片那一支**，不是另外排一次版：另外排的話，
    # 後台看到的樣子與顧客收到的卡片遲早會不一樣，而人是照預覽做決定的。
    try:
        body = _e(product_cards.card_body(product))
    except product_cards.ProductCardError as exc:
        # 這一列是從別的路徑（舊資料、人工修補）進來的，組不成卡片。
        # 安靜跳過的話，這個商品會在下一次群發按下送出時才爆。
        body = f"<span class='pill warn'>{_e(exc)}</span>"
    preview = (f"<div class='card'><h2>顧客會看到的樣子</h2>"
               f"<p class='muted'>標題：{_e(product['name'])}<br>內文：{body}</p>"
               f"<p class='muted'>價格那一行：{_price_cell(product)}</p></div>")
    return _page(f"商品：{product['name']}",
                 _flash(notice, error) + _product_form(tenant, product) + preview)


@router.post("/products/{tenant_id}/{slug}/active")
async def set_product_active(tenant_id: int, slug: str, request: Request,
                             csbot_admin: str | None = Cookie(default=None)):
    """上下架。下架而不是刪除：刪掉之後「這張卡以前發給誰過」就一起消失了，
    而季節性商品下個月還會回來（同 sql/037 的取捨）。"""
    actor, tenant, denied = _guard_tenant(request, csbot_admin, tenant_id)
    if denied is not None:
        return denied
    form = await request.form()
    want = _checked(form.get("is_active"))
    try:
        changed = await product_cards.set_active(
            request.app.state.pool, tenant.id, slug, want)
    except Exception:
        logger.exception("後台切換商品狀態失敗 tenant=%s slug=%s", tenant.id, slug)
        return _home(error="切換狀態失敗，請看伺服器記錄。")
    if not changed:
        # 回 True 但其實查無此商品的話，後台會顯示「已下架」而東西還掛在顧客眼前。
        return _home(error=f"找不到代號「{slug}」的商品，狀態沒有改變。")
    logger.info("後台切換商品狀態 tenant=%s slug=%s -> %s by=%s",
                tenant.id, slug, want, actor.username)
    return _home(notice=f"商品「{slug}」已{'上架' if want else '下架'}。")


@router.post("/products/{tenant_id}/{slug}/sort")
async def set_product_sort(tenant_id: int, slug: str, request: Request,
                           csbot_admin: str | None = Cookie(default=None)):
    """調整排序。輪播一次最多 10 張，所以「哪幾個排前面」就是「顧客看得到哪幾個」。"""
    actor, tenant, denied = _guard_tenant(request, csbot_admin, tenant_id)
    if denied is not None:
        return denied
    form = await request.form()
    try:
        order = _int(form.get("sort_order"), "排序", 100)
    except product_cards.ProductCardError as exc:
        return _home(error=str(exc))
    try:
        changed = await product_cards.set_sort_order(
            request.app.state.pool, tenant.id, slug, order)
    except Exception:
        logger.exception("後台調整商品排序失敗 tenant=%s slug=%s", tenant.id, slug)
        return _home(error="調整排序失敗，請看伺服器記錄。")
    if not changed:
        return _home(error=f"找不到代號「{slug}」的商品，排序沒有改變。")
    logger.info("後台調整商品排序 tenant=%s slug=%s -> %s by=%s",
                tenant.id, slug, order, actor.username)
    return _home(notice=f"商品「{slug}」的排序已改成 {order}。")


# ------------------------------------------------------------------ 據點端點

@router.post("/points")
async def save_point(request: Request, csbot_admin: str | None = Cookie(default=None)):
    """新增或更新一個據點。營業時間的兩個欄位由同一份輸入產生（見檔頭）。"""
    form = await request.form()
    actor, tenant, denied = _guard_tenant(request, csbot_admin, form.get("tenant_id"))
    if denied is not None:
        return denied

    slug = str(form.get("slug") or "").strip()
    try:
        hours, hours_text = _hours_from_form(form)
        await pickup_points.upsert_point(
            request.app.state.pool,
            tenant_id=tenant.id,
            slug=slug,
            name=str(form.get("name") or ""),
            address=str(form.get("address") or ""),
            phone=str(form.get("phone") or "") or None,
            hours_text=hours_text,
            hours=hours,
            latitude=_coord(form.get("latitude"), "緯度"),
            longitude=_coord(form.get("longitude"), "經度"),
            note=str(form.get("note") or "") or None,
            sort_order=_int(form.get("sort_order"), "排序", 100),
            is_active=_checked(form.get("is_active")))
    except (pickup_points.PickupPointError, product_cards.ProductCardError) as exc:
        return _home(error=str(exc))
    except Exception as exc:
        friendly = _friendly_db_error(exc)
        if friendly:
            return _home(error=friendly)
        logger.exception("後台儲存據點失敗 tenant=%s slug=%s", tenant.id, slug)
        return _home(error="儲存失敗，請看伺服器記錄。")

    logger.info("後台儲存據點 tenant=%s slug=%s by=%s", tenant.id, slug, actor.username)
    return _home(notice=f"已儲存據點「{slug}」。")


def _hours_from_form(form) -> tuple[dict | None, str]:
    """表單的一組輸入 → (hours, hours_text)。**這是兩欄唯一的產生點。**

    班表模式下 hours_text 是從 hours 算出來的，不是另外收一個欄位——
    收兩個欄位就是給人漂移的機會，而漂移之後顧客看到的營業時間與
    「現在有沒有開」會各說各話（sql/038 明寫的那個代價）。

    純文字模式把 hours 設成 None 而不是「盡量猜一份」：猜出來的班表
    會讓我們回答「現在有開」而其實沒有，而 None 讓 `is_open_now` 回
    「不知道」——那是這份設計裡本來就備好的答案。
    """
    mode = str(form.get("hours_mode") or "schedule").strip()
    if mode == "text":
        return None, str(form.get("hours_text") or "").strip()
    weekdays = [str(v) for v in form.getlist("weekdays")] \
        if hasattr(form, "getlist") else []
    hours = pickup_points.hours_from_schedule(
        weekdays=weekdays,
        open_at=form.get("open_at"),
        close_at=form.get("close_at"),
        break_start=form.get("break_start"),
        break_end=form.get("break_end"))
    return hours, pickup_points.describe_hours(hours)


@router.get("/points/{tenant_id}/{slug}", response_class=HTMLResponse)
async def edit_point(tenant_id: int, slug: str, request: Request,
                     notice: str = Query(default=""), error: str = Query(default=""),
                     csbot_admin: str | None = Cookie(default=None)):
    """單一據點的編輯頁。"""
    actor, tenant, denied = _guard_tenant(request, csbot_admin, tenant_id)
    if denied is not None:
        return denied
    point = await pickup_points.get_point(request.app.state.pool, tenant.id, slug)
    if point is None:
        return _home(error=f"這個品牌底下找不到代號「{slug}」的據點。")
    preview = (f"<div class='card'><h2>顧客會看到的樣子</h2>"
               f"<pre class='muted'>{_e(pickup_points.describe_point(point))}</pre></div>")
    return _page(f"據點：{point['name']}",
                 _flash(notice, error) + _point_form(tenant, point) + preview)


@router.post("/points/{tenant_id}/{slug}/active")
async def set_point_active(tenant_id: int, slug: str, request: Request,
                           csbot_admin: str | None = Cookie(default=None)):
    """啟用／停業。停用而不是刪除：據點會臨時停業、也會再開（同 sql/038）。"""
    actor, tenant, denied = _guard_tenant(request, csbot_admin, tenant_id)
    if denied is not None:
        return denied
    form = await request.form()
    want = _checked(form.get("is_active"))
    try:
        changed = await pickup_points.set_active(
            request.app.state.pool, tenant.id, slug, want)
    except Exception:
        logger.exception("後台切換據點狀態失敗 tenant=%s slug=%s", tenant.id, slug)
        return _home(error="切換狀態失敗，請看伺服器記錄。")
    if not changed:
        return _home(error=f"找不到代號「{slug}」的據點，狀態沒有改變。")
    logger.info("後台切換據點狀態 tenant=%s slug=%s -> %s by=%s",
                tenant.id, slug, want, actor.username)
    return _home(notice=f"據點「{slug}」已{'啟用' if want else '停用'}。")
