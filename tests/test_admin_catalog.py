"""商品與據點後台的測試。

這一份要守的東西，照重要性排：

1. **價格只有一個出口。** 後台不准自己組價格字串。沒填價格的商品，
   畫面上不能出現任何價格形狀的字——不是「請洽詢 NT$1,000 起」，
   也不是「NT$0」。這條紅線在 `app/product_cards.py` 開頭，
   後台是它的另一半：介面若自己組一次，就會出現「後台顯示 NT$0、
   顧客卡片上沒有價格」，然後有人會去「修好」顧客那一側。

2. **每個端點真的被呼叫過。** 這一份的端點測試會**實際送請求**進去，
   而不是比對原始碼片段。理由是 2026-09-05 抓到的 Major：一個端點解包的
   參數個數寫錯，按下去必定 500，而當時所有測試都只在比對原始碼，
   沒有一條真的走過那個端點——燈是綠的，功能是壞的。
   所以八個端點每一個都至少有一條測試真的走過去，而且成功路徑也要有，
   不能只驗「沒登入會被擋」。

3. **品牌牆。** 端點的 tenant_id 是使用者送上來的外部輸入，
   而編輯頁的網址上就寫著品牌編號。沒有這一關，任何登入者都能在別家品牌
   底下塞一個商品，而那個商品會被唸給那家品牌的顧客聽。

4. **營業時間的兩個欄位只能有一份輸入。** `hours_text`（顧客看的）與
   `hours`（回答「現在有沒有開」）會漂移，這是 sql/038 明寫的代價。
   後台的做法是不給人漂移的機會：兩欄由同一份輸入產生。

原始碼層面的斷言一律走 `ast.walk(ast.parse(SOURCE))`，不用字串比對——
註解與 docstring 會把「不准呼叫 X」這種測試騙成永遠綠或永遠紅
（本專案一天內兩人各中一次）。

## 兩層測試，兩種盲點

`CatalogEndpointTests` 用假連線池，跑得動但**對 SQL 合不合法沒有意見**
（本專案有前科：sql/026 刪掉唯一約束後 ON CONFLICT 當場失效，1782 條全綠）。
所以 `CatalogDbTests` 走 `IsolatedSchemaTestCase` 的真資料庫，
把品牌牆、CHECK 約束與翻譯後的錯誤訊息交給真的 PostgreSQL 驗一次。
少了任何一層都會留下一個看不見的洞。
"""
import ast
import pathlib
import re
import sys
import unittest
import uuid
from decimal import Decimal
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import httpx  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import admin_catalog as page  # noqa: E402
from app import pickup_points, product_cards  # noqa: E402
from app.admin_auth import Actor  # noqa: E402

SOURCE = (ROOT / "app" / "admin_catalog.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

# 價格形狀。跟 app/qwen_answer_quality.py 的 FORBIDDEN_FACT_RE 同一個精神：
# 只要畫面上出現這種字，顧客就會把它當成報價。
PRICE_SHAPE = re.compile(r"(NT\$|US\$|\$|＄)\s*\d|\d+\s*(元|塊)")

AGENT = Actor(7, "amy", "小美", "agent", frozenset({1}))
OTHER_BRAND_AGENT = Actor(8, "bob", "小明", "agent", frozenset({2}))


# --------------------------------------------------------------- AST 小工具

def function_named(name: str):
    for node in ast.walk(TREE):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"原始碼裡找不到函式 {name}，這份測試的前提已經不成立。")


def calls_in(name: str) -> set[str]:
    """某個函式體內呼叫過的東西，屬性呼叫寫成 `模組.函式`。"""
    found = set()
    for node in ast.walk(function_named(name)):
        if not isinstance(node, ast.Call):
            continue
        target = node.func
        if isinstance(target, ast.Name):
            found.add(target.id)
        elif isinstance(target, ast.Attribute):
            owner = getattr(target.value, "id", "")
            found.add(f"{owner}.{target.attr}" if owner else target.attr)
    return found


