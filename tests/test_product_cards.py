"""商品介紹卡的測試：重點在**價格不能被編造**與**品牌牆**。

這兩件事的共通點是「錯了不會有人當場發現」：
    編造的價格看起來跟真的價格一模一樣，直到顧客拿著它來結帳；
    隔壁品牌的商品混進卡片裡，也長得跟自己的商品一樣正常。
所以這份測試的 deny 面（不該出現什麼）比 allow 面（送得出去）重要得多。

原始碼層面的斷言一律走 `ast.parse` / `ast.walk`，不用字串比對。
理由：字串比對驗不出「這句 SQL 真的帶了品牌條件」——註解裡出現
`tenant_id` 也會讓 assertIn 過關，而那條保護其實已經被拿掉了。
"""
import ast
import json
import pathlib
import sys
import unittest
import uuid
from decimal import Decimal
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import line_menu, line_messages, product_cards  # noqa: E402
from app.tenants import Tenant
from app.channels import line_channel  # noqa: E402
from app.qwen_answer_quality import FORBIDDEN_FACT_RE  # noqa: E402

SOURCE = (ROOT / "app" / "product_cards.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


# --------------------------------------------------------------- AST 小工具

def sql_literals(tree) -> list[str]:
    """取出原始碼裡所有字串常值（含 f-string 的常值片段）。

    f-string 的 SQL（`f"SELECT {_COLUMNS} FROM ..."`）在 AST 裡是 JoinedStr，
    它的固定文字被拆成幾段 Constant；這裡把每個 JoinedStr 的固定片段接回來，
    這樣「FROM product_cards ... WHERE tenant_id」才會落在同一段字裡。
    """
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            found.append("".join(
                part.value for part in node.values
                if isinstance(part, ast.Constant) and isinstance(part.value, str)))
    return found


def statements_touching(tree, table: str) -> list[str]:
    """真的在動這張表的 SQL（不是剛好提到表名的說明文字）。"""
    keys = (f"FROM {table}", f"INTO {table}", f"UPDATE {table}")
    return [text for text in sql_literals(tree) if any(k in text for k in keys)]


def names_called_in(tree, function_name: str) -> set[str]:
    """某個函式體內以名字呼叫過的所有函式。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == function_name:
            return {call.func.id for call in ast.walk(node)
                    if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)}
    raise AssertionError(f"原始碼裡找不到函式 {function_name}，這份測試的前提已經不成立。")


def assigned_value(tree, constant_name: str) -> ast.expr:
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == constant_name:
                    return node.value
    raise AssertionError(f"原始碼裡找不到 {constant_name} 的指派。")


# =============================================================== 不碰資料庫的部分

class PriceRedLineTests(unittest.TestCase):
    """價格那條紅線。這一組刻意不需要資料庫——
    「不准編價格」是這個模組最重要的保證，它不該因為某台機器沒有資料庫就驗不到。"""

    def test_a_no_price_means_no_price_line_at_all(self):
        """沒填價格的商品，卡片上不會出現任何價格形狀的字。

        ⚠️ 突變驗證用的就是這一條：把 product_cards.price_text 裡
        「price_min 是 None 就回空字串」那道保護拿掉、改成替它生出任何一段
        價格文字，這個測試必須變紅。
        """
        product = {"slug": "custom-kit", "name": "客製方案", "blurb": "依需求規劃，先聊聊",
                   "price_min": None, "price_max": None, "currency": "TWD"}
        self.assertEqual(product_cards.price_text(product), "",
                         "沒有價格的商品必須回空字串，不能改成任何替代說法")

        body = product_cards.card_body(product)
        self.assertEqual(body, "依需求規劃，先聊聊",
                         "卡片內文只能是那句說明，不能多出一行價格")
        self.assertFalse(any(ch.isdigit() for ch in body),
                         f"沒有價格的卡片竟然出現了數字：{body!r}")
        for shape in ("NT$", "$", "元", "起", "洽詢"):
            self.assertNotIn(shape, body, f"沒有價格的卡片出現了 {shape!r}：{body!r}")

        # 同一條紅線的另一半：app/qwen_answer_quality 對模型答案的價格形狀檢查。
        # 沒有價格的卡片內文必須連那個正規表示式都對不上——它匹配的是
        # NT$／$數字／數字元／數字%，也就是「看起來像報價」的每一種寫法。
        self.assertIsNone(FORBIDDEN_FACT_RE.search(body),
                          f"沒有價格的卡片內文命中了禁止的價格形狀：{body!r}")

        # 整張卡片（含按鈕）走完之後也一樣乾淨。
        card = product_cards.build_cards([product])[0]
        self.assertIsNone(FORBIDDEN_FACT_RE.search(card["body"]))

    def test_b_price_comes_out_exactly_as_stored(self):
        """有價格時照實顯示：不四捨五入、不換算、不加「約」。"""
        base = {"slug": "s", "name": "n", "blurb": "說明", "currency": "TWD"}
        self.assertEqual(
            product_cards.price_text({**base, "price_min": Decimal("1280"), "price_max": None}),
            "NT$1,280 起")
        self.assertEqual(
            product_cards.price_text({**base, "price_min": Decimal("1280"),
                                      "price_max": Decimal("1880")}),
            "NT$1,280–1,880")
        # 上下限相同是單一價格，不寫成「1,280–1,280」。
        self.assertEqual(
            product_cards.price_text({**base, "price_min": Decimal("1280"),
                                      "price_max": Decimal("1280")}),
            "NT$1,280")
        # 有小數就保留，整數不補 .00。
        self.assertEqual(
            product_cards.price_text({**base, "price_min": Decimal("1280.50"),
                                      "price_max": None}),
            "NT$1,280.50 起")
        # 不認得的幣別顯示代碼本身，不自己配一個符號。
        self.assertEqual(
            product_cards.price_text({**base, "currency": "USD",
                                      "price_min": Decimal("42"), "price_max": None}),
            "USD 42 起")

    def test_c_a_broken_price_is_refused_not_silently_dropped(self):
        """價格讀不懂時要炸，不能安靜地變成「這個商品沒有標價」。

        兩者對顧客的意義完全不同：一個是「要問」，一個是「我們不知道自己賣多少錢」。
        """
        with self.assertRaises(product_cards.ProductCardError):
            product_cards.price_text({"slug": "s", "name": "n", "blurb": "b",
                                      "price_min": "免費啦", "price_max": None})

    def test_d_only_an_upper_bound_is_treated_as_no_price(self):
        """只有上限沒有下限（壞資料）不從上限反推一個下限——當成沒有價格。"""
        text = product_cards.price_text({"slug": "s", "name": "n", "blurb": "b",
                                         "price_min": None, "price_max": Decimal("1880")})
        self.assertEqual(text, "")


class CardShapeTests(unittest.TestCase):
    """卡片的形狀：長度、按鈕數、張數。上限一律引用 line_messages，不自己寫數字。"""

    def _product(self, **overrides) -> dict:
        product = {"slug": f"p{uuid.uuid4().hex[:6]}", "name": "定位鞋墊",
                   "blurb": "走失風險的第一道防線", "price_min": Decimal("1280"),
                   "price_max": None, "currency": "TWD",
                   "image_url": "https://example.com/a.jpg",
                   "link_url": "https://example.com/a"}
        product.update(overrides)
        return product

    def test_a_every_carousel_column_gets_exactly_one_button(self):
        """有連結與沒連結的商品混在一起，按鈕數仍然一致。

        LINE 規定輪播每張的按鈕數必須相同，不同就整則被拒收。這一條擋的是
        「行銷填了一半的連結」——那是遲早會發生的事，而它會讓整則群發失敗。
        """
        products = [self._product(), self._product(link_url=None),
                    self._product(link_url="")]
        cards = product_cards.build_cards(products)
        self.assertEqual([len(c["buttons"]) for c in cards], [1, 1, 1])
        # 沒有連結的那兩張改走 postback（免訊息費，又留得住興趣訊號）。
        self.assertIn("url", cards[0]["buttons"][0])
        for card in cards[1:]:
            self.assertTrue(card["buttons"][0]["data"].startswith(
                product_cards.POSTBACK_PREFIX))
        # line_messages 是最後一道關：組得出來就代表按鈕數這關過了。
        message = product_cards.product_carousel(products)
        self.assertEqual(message["template"]["type"], "carousel")
        self.assertEqual(len(message["template"]["columns"]), 3)

    def test_b_too_many_products_is_refused_not_truncated(self):
        """超過 10 張當場退件。安靜取前 10 個等於替行銷決定砍掉哪幾個商品。"""
        products = [self._product() for _ in range(product_cards.MAX_CARDS + 1)]
        with self.assertRaises(product_cards.ProductCardError) as caught:
            product_cards.build_cards(products)
        self.assertIn(str(product_cards.MAX_CARDS), str(caught.exception))

    def test_c_a_body_that_would_be_rejected_by_line_is_refused_here_first(self):
        """說明加上價格超過 LINE 的內文上限時，錯誤訊息要講得出差幾個字。"""
        blurb = "字" * line_messages.TEMPLATE_TEXT_MAX
        with self.assertRaises(product_cards.ProductCardError) as caught:
            product_cards.card_body(self._product(blurb=blurb))
        self.assertIn("超過", str(caught.exception))

    def test_d_a_button_that_does_nothing_is_refused(self):
        """既沒連結也沒代號的商品做不出按鈕——點下去沒反應的卡片不該送出去。"""
        with self.assertRaises(product_cards.ProductCardError):
            product_cards.build_cards([self._product(link_url=None, slug="")])

    def test_e_limits_are_borrowed_from_line_messages_not_re_declared(self):
        """MAX_CARDS 必須指向 line_messages 的常數，不能是寫死的 10。

        用 AST 檢查指派的右手邊是不是一個屬性存取，而不是字串比對：
        字串比對只能看到「這一行提到了 CAROUSEL_COLUMNS_MAX」，
        看不出它是不是真的被拿去當值用。
        """
        value = assigned_value(TREE, "MAX_CARDS")
        self.assertIsInstance(value, ast.Attribute,
                              "MAX_CARDS 應該直接引用 line_messages 的常數")
        self.assertEqual(value.attr, "CAROUSEL_COLUMNS_MAX")
        self.assertEqual(product_cards.MAX_CARDS, line_messages.CAROUSEL_COLUMNS_MAX)

    def test_f_the_body_is_built_through_the_guarded_price_function(self):
        """卡片內文一定經過 price_text（紅線就住在那裡）。

        同樣用 AST 找出 card_body 裡實際呼叫過的函式名，而不是搜尋原始碼字串——
        註解裡寫 price_text 不算數。
        """
        self.assertIn("price_text", names_called_in(TREE, "card_body"))


class TenantWallSourceTests(unittest.TestCase):
    """品牌牆的靜態檢查：每一句動到 product_cards 的 SQL 都得自己帶 tenant_id。"""

    def test_every_statement_carries_the_brand_condition(self):
        statements = statements_touching(TREE, "product_cards")
        self.assertGreaterEqual(
            len(statements), 4,
            "找不到預期數量的 SQL，可能是查詢改寫成別的形狀了；請先更新這份測試的取法")
        for sql in statements:
            self.assertIn("tenant_id", sql,
                          f"這句 SQL 沒有帶品牌條件，會讀到別家品牌的商品：\n{sql}")


# =================================================================== 真資料庫

class ProductCardDbTests(IsolatedSchemaTestCase):
    WHAT = "商品介紹卡（品牌牆、價格欄位的資料庫保護、卡片產生）"
    PREFIX = "prodcard"
    EXTRA_MIGRATIONS = ("037-product-cards.sql",)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"pc-{stamp}", f"商品卡測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"pc-{stamp}", "商品卡測試品牌", sid)
            # 品牌牆要驗，就一定要有第二個品牌可以被跨過去。
            self.other_tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"pc2-{stamp}", "隔壁品牌", sid)

    async def _add(self, tenant_id=None, **overrides) -> int:
        kwargs = dict(tenant_id=tenant_id or self.tenant_id,
                      slug=f"item-{uuid.uuid4().hex[:6]}", name="定位鞋墊",
                      blurb="走失風險的第一道防線", price_min=Decimal("1280"),
                      link_url="https://example.com/a")
        kwargs.update(overrides)
        return await product_cards.upsert_product(self.pool, **kwargs)

    # ------------------------------------------------------------- 品牌牆

    async def test_a_listing_never_returns_another_brands_products(self):
        """⚠️ 突變驗證用的就是這一條：拿掉 list_products 那句 SQL 的
        `tenant_id = $1`，隔壁品牌的商品（含價格）就會被唸給顧客聽，
        這個測試必須變紅。"""
        await self._add(slug="mine", name="我家的商品")
        await self._add(tenant_id=self.other_tenant_id, slug="theirs",
                        name="隔壁家的商品", price_min=Decimal("9999"))

        mine = await product_cards.list_products(self.pool, self.tenant_id)
        self.assertEqual([p["slug"] for p in mine], ["mine"])
        self.assertTrue(all(p["tenant_id"] == self.tenant_id for p in mine))
        names = " ".join(p["name"] for p in mine)
        self.assertNotIn("隔壁家", names, "隔壁品牌的商品外洩到這個品牌的清單裡了")

        theirs = await product_cards.list_products(self.pool, self.other_tenant_id)
        self.assertEqual([p["slug"] for p in theirs], ["theirs"])

    async def test_b_get_product_does_not_cross_the_brand_wall(self):
        """同名 slug 在兩個品牌下是兩個商品，查自己的只能查到自己的。"""
        await self._add(slug="starter-kit", name="我家的入門組")
        await self._add(tenant_id=self.other_tenant_id, slug="starter-kit",
                        name="隔壁的入門組")
        found = await product_cards.get_product(self.pool, self.tenant_id, "starter-kit")
        self.assertEqual(found["name"], "我家的入門組")
        self.assertEqual(found["tenant_id"], self.tenant_id)

    async def test_c_set_active_only_touches_this_brand(self):
        await self._add(slug="shared", name="我家的")
        await self._add(tenant_id=self.other_tenant_id, slug="shared", name="隔壁的")
        self.assertTrue(await product_cards.set_active(
            self.pool, self.tenant_id, "shared", False))
        async with self.pool.acquire() as conn:
            still_on = await conn.fetchval(
                "SELECT is_active FROM product_cards WHERE tenant_id=$1 AND slug=$2",
                self.other_tenant_id, "shared")
        self.assertTrue(still_on, "下架自己的商品時把隔壁品牌的也一起下架了")
        # 查無此商品時要回 False，否則後台會顯示「已下架」而東西還在。
        self.assertFalse(await product_cards.set_active(
            self.pool, self.tenant_id, "no-such-product", False))

    # --------------------------------------------------- 價格在資料庫這一層

    async def test_d_prices_survive_the_round_trip_without_float_error(self):
        """NUMERIC 存進去、Decimal 拿回來，一分錢都不差。"""
        await self._add(slug="exact", price_min="1280.50", price_max="1880.05")
        row = await product_cards.get_product(self.pool, self.tenant_id, "exact")
        self.assertEqual(row["price_min"], Decimal("1280.50"))
        self.assertEqual(row["price_max"], Decimal("1880.05"))
        self.assertEqual(product_cards.price_text(row), "NT$1,280.50–1,880.05")

    async def test_e_a_product_with_no_price_stays_priceless_end_to_end(self):
        """沒有價格的商品，從資料庫一路到卡片都不會長出價格。"""
        await self._add(slug="quote-only", name="客製專案", blurb="依需求規劃",
                        price_min=None, price_max=None)
        row = await product_cards.get_product(self.pool, self.tenant_id, "quote-only")
        self.assertIsNone(row["price_min"])
        card = product_cards.build_cards([row])[0]
        self.assertEqual(card["body"], "依需求規劃")
        self.assertIsNone(FORBIDDEN_FACT_RE.search(card["body"]))

    async def test_f_the_database_refuses_half_and_reversed_prices(self):
        """程式那層會被改，CHECK 不會。三種壞價格都要在資料庫這一層被擋下。"""
        import asyncpg

        async with self.pool.acquire() as conn:
            # 只有上限沒有下限＝半個價格，顯示端面對它最自然的動作就是補一個下限。
            with self.assertRaises(asyncpg.exceptions.CheckViolationError) as caught:
                await conn.execute(
                    "INSERT INTO product_cards(tenant_id,slug,name,blurb,price_max)"
                    " VALUES($1,'half','半個價格','說明',1880)", self.tenant_id)
            self.assertIn("upper_needs_lower", str(caught.exception))

            # 上限低於下限會被渲染成「NT$1,880–1,280」。
            with self.assertRaises(asyncpg.exceptions.CheckViolationError) as caught:
                await conn.execute(
                    "INSERT INTO product_cards(tenant_id,slug,name,blurb,price_min,price_max)"
                    " VALUES($1,'rev','顛倒的區間','說明',1880,1280)", self.tenant_id)
            self.assertIn("range_ordered", str(caught.exception))

            # 負數價格。
            with self.assertRaises(asyncpg.exceptions.CheckViolationError):
                await conn.execute(
                    "INSERT INTO product_cards(tenant_id,slug,name,blurb,price_min)"
                    " VALUES($1,'neg','負價','說明',-1)", self.tenant_id)

    async def test_g_the_database_refuses_urls_line_would_silently_drop(self):
        """http 的圖不會報錯，它會安靜地不顯示——所以不准存進來。"""
        import asyncpg

        async with self.pool.acquire() as conn:
            with self.assertRaises(asyncpg.exceptions.CheckViolationError):
                await conn.execute(
                    "INSERT INTO product_cards(tenant_id,slug,name,blurb,image_url)"
                    " VALUES($1,'httpimg','圖','說明','http://example.com/a.jpg')",
                    self.tenant_id)

    # ------------------------------------------------------- 對外的那個能力

    async def test_h_product_cards_for_picks_the_right_shape(self):
        """一個商品用圖文框、多個用輪播、沒有商品回 None（不是空訊息）。"""
        self.assertIsNone(await product_cards.product_cards_for(self.pool, self.tenant_id),
                          "沒有商品時要回 None，讓呼叫端改走原本的純文字")

        await self._add(slug="only-one", name="唯一的商品")
        single = await product_cards.product_cards_for(self.pool, self.tenant_id)
        self.assertEqual(single["template"]["type"], "buttons")

        await self._add(slug="second", name="第二個商品")
        many = await product_cards.product_cards_for(self.pool, self.tenant_id)
        self.assertEqual(many["template"]["type"], "carousel")
        self.assertEqual(len(many["template"]["columns"]), 2)
        # altText 不能是空的，否則顧客的通知列只會看到一則空白訊息。
        self.assertTrue(many["altText"].strip())

    async def test_i_inactive_products_are_left_out_by_default(self):
        """預設只給上架中的：錯的方向必須是「少介紹一個」，不是「介紹了停售品」。"""
        await self._add(slug="live", name="上架中")
        await self._add(slug="gone", name="已下架", is_active=False)
        visible = await product_cards.list_products(self.pool, self.tenant_id)
        self.assertEqual([p["slug"] for p in visible], ["live"])
        everything = await product_cards.list_products(
            self.pool, self.tenant_id, include_inactive=True)
        self.assertEqual({p["slug"] for p in everything}, {"live", "gone"})

    async def test_j_products_come_back_in_the_order_marketing_set(self):
        await self._add(slug="third", sort_order=30)
        await self._add(slug="first", sort_order=10)
        await self._add(slug="second", sort_order=20)
        order = [p["slug"] for p in await product_cards.list_products(
            self.pool, self.tenant_id)]
        self.assertEqual(order, ["first", "second", "third"])

    async def test_k_upsert_updates_in_place_instead_of_duplicating(self):
        first = await self._add(slug="same", name="舊名字", price_min=Decimal("100"))
        second = await self._add(slug="same", name="新名字", price_min=Decimal("200"))
        self.assertEqual(first, second, "同一個 slug 應該就地更新，不是再開一列")
        row = await product_cards.get_product(self.pool, self.tenant_id, "same")
        self.assertEqual(row["name"], "新名字")
        self.assertEqual(row["price_min"], Decimal("200"))

    async def test_l_a_product_that_cannot_be_rendered_never_reaches_the_table(self):
        """組不出卡片的商品在存檔那一刻就被退件，不是等群發按下去才爆。"""
        with self.assertRaises(product_cards.ProductCardError):
            await self._add(slug="toolong", blurb="字" * 80)
        async with self.pool.acquire() as conn:
            count = await conn.fetchval(
                "SELECT count(*) FROM product_cards WHERE tenant_id=$1 AND slug=$2",
                self.tenant_id, "toolong")
        self.assertEqual(count, 0, "退件的商品竟然還是寫進資料庫了")

    async def test_m_changing_the_order_changes_only_the_order(self):
        """後台的排序小格子走的是 set_sort_order，它只准動那一欄。

        走 upsert 的話要求整份欄位都在手上，少帶一欄（例如說明）就會把它
        蓋成空的，然後卡片在下一次群發才爆——那時沒有人會把「卡片壞了」
        聯想到「三週前有人調過順序」。
        """
        await self._add(slug="movable", name="要調順序的", blurb="原本的說明",
                        price_min=Decimal("1280"), sort_order=100)
        self.assertTrue(await product_cards.set_sort_order(
            self.pool, self.tenant_id, "movable", 5))
        row = await product_cards.get_product(self.pool, self.tenant_id, "movable")
        self.assertEqual(row["sort_order"], 5)
        self.assertEqual(row["blurb"], "原本的說明", "調個順序把說明弄不見了")
        self.assertEqual(row["price_min"], Decimal("1280"), "調個順序把價格弄不見了")

    async def test_n_changing_the_order_stops_at_the_brand_wall(self):
        """同名 slug 在兩個品牌下是兩個商品，調自己的不能動到隔壁的。"""
        await self._add(slug="shared", name="我家的", sort_order=100)
        await self._add(tenant_id=self.other_tenant_id, slug="shared",
                        name="隔壁的", sort_order=100)
        self.assertTrue(await product_cards.set_sort_order(
            self.pool, self.tenant_id, "shared", 1))
        theirs = await product_cards.get_product(
            self.pool, self.other_tenant_id, "shared")
        self.assertEqual(theirs["sort_order"], 100, "調自己的排序時動到了隔壁品牌")
        self.assertFalse(await product_cards.set_sort_order(
            self.pool, self.tenant_id, "no-such-product", 1),
            "查無此商品卻回報改成功，後台會顯示一個沒有發生的變更")


# ==================================================== 顧客那一側真的呼叫得到

class _Conn:
    """夠讓 list_products 跑完的最小連線。"""

    def __init__(self, rows):
        self.rows = [dict(r) for r in rows]
        self.calls: list[tuple] = []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return self.rows


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Acquire(self.conn)


def _app(pool):
    return SimpleNamespace(state=SimpleNamespace(pool=pool))


def _tenant():
    return Tenant(id=1, slug="alpha", name="甲品牌")


class ProductWiringTests(unittest.IsolatedAsyncioTestCase):
    """顧客問「有什麼產品」時，這個模組真的會被呼叫到。

    在這一刀之前 `app/channels/line_channel.py` 一次都沒有呼叫過 product_cards：
    模組做好了、測試全綠、零呼叫端——對顧客而言就等於不存在，
    他問「有什麼產品」拿到的永遠是同一段固定文字。
    """

    def test_a_the_wiring_reuses_the_existing_menu_detection(self):
        """接線用的是 line_menu 既有的意圖代碼，不是另寫一套關鍵字比對。

        另寫一套的話，同一句話會在兩個地方各判斷一次，而 line_menu.detect
        光是 product 就認得二十幾種問法——抄不完，也抄不對。
        """
        for question in ("有什麼產品", "你們賣什麼", "介紹一下商品", "產品"):
            self.assertIn(line_menu.detect(question),
                          line_channel.PRODUCT_MENU_KINDS,
                          f"「{question}」沒有被接到商品卡")
        for kind in line_channel.PRODUCT_MENU_KINDS:
            self.assertIn(kind, line_menu.REPLIES,
                          f"{kind} 不是 line_menu 認得的意圖，接線接到了一個不存在的東西")

    async def test_b_asking_for_products_really_produces_a_carousel(self):
        """真的走一次 `_catalog_messages`，而不是比對原始碼。"""
        conn = _Conn([{"id": 1, "tenant_id": 1, "slug": "a", "name": "定位鞋墊",
                       "blurb": "走失風險的第一道防線", "image_url": None,
                       "link_url": "https://example.com/a",
                       "price_min": Decimal("1280"), "price_max": None,
                       "currency": "TWD", "sort_order": 1, "is_active": True},
                      {"id": 2, "tenant_id": 1, "slug": "b", "name": "定位器",
                       "blurb": "掛在包上也行", "image_url": None,
                       "link_url": None, "price_min": None, "price_max": None,
                       "currency": "TWD", "sort_order": 2, "is_active": True}])
        messages = await line_channel._catalog_messages(
            _app(_Pool(conn)), _tenant(), "product", "先講一句話", ["規格尺寸"])

        self.assertIsNotNone(messages, "有兩個上架商品卻沒有組出卡片")
        self.assertEqual(len(messages), 2, "應該是「一段文字 ＋ 一則卡片」")
        self.assertEqual(messages[0]["type"], "text")
        self.assertIn("先講一句話", messages[0]["text"])
        self.assertEqual(messages[1]["type"], "template")
        self.assertEqual(messages[1]["template"]["type"], "carousel")
        self.assertEqual(len(messages[1]["template"]["columns"]), 2)
        self.assertTrue(conn.calls, "組出了卡片卻沒有查過資料庫")
        # 比對 WHERE 裡那個等值條件，不是「SQL 裡有沒有 tenant_id 這幾個字」——
        # `_COLUMNS` 的 SELECT 清單本來就含 tenant_id，光找那幾個字的話，
        # 把 WHERE 的品牌條件整條拿掉，這個斷言照樣是綠的（2026-09-05 突變驗證實測）。
        self.assertTrue(all("tenant_id = $1" in sql for sql, _ in conn.calls),
                        f"查商品的 SQL 沒有在 WHERE 帶品牌條件：{conn.calls}")
        # 快速回覆只有掛在最後一則才會顯示，掛在第一則會安靜地不出現。
        self.assertIn("quickReply", messages[1])
        self.assertNotIn("quickReply", messages[0])

    async def test_c_the_carousel_never_invents_a_price(self):
        """沒填價格的商品，送出去的卡片裡不能有任何價格形狀的字。

        這是價格紅線在**接線之後**的樣子：模組守得住不代表接線之後還守得住。
        """
        conn = _Conn([{"id": 1, "tenant_id": 1, "slug": "custom", "name": "客製方案",
                       "blurb": "依需求規劃，先聊聊", "image_url": None,
                       "link_url": None, "price_min": None, "price_max": None,
                       "currency": "TWD", "sort_order": 1, "is_active": True}])
        messages = await line_channel._catalog_messages(
            _app(_Pool(conn)), _tenant(), "product", "先講一句話", [])
        payload = json.dumps(messages, ensure_ascii=False)
        self.assertFalse(FORBIDDEN_FACT_RE.search(payload),
                         f"送出去的卡片裡出現了價格形狀的字：{payload}")

    async def test_d_a_brand_with_no_products_falls_back_to_the_old_text(self):
        """還沒填商品不是錯誤狀況：回 None，呼叫端就照原本的純文字回覆。

        回一則空卡片比回舊文字糟得多——它會佔掉一則訊息，而且什麼都沒說。
        """
        messages = await line_channel._catalog_messages(
            _app(_Pool(_Conn([]))), _tenant(), "product", "先講一句話", [])
        self.assertIsNone(messages)

    async def test_e_an_unrelated_menu_kind_is_left_alone(self):
        """沒有接線的意圖不能被順手改掉——那些回覆是有人一句一句寫的。"""
        self.assertIsNone(await line_channel._catalog_messages(
            _app(_Pool(_Conn([]))), _tenant(), "battery", "先講一句話", []))

    def test_f_the_handler_really_routes_through_the_wiring(self):
        """`_handle_event` 真的會叫到 `_catalog_messages` 與 `reply_messages`。

        看 AST 不看字串：檔案裡的說明段落也提到了這兩個名字，
        字串比對會被那段解釋騙成永遠綠。
        """
        source = (ROOT / "app" / "channels" / "line_channel.py").read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "_handle_event":
                called = {call.func.id for call in ast.walk(node)
                          if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)}
                self.assertIn("_catalog_messages", called,
                              "問答那一側又變回只回固定文字了")
                self.assertIn("reply_messages", called,
                              "卡片組出來了卻沒有送出去的路徑")
                return
        self.fail("line_channel 裡找不到 _handle_event，這份測試的前提已經不成立")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