def literals_in(name: str) -> list[str]:
    """某個函式體內真的會被用到的字串常值，含 f-string 的固定片段。

    **docstring 要排除掉。** 這不是潔癖，是踩過的坑：`_price_cell` 的說明裡
    引用了「不要寫成 f"NT$..."」當反例，於是一條「顯示函式裡不准出現 NT$」
    的檢查被那句解釋弄成永遠紅——而它想擋的東西一次都沒發生。
    反過來寫（斷言某個字「有出現」）則會被同一句解釋弄成永遠綠。
    兩種都不是在測程式，只是在測有沒有人寫註解。
    """
    node = function_named(name)
    docstrings = set()
    for child in ast.walk(node):
        if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        first = child.body[0] if child.body else None
        if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)):
            docstrings.add(id(first.value))

    found = []
    for child in ast.walk(node):
        if id(child) in docstrings:
            continue
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            found.append(child.value)
        elif isinstance(child, ast.JoinedStr):
            found.append("".join(part.value for part in child.values
                                 if isinstance(part, ast.Constant)
                                 and isinstance(part.value, str)))
    return found


# ------------------------------------------------------------------ 假替身

class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class FakeConn:
    """夠讓端點跑完的最小連線。**它對 SQL 合不合法沒有意見**（見檔頭）。"""

    def __init__(self, products=(), points=(), execute="UPDATE 1", fetchval=1,
                 raises=None):
        self.products = [dict(p) for p in products]
        self.points = [dict(p) for p in points]
        self.execute_result = execute
        self.fetchval_result = fetchval
        self.raises = raises
        self.calls: list[tuple[str, tuple]] = []

    def _rows(self, sql: str):
        return self.points if "pickup_points" in sql else self.products

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return self._rows(sql)

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        slug = args[1] if len(args) > 1 else None
        return next((r for r in self._rows(sql) if r.get("slug") == slug), None)

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        if self.raises is not None:
            raise self.raises
        return self.fetchval_result

    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        if self.raises is not None:
            raise self.raises
        return self.execute_result


class FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Acquire(self.conn)


class FakeTenant:
    def __init__(self, id_, name, slug):
        self.id, self.name, self.slug = id_, name, slug


class FakeTenants:
    def __init__(self, tenants):
        self._tenants = list(tenants)

    def all(self):
        return self._tenants


def a_product(**over) -> dict:
    base = {"id": 1, "tenant_id": 1, "slug": "insole", "name": "定位鞋墊",
            "blurb": "走失風險的第一道防線", "image_url": None,
            "link_url": "https://example.com/a", "price_min": Decimal("1280"),
            "price_max": None, "currency": "TWD", "sort_order": 100,
            "is_active": True}
    base.update(over)
    return base


def a_point(**over) -> dict:
    base = {"id": 1, "tenant_id": 1, "slug": "taichung", "name": "台中旗艦店",
            "address": "台中市西屯區文心路一段 1 號", "phone": "04-1234-5678",
            "hours_text": "週一至週五 09:00–18:00", "hours": None,
            "latitude": 24.15, "longitude": 120.65, "note": None,
            "sort_order": 100, "is_active": True}
    base.update(over)
    return base


def app_for(conn, tenants=None):
    app = FastAPI()
    app.include_router(page.router)
    app.state.pool = FakePool(conn)
    app.state.tenants = FakeTenants(tenants or [FakeTenant(1, "甲品牌", "alpha"),
                                                FakeTenant(2, "乙品牌", "beta")])
    return app


def client_for(conn, *, actor=AGENT, authed=True, tenants=None):
    """把 router 掛進一個乾淨的 app，並把登入換成可控的假身分。

    要 patch 的是 `app.admin_catalog` 上的 `_authed` / `actor_from_token`，
    不是 `app.admin` 上的——它們是本模組在 import 時綁進來的名字。
    """
    patches = [mock.patch.object(page, "_authed", lambda token: authed),
               mock.patch.object(page, "actor_from_token", lambda token: actor)]
    for patch in patches:
        patch.start()
    client = TestClient(app_for(conn, tenants), follow_redirects=False)
    client.cookies.set("csbot_admin", "x")
    return client, patches


def stop(patches):
    for patch in patches:
        patch.stop()


# =============================================================== 路由與覆蓋率

# 八個對外端點。每一個在下面都至少有一條測試**真的送請求**進去。
PATHS = {
    "catalog_home": ("GET", "/admin/catalog"),
    "save_product": ("POST", "/admin/catalog/products"),
    "edit_product": ("GET", "/admin/catalog/products/1/insole"),
    "set_product_active": ("POST", "/admin/catalog/products/1/insole/active"),
    "set_product_sort": ("POST", "/admin/catalog/products/1/insole/sort"),
    "save_point": ("POST", "/admin/catalog/points"),
    "edit_point": ("GET", "/admin/catalog/points/1/taichung"),
    "set_point_active": ("POST", "/admin/catalog/points/1/taichung/active"),
}


class RouteShapeTests(unittest.TestCase):
    def test_every_declared_route_is_covered_by_a_real_request(self):
        """router 上多了一個端點而測試沒跟上時，這裡要紅。

        比對的是 router 自己宣告的路徑，不是原始碼裡的字串：
        新增端點卻忘了測，正是「按下去必定 500」溜進去的那條路。
        """
        declared = {(sorted(r.methods)[0], r.path) for r in page.router.routes}
        covered = {(method, path.replace("/1/insole", "/{tenant_id}/{slug}")
                    .replace("/1/taichung", "/{tenant_id}/{slug}"))
                   for method, path in PATHS.values()}
        self.assertEqual(declared, covered,
                         "端點清單與這份測試對不起來，請補上真的會送請求的測試")

    def test_the_prefix_does_not_collide_with_an_existing_admin_page(self):
        """/admin/catalog 底下的路徑不能撞到別的 router。

        相撞時贏的是哪一個取決於 main.py 的 include 順序——那是一個
        改一行掛載順序就會讓整組頁面消失、而且沒有任何錯誤訊息的失敗模式
        （app/admin_forms.py 檔頭記過同型事故）。
        """
        for route in page.router.routes:
            self.assertTrue(route.path.startswith("/admin/catalog"),
                            f"{route.path} 跑出 prefix 之外了")


# =============================================================== 價格那條紅線

class PriceRedLineTests(unittest.TestCase):
    """後台不准自己組價格。這一組刻意不需要資料庫也不需要送請求——
    這是整個檔案最重要的保證，它不該因為某台機器沒有資料庫就驗不到。"""

    def test_a_the_price_cell_goes_through_the_guarded_function(self):
        """⚠️ 突變驗證用的就是這一條：把 `_price_cell` 改成自己組價格
        （例如 f"NT${product['price_min'] or 0}"），這個測試必須變紅。"""
        self.assertIn("product_cards.price_text", calls_in("_price_cell"),
                      "後台開始自己組價格字串了——那是模型不准做的事，介面也不准")

    def test_b_a_product_without_a_price_shows_no_price_shaped_text(self):
        """沒有價格的商品，價格欄裡不准有任何數字。

        ⚠️ 突變驗證的第二個紅點：自組價格會讓這裡出現「NT$0」，當場紅。
        """
        cell = page._price_cell(a_product(price_min=None, price_max=None))
        self.assertFalse(PRICE_SHAPE.search(cell),
                         f"沒有價格的商品出現了價格形狀的字：{cell}")
        self.assertFalse(any(ch.isdigit() for ch in cell),
                         f"沒有價格的商品的價格欄裡出現數字：{cell}")
        self.assertIn("未設定公開價", cell, "要明白說沒有，不能只是空白")

    def test_c_a_price_is_shown_exactly_as_the_module_renders_it(self):
        """有價格時，畫面上的字要跟 `price_text()` 一模一樣，不能多一個小數點。"""
        product = a_product(price_min=Decimal("1280"), price_max=Decimal("1880"))
        self.assertIn(product_cards.price_text(product), page._price_cell(product))

    def test_d_no_currency_symbol_is_hand_written_into_the_display_helpers(self):
        """顯示用的函式裡不准出現貨幣符號的常值。

        `_CONSTRAINT_MESSAGES` 裡的「NT$1,880–1,280」是錯誤說明的舉例，
        不是拿去顯示價格的，所以只掃這幾支真的在畫面上排版的函式。
        """
        for name in ("_price_cell", "_product_row"):
            for text in literals_in(name):
                self.assertNotIn("NT$", text, f"{name} 自己寫了一個貨幣符號")
                self.assertNotIn("＄", text, f"{name} 自己寫了一個貨幣符號")


# ======================================================= 營業時間：一份輸入

class FakeForm(dict):
    """夠像 Starlette FormData 的假表單：多值欄位走 getlist。"""

    def __init__(self, values: dict, multi: dict | None = None):
        super().__init__(values)
        self._multi = multi or {}

    def getlist(self, key):
        return self._multi.get(key, [])


class HoursSingleSourceTests(unittest.TestCase):
    """兩個欄位、一份輸入。sql/038 明寫兩欄會漂移，後台不給它漂移的機會。"""

    def test_a_the_schedule_mode_derives_the_text_from_the_structure(self):
        hours, text = page._hours_from_form(FakeForm(
            {"hours_mode": "schedule", "open_at": "09:00", "close_at": "18:00",
             "break_start": "12:00", "break_end": "13:00",
             "hours_text": "這一欄在班表模式下會被忽略"},
            {"weekdays": ["1", "2", "3", "4", "5"]}))
        self.assertEqual(text, pickup_points.describe_hours(hours),
                         "顧客看到的那句話不是從結構化班表算出來的，兩欄就會漂移")
        self.assertEqual(pickup_points.hours_drift({"hours_text": text, "hours": hours}), "",
                         "剛存好的據點就已經是漂移狀態")
        self.assertNotIn("這一欄", text, "班表模式下不該去讀那個文字欄位")

    def test_b_the_text_mode_leaves_the_structure_empty_on_purpose(self):
        """純文字模式下 hours 是 None，`is_open_now` 因此回「不知道」。

        猜一份班表出來的代價是顧客白跑一趟；「我不確定，這是營業時間與電話」
        從來沒有害過任何人。
        """
        hours, text = page._hours_from_form(FakeForm(
            {"hours_mode": "text", "hours_text": "每週三公休，其餘 10:00-20:00"}))
        self.assertIsNone(hours)
        self.assertEqual(text, "每週三公休，其餘 10:00-20:00")
        self.assertIsNone(pickup_points.is_open_now({"hours": hours}))

    def test_c_a_broken_schedule_is_refused_at_save_time(self):
        """打烊早於開店、時間格式錯：存檔那一刻就退件，不留到顧客那一頭。"""
        with self.assertRaises(pickup_points.PickupPointError):
            page._hours_from_form(FakeForm(
                {"hours_mode": "schedule", "open_at": "18:00", "close_at": "09:00"},
                {"weekdays": ["1"]}))
        with self.assertRaises(pickup_points.PickupPointError):
            page._hours_from_form(FakeForm(
                {"hours_mode": "schedule", "open_at": "早上九點", "close_at": "18:00"},
                {"weekdays": ["1"]}))
        with self.assertRaises(pickup_points.PickupPointError):
            page._hours_from_form(FakeForm(
                {"hours_mode": "schedule", "open_at": "09:00", "close_at": "18:00"},
                {"weekdays": []}))

    def test_d_a_drifted_row_is_called_out_on_the_page(self):
        """舊資料真的漂移時，畫面上要當場講出來，不自動幫它選一邊。"""
        hours = pickup_points.hours_from_schedule(
            weekdays=[1, 2, 3], open_at="10:00", close_at="19:00")
        row = page._point_row(FakeTenant(1, "甲品牌", "alpha"),
                              a_point(hours_text="每天 08:00-22:00", hours=hours))
        self.assertIn("對不起來", row, "兩欄講的不是同一件事，畫面上卻沒有任何提示")
        self.assertIn("每天 08:00-22:00", row, "警告裡要有顧客實際看到的那一句")

    def test_e_the_form_only_ever_writes_both_columns_together(self):
        """`_hours_from_form` 是兩欄唯一的產生點，而且它一定會呼叫 describe_hours。

        看 AST 不看字串：檔頭那一大段解釋裡也出現了 describe_hours 這幾個字。
        """
        self.assertIn("pickup_points.describe_hours", calls_in("_hours_from_form"))
        self.assertIn("pickup_points.hours_from_schedule", calls_in("_hours_from_form"))
        # 存檔端點只從這一支拿營業時間，不另外讀欄位。
        self.assertIn("_hours_from_form", calls_in("save_point"))


# =========================================================== 端點真的被呼叫

class CatalogEndpointTests(unittest.TestCase):
    """八個端點每一個都真的送一次請求。

    2026-09-05 的 Major：一個端點解包的參數個數寫錯、按下去必定 500，
    而所有測試都只在比對原始碼片段，沒有一條真的走過那個端點。
    所以這裡的每一條都會檢查 status code，而且**成功路徑也要有**——
    只驗「沒登入被擋」的話，端點壞掉時擋人的那條路照樣是綠的。
    """

    def _get(self, url, **kw):
        conn = FakeConn(products=[a_product()], points=[a_point()])
        client, patches = client_for(conn, **kw)
        try:
            return client.get(url), conn
        finally:
            stop(patches)

    def _post(self, url, data, **kw):
        conn = FakeConn(products=[a_product()], points=[a_point()], **kw.pop("conn", {}))
        client, patches = client_for(conn, **kw)
        try:
            return client.post(url, data=data), conn
        finally:
            stop(patches)

    # ------------------------------------------------------------ 成功路徑

    def test_a_the_home_page_renders_both_lists(self):
        response, conn = self._get("/admin/catalog")
        self.assertEqual(response.status_code, 200)
        self.assertIn("定位鞋墊", response.text)
        self.assertIn("台中旗艦店", response.text)
        self.assertTrue(conn.calls, "頁面渲染出來了卻沒有查過資料庫")

    def test_b_saving_a_product_reaches_the_data_layer(self):
        response, conn = self._post("/admin/catalog/products", {
            "tenant_id": "1", "slug": "insole", "name": "定位鞋墊",
            "blurb": "走失風險的第一道防線", "price_min": "1280",
            "currency": "TWD", "sort_order": "100", "is_active": "1"})
        self.assertEqual(response.status_code, 303)
        self.assertIn("notice", response.headers["location"])
        self.assertTrue(any("product_cards" in sql for sql, _ in conn.calls),
                        "端點回了成功，卻沒有真的寫進商品表")

    def test_c_the_product_edit_page_shows_the_customer_preview(self):
        response, _ = self._get("/admin/catalog/products/1/insole")
        self.assertEqual(response.status_code, 200)
        self.assertIn("顧客會看到的樣子", response.text)
        self.assertIn("走失風險的第一道防線", response.text)

    def test_d_toggling_a_product_says_what_happened(self):
        response, conn = self._post("/admin/catalog/products/1/insole/active",
                                    {"is_active": "0"})
        self.assertEqual(response.status_code, 303)
        self.assertTrue(any("UPDATE product_cards" in sql for sql, _ in conn.calls))

    def test_e_changing_the_sort_order_reaches_the_data_layer(self):
        response, conn = self._post("/admin/catalog/products/1/insole/sort",
                                    {"sort_order": "5"})
        self.assertEqual(response.status_code, 303)
        self.assertTrue(any("sort_order" in sql for sql, _ in conn.calls))

    def test_f_saving_a_point_reaches_the_data_layer(self):
        response, conn = self._post("/admin/catalog/points", {
            "tenant_id": "1", "slug": "taichung", "name": "台中旗艦店",
            "address": "台中市西屯區文心路一段 1 號", "hours_mode": "schedule",
            "weekdays": ["1", "2", "3", "4", "5"], "open_at": "09:00",
            "close_at": "18:00", "sort_order": "100", "is_active": "1"})
        self.assertEqual(response.status_code, 303)
        self.assertTrue(any("pickup_points" in sql for sql, _ in conn.calls))

    def test_g_the_point_edit_page_shows_the_customer_preview(self):
        response, _ = self._get("/admin/catalog/points/1/taichung")
        self.assertEqual(response.status_code, 200)
        self.assertIn("台中市西屯區", response.text)

    def test_h_toggling_a_point_reaches_the_data_layer(self):
        response, conn = self._post("/admin/catalog/points/1/taichung/active",
                                    {"is_active": "0"})
        self.assertEqual(response.status_code, 303)
        self.assertTrue(any("UPDATE pickup_points" in sql for sql, _ in conn.calls))

    # -------------------------------------------------------------- 擋人面

    def test_i_every_endpoint_refuses_an_anonymous_visitor(self):
        """沒登入時，八個端點一個都不能動到資料。"""
        for name, (method, url) in PATHS.items():
            conn = FakeConn(products=[a_product()], points=[a_point()])
            client, patches = client_for(conn, authed=False)
            try:
                response = client.request(method, url, data={"tenant_id": "1"})
            finally:
                stop(patches)
            self.assertIn(response.status_code, (200, 303, 403),
                          f"{name} 回了看不懂的狀態碼")
            self.assertIn("登入", response.text, f"{name} 沒有把沒登入的人擋在登入頁")
            self.assertEqual(conn.calls, [], f"{name} 沒登入卻已經動過資料庫")

    def test_j_every_endpoint_refuses_another_brands_data(self):
        """帳號只有乙品牌的權限，就一個甲品牌的端點都碰不到。

        「沒有這個品牌」與「這個品牌不是你的」回一模一樣的 403：
        分得出來的話，這組端點就變成一台品牌探測器。
        """
        for name, (method, url) in PATHS.items():
            if name == "catalog_home":
                continue      # 首頁本來就只列出你有權限的品牌，下一條測它
            conn = FakeConn(products=[a_product()], points=[a_point()])
            client, patches = client_for(conn, actor=OTHER_BRAND_AGENT)
            try:
                response = client.request(method, url, data={"tenant_id": "1"})
            finally:
                stop(patches)
            self.assertEqual(response.status_code, 403,
                             f"{name} 讓別家品牌的人碰到了甲品牌的資料")
            self.assertEqual(conn.calls, [], f"{name} 擋人之前就已經查過資料庫")

    def test_k_the_home_page_only_lists_brands_you_may_manage(self):
        conn = FakeConn(products=[a_product()], points=[a_point()])
        client, patches = client_for(conn, actor=OTHER_BRAND_AGENT)
        try:
            response = client.get("/admin/catalog")
        finally:
            stop(patches)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("甲品牌", response.text, "列出了沒有授權的品牌")
        self.assertIn("乙品牌", response.text)

    def test_l_a_logged_in_token_without_an_actor_is_refused(self):
        conn = FakeConn()
        client, patches = client_for(conn, actor=None)
        try:
            response = client.get("/admin/catalog")
        finally:
            stop(patches)
        self.assertEqual(response.status_code, 403)

    # ------------------------------------------------------ 錯誤訊息是人話

    def test_m_a_check_violation_is_translated_before_it_reaches_the_page(self):
        """資料庫的英文約束名稱不能原樣丟到畫面上。

        擋下來的都是**看起來很合理的填法**（只填上限、上下限寫反），
        所以人一定會撞到，而且會反覆撞——訊息要講「為什麼不准」，
        否則下一步就是想辦法繞過去。
        """
        class Violation(Exception):
            constraint_name = "product_cards_price_upper_needs_lower"

        response, _ = self._post(
            "/admin/catalog/products",
            {"tenant_id": "1", "slug": "x", "name": "商品", "blurb": "說明",
             "price_max": "1880"},
            conn={"raises": Violation("violates check constraint")})
        self.assertEqual(response.status_code, 303)
        location = response.headers["location"]
        self.assertIn("error=", location)
        self.assertNotIn("check+constraint", location)
        self.assertNotIn("product_cards_price_upper_needs_lower", location)

    def test_n_an_unknown_database_error_does_not_leak_internals(self):
        response, _ = self._post(
            "/admin/catalog/products",
            {"tenant_id": "1", "slug": "x", "name": "商品", "blurb": "說明"},
            conn={"raises": RuntimeError("connection reset by peer")})
        self.assertEqual(response.status_code, 303)
        self.assertNotIn("peer", response.headers["location"])

    def test_o_a_price_that_is_not_a_number_is_refused_in_plain_words(self):
        response, conn = self._post(
            "/admin/catalog/products",
            {"tenant_id": "1", "slug": "x", "name": "商品", "blurb": "說明",
             "price_min": "一千二"})
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers["location"])
        self.assertEqual(conn.calls, [], "看不懂的價格不該送到資料庫")


# =================================================================== 真資料庫

class CatalogDbTests(IsolatedSchemaTestCase):
    """把品牌牆、CHECK 約束與錯誤翻譯交給真的 PostgreSQL 驗一次。

    為什麼不能只靠上面那組假連線池：假的 pool 對 SQL 合不合法沒有意見。
    本專案有前科——sql/026 刪掉一條唯一約束之後，後台憑證表單的
    ON CONFLICT 當場失效、一次都存不進去，而 1782 條測試全綠。

    端點在這裡走 httpx 的 ASGI transport 而不是 TestClient：TestClient 會另外
    起一個事件迴圈，而 asyncpg 的連線池綁在測試自己的迴圈上，兩者混用會炸。
    """

    WHAT = "商品與據點後台（品牌牆、價格紅線、CHECK 約束翻譯）"
    PREFIX = "catalog"
    EXTRA_MIGRATIONS = ("037-product-cards.sql", "038-pickup-points.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"cat-{stamp}", f"目錄後台測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"cat-{stamp}", "我家品牌", sid)
            self.other_tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"cat2-{stamp}", "隔壁品牌", sid)
        self.tenants = [FakeTenant(self.tenant_id, "我家品牌", "mine"),
                        FakeTenant(self.other_tenant_id, "隔壁品牌", "theirs")]
        # 這個帳號只被授權管理自己的品牌——品牌牆要驗，就得有一個真的越不過去的人。
        self.actor = Actor(7, "amy", "小美", "agent", frozenset({self.tenant_id}))
        self._patches = [
            mock.patch.object(page, "_authed", lambda token: True),
            mock.patch.object(page, "actor_from_token", lambda token: self.actor)]
        for patch in self._patches:
            patch.start()
        app = FastAPI()
        app.include_router(page.router)
        app.state.pool = self.pool
        app.state.tenants = FakeTenants(self.tenants)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://catalog.test", follow_redirects=False,
            cookies={"csbot_admin": "x"})

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._patches:
            patch.stop()
        await super().asyncTearDown()

    async def _save_product(self, tenant_id=None, **over):
        data = {"tenant_id": str(tenant_id or self.tenant_id), "slug": "insole",
                "name": "定位鞋墊", "blurb": "走失風險的第一道防線",
                "currency": "TWD", "sort_order": "100", "is_active": "1"}
        data.update({k: str(v) for k, v in over.items()})
        return await self.client.post("/admin/catalog/products", data=data)

    async def _save_point(self, tenant_id=None, weekdays=(1, 2, 3, 4, 5), **over):
        data = {"tenant_id": str(tenant_id or self.tenant_id), "slug": "taichung",
                "name": "台中旗艦店", "address": "台中市西屯區文心路一段 1 號",
                "hours_mode": "schedule", "open_at": "09:00", "close_at": "18:00",
                "sort_order": "100", "is_active": "1"}
        data.update({k: str(v) for k, v in over.items()})
        # weekdays 是多值欄位，所以值放成清單——同一個鍵要送出五次。
        #
        # 不能用 [(key, value), ...] 這種寫法：這個版本的 httpx 收到序列型的
        # `data` 時會走另一條編碼路徑，最後在 AsyncClient 上丟出
        # 「Attempted to send an sync request」——錯誤訊息完全沒有提到編碼，
        # 而且只有走這個 helper 的測試會紅，看起來像被測的程式壞了。
        # dict 搭配 list 值一樣送得出五個 weekdays，而且不會撞到那條路徑。
        data["weekdays"] = [str(d) for d in weekdays]
        return await self.client.post("/admin/catalog/points", data=data)

    # -------------------------------------------------------------- 品牌牆

    async def test_a_the_page_never_shows_another_brands_products(self):
        """⚠️ 突變驗證用的就是這一條：拿掉 `list_products` 那句 SQL 的
        `tenant_id = $1`，隔壁品牌的商品（含價格）就會出現在這一頁上，
        而它接著會被唸給我家品牌的顧客聽。這個測試必須變紅。"""
        await product_cards.upsert_product(
            self.pool, tenant_id=self.tenant_id, slug="mine", name="我家的商品",
            blurb="我家的說明", price_min=Decimal("1280"))
        await product_cards.upsert_product(
            self.pool, tenant_id=self.other_tenant_id, slug="theirs",
            name="隔壁家的商品", blurb="隔壁的說明", price_min=Decimal("9999"))

        response = await self.client.get("/admin/catalog")
        self.assertEqual(response.status_code, 200)
        self.assertIn("我家的商品", response.text)
        self.assertNotIn("隔壁家的商品", response.text,
                         "隔壁品牌的商品外洩到這一頁了")
        self.assertNotIn("9,999", response.text, "隔壁品牌的價格外洩到這一頁了")

    async def test_b_an_endpoint_cannot_write_into_another_brand(self):
        response = await self._save_product(tenant_id=self.other_tenant_id)
        self.assertEqual(response.status_code, 403)
        rows = await product_cards.list_products(
            self.pool, self.other_tenant_id, include_inactive=True)
        self.assertEqual(rows, [], "被擋下來的請求還是寫進了隔壁品牌")

    async def test_c_editing_pages_hold_the_same_wall(self):
        await product_cards.upsert_product(
            self.pool, tenant_id=self.other_tenant_id, slug="theirs",
            name="隔壁家的商品", blurb="隔壁的說明")
        response = await self.client.get(
            f"/admin/catalog/products/{self.other_tenant_id}/theirs")
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("隔壁家的商品", response.text)

    # ------------------------------------------------------ 價格：端到端

    async def test_d_a_product_with_no_price_stays_priceless_on_the_page(self):
        """沒填價格 → 資料庫兩欄都是 NULL → 畫面上沒有任何價格形狀的字。"""
        await self._save_product(slug="custom", name="客製方案", blurb="依需求規劃")
        row = await product_cards.get_product(self.pool, self.tenant_id, "custom")
        self.assertIsNone(row["price_min"])
        self.assertIsNone(row["price_max"])

        response = await self.client.get(
            f"/admin/catalog/products/{self.tenant_id}/custom")
        self.assertEqual(response.status_code, 200)
        # 只看價格那一欄的措辭，整頁掃的話會被說明文字裡的舉例干擾。
        self.assertIn("未設定公開價", response.text)
        self.assertEqual(page._price_cell(row), "<span class='pill idle'>未設定公開價</span>")

    async def test_e_a_price_survives_the_round_trip_without_float_error(self):
        await self._save_product(slug="pro", price_min="1280.50", price_max="1880")
        row = await product_cards.get_product(self.pool, self.tenant_id, "pro")
        self.assertEqual(row["price_min"], Decimal("1280.50"))
        self.assertIn("1,280.50", page._price_cell(row))

    # -------------------------------------------- CHECK 約束翻成人話（真的撞）

    async def test_f_only_an_upper_bound_is_refused_in_plain_words(self):
        """半個價格：資料庫擋下來，而畫面上要看得懂為什麼。"""
        response = await self._save_product(slug="half", price_max="1880")
        self.assertEqual(response.status_code, 303)
        location = response.headers["location"]
        self.assertIn("error=", location)
        self.assertNotIn("product_cards_price_upper_needs_lower", location)
        self.assertIsNone(
            await product_cards.get_product(self.pool, self.tenant_id, "half"),
            "被拒絕的商品還是寫進去了")

    async def test_g_a_reversed_price_range_is_refused_in_plain_words(self):
        response = await self._save_product(slug="rev", price_min="1880", price_max="1280")
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers["location"])
        self.assertNotIn("product_cards_price_range_ordered", response.headers["location"])
        self.assertIsNone(
            await product_cards.get_product(self.pool, self.tenant_id, "rev"))

    async def test_h_a_half_coordinate_is_refused_in_plain_words(self):
        response = await self._save_point(slug="halfgeo", latitude="24.15")
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers["location"])
        self.assertIsNone(
            await pickup_points.get_point(self.pool, self.tenant_id, "halfgeo"))

    # ------------------------------------------------------ 上下架與排序

    async def test_i_toggling_and_sorting_really_change_the_row(self):
        await self._save_product(slug="insole")
        response = await self.client.post(
            f"/admin/catalog/products/{self.tenant_id}/insole/active",
            data={"is_active": "0"})
        self.assertEqual(response.status_code, 303)
        row = await product_cards.get_product(self.pool, self.tenant_id, "insole")
        self.assertFalse(row["is_active"], "按了下架，資料庫裡還是上架中")

        response = await self.client.post(
            f"/admin/catalog/products/{self.tenant_id}/insole/sort",
            data={"sort_order": "5"})
        self.assertEqual(response.status_code, 303)
        row = await product_cards.get_product(self.pool, self.tenant_id, "insole")
        self.assertEqual(row["sort_order"], 5)
        # 排序只准動排序：順手把說明清成 NULL 的話，卡片會在下一次群發才爆。
        self.assertEqual(row["blurb"], "走失風險的第一道防線")

    async def test_j_a_missing_slug_says_so_instead_of_pretending_it_worked(self):
        """回「已下架」但其實查無此商品的話，東西還掛在顧客眼前。"""
        response = await self.client.post(
            f"/admin/catalog/products/{self.tenant_id}/ghost/active",
            data={"is_active": "0"})
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers["location"])

    # ---------------------------------------------------- 營業時間：端到端

    async def test_k_both_hours_columns_come_from_one_input(self):
        """存進資料庫的兩欄必須是同一份輸入產生的，當場就不漂移。"""
        response = await self._save_point(slug="taichung")
        self.assertEqual(response.status_code, 303)
        row = await pickup_points.get_point(self.pool, self.tenant_id, "taichung")
        self.assertTrue(row["hours"], "班表模式卻沒有寫進結構化班表")
        self.assertEqual(row["hours_text"], pickup_points.describe_hours(row["hours"]))
        self.assertEqual(pickup_points.hours_drift(row), "")
        # 有了結構化班表，「現在有沒有開」才答得出來（True/False，而不是 None）。
        self.assertIsNotNone(pickup_points.is_open_now(row))

    async def test_l_the_text_mode_leaves_the_question_unanswered_on_purpose(self):
        response = await self._save_point(
            slug="irregular", hours_mode="text",
            hours_text="每週三公休，其餘 10:00-20:00")
        self.assertEqual(response.status_code, 303)
        row = await pickup_points.get_point(self.pool, self.tenant_id, "irregular")
        self.assertIsNone(row["hours"])
        self.assertEqual(row["hours_text"], "每週三公休，其餘 10:00-20:00")
        self.assertIsNone(pickup_points.is_open_now(row),
                          "沒有結構化班表卻猜得出「現在有沒有開」")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
