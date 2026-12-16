"""代購點查詢的測試：品牌牆、關鍵字不會變成「對到全部」、最近的點排得對。

三個最容易安靜出錯的地方，各有一組測試盯著：

  1. 品牌牆——把隔壁品牌的地址與電話唸給顧客聽，是同時得罪兩家客戶的錯。
  2. 關鍵字裡的 `%`——LIKE 的萬用字元。顧客打一個 `%` 就對到全部據點，
     而那個結果看起來像功能正常。
  3. 「現在有沒有開」——沒有結構化班表時必須回「不知道」。猜錯的代價是
     顧客白跑一趟，而那是我們永遠不會知道的失敗。

距離的部分刻意用純函式測（不必先有資料庫），而且用數學上可以自己驗算的
性質，不用查來的參考距離：緯度一度的大圓距離 = 2πR/360，R 就寫在
app/pickup_points.EARTH_RADIUS_KM 裡。這樣測試證明的是「公式對」，
而不是「跟某個網站抄來的數字一樣」。

原始碼層面的斷言一律走 `ast.parse` / `ast.walk`（理由見 tests/test_product_cards.py）。
"""
import ast
import json
import math
import pathlib
import sys
import unittest
import uuid
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import line_menu, pickup_points  # noqa: E402
from app.tenants import Tenant
from app.channels import line_channel  # noqa: E402
from app.service_hours import TAIPEI  # noqa: E402

SOURCE = (ROOT / "app" / "pickup_points.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

# 一度緯度的大圓距離。這不是查來的：大圓一圈是 2πR，一度就是它的 1/360。
DEGREE_KM = 2 * math.pi * pickup_points.EARTH_RADIUS_KM / 360


def sql_literals(tree) -> list[str]:
    """原始碼裡所有字串常值，f-string 的固定片段接回同一段（同 test_product_cards）。"""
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
    keys = (f"FROM {table}", f"INTO {table}", f"UPDATE {table}")
    return [text for text in sql_literals(tree) if any(k in text for k in keys)]


def calls_in(tree, function_name: str) -> set[str]:
    """某個函式體內實際呼叫過的名字（含 `模組.函式` 這種屬性呼叫）。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == function_name:
            names = set()
            for call in ast.walk(node):
                if not isinstance(call, ast.Call):
                    continue
                if isinstance(call.func, ast.Name):
                    names.add(call.func.id)
                elif isinstance(call.func, ast.Attribute):
                    names.add(call.func.attr)
            return names
    raise AssertionError(f"原始碼裡找不到函式 {function_name}，這份測試的前提已經不成立。")


# =============================================================== 距離（純函式）

class HaversineTests(unittest.TestCase):

    def test_a_the_formula_matches_what_the_geometry_says(self):
        """緯度一度 = 大圓周長的 1/360。這是公式該有的性質，不是抄來的數字。"""
        self.assertAlmostEqual(pickup_points.haversine_km(0, 0, 1, 0), DEGREE_KM, places=6)
        # 赤道上的經度一度也是同一個長度。
        self.assertAlmostEqual(pickup_points.haversine_km(0, 0, 0, 1), DEGREE_KM, places=6)
        # 緯度 60 度上的經度一度是赤道的一半（cos 60° = 0.5）。
        # 這一條抓的是「經緯度被寫反」這類最常見的實作錯誤。
        self.assertAlmostEqual(pickup_points.haversine_km(60, 0, 60, 1),
                               DEGREE_KM / 2, places=2)

    def test_b_zero_and_symmetry(self):
        """同一點的距離是 0；A→B 與 B→A 一樣長。"""
        self.assertEqual(pickup_points.haversine_km(25.03, 121.56, 25.03, 121.56), 0.0)
        there = pickup_points.haversine_km(25.03, 121.56, 24.14, 120.69)
        back = pickup_points.haversine_km(24.14, 120.69, 25.03, 121.56)
        self.assertAlmostEqual(there, back, places=9)

    def test_c_very_close_points_do_not_lose_precision(self):
        """相鄰兩個據點（約 11 公尺）也要算得出來。

        這正是 asin 版本比 acos 版本重要的地方——acos 在兩點很近時
        浮點誤差會放大到公尺等級，而「同一條街上哪一家比較近」就是靠這個。
        """
        distance = pickup_points.haversine_km(25.0, 121.0, 25.0001, 121.0)
        self.assertAlmostEqual(distance, DEGREE_KM * 0.0001, places=6)
        self.assertGreater(distance, 0)


class RankingTests(unittest.TestCase):

    def _point(self, slug, lat=None, lon=None, **extra) -> dict:
        point = {"id": abs(hash(slug)) % 10000, "slug": slug, "name": slug,
                 "address": "某路一號", "latitude": lat, "longitude": lon,
                 "sort_order": 100}
        point.update(extra)
        return point

    def test_a_nearest_first_and_cut_to_the_limit(self):
        origin = (25.0, 121.0)
        points = [self._point("far", 25.2, 121.0),      # 約 22 公里
                  self._point("near", 25.01, 121.0),    # 約 1.1 公里
                  self._point("mid", 25.05, 121.0)]     # 約 5.6 公里
        ranked = pickup_points.rank_by_distance(points, *origin, limit=2)
        self.assertEqual([p["slug"] for p in ranked], ["near", "mid"])
        self.assertAlmostEqual(ranked[0]["distance_km"], DEGREE_KM * 0.01, places=4)

    def test_b_points_without_coordinates_are_left_out_not_put_last(self):
        """沒有座標的據點不是「比較遠」，是「不知道多遠」。

        排在最後會讓它出現在一個叫做「離你最近」的清單裡，那是在騙人。
        （它們仍然出現在 list_points 與 search_points 的結果裡。）
        """
        points = [self._point("no-coords"), self._point("has-coords", 25.01, 121.0)]
        ranked = pickup_points.rank_by_distance(points, 25.0, 121.0, limit=5)
        self.assertEqual([p["slug"] for p in ranked], ["has-coords"])

    def test_c_ties_break_the_same_way_every_time(self):
        """同址的兩個據點（同一棟樓的兩個櫃位）順序要穩定，
        否則顧客這次看到的第一個跟上次不一樣。"""
        points = [self._point("b", 25.01, 121.0, sort_order=200),
                  self._point("a", 25.01, 121.0, sort_order=100)]
        for _ in range(5):
            ranked = pickup_points.rank_by_distance(points, 25.0, 121.0, limit=2)
            self.assertEqual([p["slug"] for p in ranked], ["a", "b"])

    def test_d_bad_coordinates_are_refused_not_treated_as_zero(self):
        """壞座標要當場炸。當成 (0,0) 會回一組「離幾內亞灣最近」的據點，
        而那個答案看起來跟正確答案一樣理直氣壯。"""
        points = [self._point("x", 25.01, 121.0)]
        # 經緯度寫反：緯度不可能是 121。
        with self.assertRaises(pickup_points.PickupPointError) as caught:
            pickup_points.rank_by_distance(points, 121.5645, 25.0339)
        self.assertIn("寫反", str(caught.exception))
        with self.assertRaises(pickup_points.PickupPointError):
            pickup_points.rank_by_distance(points, "台北車站", 121.0)
        with self.assertRaises(pickup_points.PickupPointError):
            pickup_points.rank_by_distance(points, float("nan"), 121.0)
        with self.assertRaises(pickup_points.PickupPointError):
            pickup_points.rank_by_distance(points, 25.0, 121.0, limit=0)


# =========================================================== 現在有沒有開（純函式）

class OpeningHoursTests(unittest.TestCase):
    """本刀的取捨在這裡被釘住：文字是主、結構化是選填、沒填就回「不知道」。"""

    # 2026-09-08 是星期二。respect_public_holidays 關掉，讓這組測試不依賴
    # 行政院行事曆快取的有無——那份快取的內容不是這一刀要驗的東西。
    HOURS = {"weekdays": [1, 2, 3, 4, 5], "open": "09:00", "close": "18:00",
             "breaks": [["12:00", "13:00"]], "respect_public_holidays": False}

    def _at(self, day: int, hour: int, minute: int = 0) -> datetime:
        return datetime(2026, 9, day, hour, minute, tzinfo=TAIPEI)

    def test_a_no_structured_hours_means_we_say_we_do_not_know(self):
        """⚠️ 這是這一段設計最重要的一條：沒有 hours 就回 None，不猜。

        None 不等於 False——「沒開」與「不知道有沒有開」對顧客是兩件事，
        前者叫他別去，後者叫他打個電話。
        """
        for point in ({"slug": "a", "hours_text": "週一至週五 09:00-18:00"},
                      {"slug": "b", "hours": None},
                      {"slug": "c", "hours": {}},
                      {"slug": "d", "hours": "這不是 JSON"},
                      {"slug": "e", "hours": "[1,2,3]"}):
            self.assertIsNone(pickup_points.is_open_now(point, self._at(8, 10)),
                              f"{point!r} 應該回 None（不知道），而不是一個是非答案")

    def test_b_structured_hours_answer_the_question(self):
        point = {"slug": "shop", "hours": self.HOURS}
        self.assertTrue(pickup_points.is_open_now(point, self._at(8, 10)))    # 週二上午
        self.assertFalse(pickup_points.is_open_now(point, self._at(8, 12, 30)))  # 午休
        self.assertFalse(pickup_points.is_open_now(point, self._at(8, 20)))   # 下班後
        self.assertFalse(pickup_points.is_open_now(point, self._at(6, 10)))   # 週日

    def test_c_hours_read_back_as_a_json_string_still_work(self):
        """asyncpg 預設把 jsonb 讀成字串，資料庫來的那一筆必須也能判斷。"""
        point = {"slug": "shop", "hours": json.dumps(self.HOURS)}
        self.assertTrue(pickup_points.is_open_now(point, self._at(8, 10)))

    def test_d_the_service_hours_module_is_reused_not_reimplemented(self):
        """班表解析必須交給 app/service_hours，不是在這裡再寫一份。

        用 AST 找出 is_open_now 實際呼叫過的名字——再發明一份班表解析
        等於再犯一次那個模組已經修好的每一個 bug（午休、時區、壞設定）。
        """
        self.assertIn("resolve_service_hours", calls_in(TREE, "is_open_now"))

    def test_e_the_text_is_what_customers_see(self):
        """顯示端只信 hours_text，不把「現在營業中」寫進格式化結果——
        那是一個會過期的事實（顧客可能十分鐘後才看到訊息）。"""
        point = {"name": "台中門市", "address": "台中市西屯區某路 1 號",
                 "phone": "04-1234-5678", "hours_text": "週一至週五 09:00-18:00",
                 "hours": self.HOURS}
        text = pickup_points.describe_point(point)
        self.assertIn("週一至週五 09:00-18:00", text)
        self.assertNotIn("營業中", text)
        self.assertNotIn("休息中", text)

    def test_f_an_empty_result_says_something_rather_than_nothing(self):
        """空字串送出去是一則空白訊息：顧客以為壞了，而且還花掉一則額度。"""
        self.assertTrue(pickup_points.format_points([]).strip())


class TenantWallSourceTests(unittest.TestCase):

    def test_every_statement_carries_the_brand_condition(self):
        statements = statements_touching(TREE, "pickup_points")
        self.assertGreaterEqual(
            len(statements), 4,
            "找不到預期數量的 SQL，可能是查詢改寫成別的形狀了；請先更新這份測試的取法")
        for sql in statements:
            self.assertIn("tenant_id", sql,
                          f"這句 SQL 沒有帶品牌條件，會讀到別家品牌的據點：\n{sql}")


# =================================================================== 真資料庫

class PickupPointDbTests(IsolatedSchemaTestCase):
    WHAT = "代購點查詢（品牌牆、關鍵字跳脫、最近的點、座標的資料庫保護）"
    PREFIX = "pickup"
    EXTRA_MIGRATIONS = ("038-pickup-points.sql",)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"pp-{stamp}", f"據點測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"pp-{stamp}", "據點測試品牌", sid)
            self.other_tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"pp2-{stamp}", "隔壁品牌", sid)

    async def _add(self, tenant_id=None, **overrides) -> int:
        kwargs = dict(tenant_id=tenant_id or self.tenant_id,
                      slug=f"pt-{uuid.uuid4().hex[:6]}", name="門市",
                      address="台北市信義區某路 1 號")
        kwargs.update(overrides)
        return await pickup_points.upsert_point(self.pool, **kwargs)

    # ------------------------------------------------------------- 品牌牆

    async def test_a_listing_never_returns_another_brands_points(self):
        """⚠️ 突變驗證用的就是這一條：拿掉 list_points 那句 SQL 的
        `tenant_id = $1`，隔壁品牌的地址與電話就會被唸給顧客聽。"""
        await self._add(slug="mine", name="我家的門市")
        await self._add(tenant_id=self.other_tenant_id, slug="theirs",
                        name="隔壁家的門市", phone="02-0000-0000")

        mine = await pickup_points.list_points(self.pool, self.tenant_id)
        self.assertEqual([p["slug"] for p in mine], ["mine"])
        self.assertNotIn("隔壁家", " ".join(p["name"] for p in mine),
                         "隔壁品牌的據點外洩到這個品牌的清單裡了")

    async def test_b_search_and_nearest_hold_the_same_wall(self):
        await self._add(slug="mine", name="台中門市", address="台中市西屯區某路 1 號",
                        latitude=24.1, longitude=120.6)
        await self._add(tenant_id=self.other_tenant_id, slug="theirs",
                        name="台中門市", address="台中市西區某路 2 號",
                        latitude=24.1, longitude=120.6)

        found = await pickup_points.search_points(self.pool, self.tenant_id, "台中")
        self.assertEqual([p["slug"] for p in found], ["mine"])

        near = await pickup_points.nearest_points(self.pool, self.tenant_id, 24.1, 120.6)
        self.assertEqual([p["slug"] for p in near], ["mine"])

    # ------------------------------------------------------------- 關鍵字

    async def test_c_wildcards_in_the_keyword_do_not_match_everything(self):
        """`%` 與 `_` 是 LIKE 的萬用字元。顧客打一個 `%` 就對到全部據點，
        而那個結果看起來跟功能正常一模一樣。"""
        await self._add(slug="a", name="台北門市", address="台北市中山區某路 1 號")
        await self._add(slug="b", name="台中門市", address="台中市西屯區某路 2 號")

        self.assertEqual(await pickup_points.search_points(self.pool, self.tenant_id, "%"), [])
        self.assertEqual(await pickup_points.search_points(self.pool, self.tenant_id, "_"), [])
        self.assertEqual(
            await pickup_points.search_points(self.pool, self.tenant_id, "台_門市"), [],
            "底線被當成萬用字元了：「台_門市」不該對到「台北門市」")
        # 正常的關鍵字仍然要找得到，否則上面三條可能只是因為搜尋整個壞掉。
        self.assertEqual(
            [p["slug"] for p in await pickup_points.search_points(
                self.pool, self.tenant_id, "台中")], ["b"])

    async def test_d_keyword_matches_either_the_name_or_the_address(self):
        """顧客問「台中有嗎」時，「台中」可能在店名裡也可能只在地址裡。"""
        await self._add(slug="by-name", name="台中旗艦店", address="某市某區某路 1 號")
        await self._add(slug="by-address", name="旗艦店", address="台中市西屯區某路 2 號")
        found = await pickup_points.search_points(self.pool, self.tenant_id, "台中")
        self.assertEqual({p["slug"] for p in found}, {"by-name", "by-address"})

        with self.assertRaises(pickup_points.PickupPointError):
            await pickup_points.search_points(self.pool, self.tenant_id, "   ")

    # ------------------------------------------------------------- 最近的點

    async def test_e_nearest_returns_the_closest_ones_in_order(self):
        """顧客傳位置訊息時要走的那條路。"""
        await self._add(slug="near", name="最近", latitude=25.01, longitude=121.0)
        await self._add(slug="mid", name="中等", latitude=25.05, longitude=121.0)
        await self._add(slug="far", name="最遠", latitude=25.30, longitude=121.0)
        # 沒有座標的點不參與排名，但仍然存在。
        await self._add(slug="unmapped", name="還沒補座標")
        # 停業的點不能出現在「可以去拿貨的地方」。
        await self._add(slug="closed", name="已停業", latitude=25.001, longitude=121.0,
                        is_active=False)

        nearest = await pickup_points.nearest_points(self.pool, self.tenant_id,
                                                     25.0, 121.0, limit=2)
        self.assertEqual([p["slug"] for p in nearest], ["near", "mid"])
        self.assertAlmostEqual(nearest[0]["distance_km"], DEGREE_KM * 0.01, places=3)

        listed = {p["slug"] for p in await pickup_points.list_points(
            self.pool, self.tenant_id)}
        self.assertIn("unmapped", listed, "沒有座標的據點仍然要列得出來")
        self.assertNotIn("closed", listed)

        # 回覆文字帶得出距離，而且只有一位小數（見 describe_point 的說明）。
        text = pickup_points.format_points(nearest, with_distance=True)
        self.assertIn("公里", text)
        self.assertIn("最近", text)

    # --------------------------------------------------- 座標在資料庫這一層

    async def test_f_the_database_refuses_half_and_impossible_coordinates(self):
        """程式那層會被改，CHECK 不會。"""
        import asyncpg

        async with self.pool.acquire() as conn:
            # 只填一半的座標：另一半會被當成 0，那個點離所有人都一樣遠。
            with self.assertRaises(asyncpg.exceptions.CheckViolationError) as caught:
                await conn.execute(
                    "INSERT INTO pickup_points(tenant_id,slug,name,address,latitude)"
                    " VALUES($1,'half','半個座標','某路 1 號',25.03)", self.tenant_id)
            self.assertIn("both_or_neither", str(caught.exception))

            # 經緯度寫反：緯度不可能是 121。
            with self.assertRaises(asyncpg.exceptions.CheckViolationError):
                await conn.execute(
                    "INSERT INTO pickup_points"
                    "(tenant_id,slug,name,address,latitude,longitude)"
                    " VALUES($1,'swap','寫反了','某路 1 號',121.56,25.03)", self.tenant_id)

    async def test_g_upsert_explains_a_half_coordinate_in_plain_words(self):
        """資料庫的錯誤訊息是英文的約束名稱；這一層答得出「多半是寫反了」。"""
        with self.assertRaises(pickup_points.PickupPointError) as caught:
            await self._add(slug="half", latitude=25.03)
        self.assertIn("都給", str(caught.exception))

        with self.assertRaises(pickup_points.PickupPointError) as caught:
            await self._add(slug="swap", latitude=121.5645, longitude=25.0339)
        self.assertIn("寫反", str(caught.exception))

        with self.assertRaises(pickup_points.PickupPointError):
            await self._add(slug="no-address", address="  ")

    # ------------------------------------------------------------- 營業時間

    async def test_h_hours_survive_the_round_trip_and_text_stays_the_source_of_display(self):
        """文字與結構化各司其職：文字給顧客看，結構化回答「現在有沒有開」。"""
        hours = {"weekdays": [1, 2, 3, 4, 5], "open": "09:00", "close": "18:00",
                 "breaks": [["12:00", "13:00"]], "respect_public_holidays": False}
        await self._add(slug="with-hours", name="有班表的門市",
                        hours_text="週一至週五 09:00-18:00（午休 12-13）", hours=hours)
        await self._add(slug="text-only", name="只有文字的門市",
                        hours_text="每日 11:00-21:00")

        rows = {p["slug"]: p for p in await pickup_points.list_points(
            self.pool, self.tenant_id)}

        tuesday_morning = datetime(2026, 9, 8, 10, 0, tzinfo=TAIPEI)
        self.assertTrue(pickup_points.is_open_now(rows["with-hours"], tuesday_morning))
        self.assertFalse(pickup_points.is_open_now(
            rows["with-hours"], datetime(2026, 9, 8, 12, 30, tzinfo=TAIPEI)))
        # 只有文字的據點：答不出來就說不知道，不從那句文字裡硬解析出班表。
        self.assertIsNone(pickup_points.is_open_now(rows["text-only"], tuesday_morning))

        # 顧客看到的永遠是人寫的那一句。
        self.assertIn("每日 11:00-21:00", pickup_points.describe_point(rows["text-only"]))

    async def test_i_upsert_updates_in_place_instead_of_duplicating(self):
        first = await self._add(slug="same", name="舊名字")
        second = await self._add(slug="same", name="新名字", phone="02-1111-2222")
        self.assertEqual(first, second, "同一個 slug 應該就地更新，不是再開一列")
        rows = await pickup_points.list_points(self.pool, self.tenant_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "新名字")

    async def test_j_set_active_only_touches_this_brand(self):
        await self._add(slug="shared", name="我家的")
        await self._add(tenant_id=self.other_tenant_id, slug="shared", name="隔壁的")
        self.assertTrue(await pickup_points.set_active(
            self.pool, self.tenant_id, "shared", False))
        async with self.pool.acquire() as conn:
            still_on = await conn.fetchval(
                "SELECT is_active FROM pickup_points WHERE tenant_id=$1 AND slug=$2",
                self.other_tenant_id, "shared")
        self.assertTrue(still_on, "停業自己的據點時把隔壁品牌的也一起停了")
        self.assertFalse(await pickup_points.set_active(
            self.pool, self.tenant_id, "no-such-point", False))

    async def test_k_get_point_does_not_cross_the_brand_wall(self):
        """同名 slug 在兩個品牌下是兩個據點，查自己的只能查到自己的。"""
        await self._add(slug="main", name="我家的據點", address="我家的地址")
        await self._add(tenant_id=self.other_tenant_id, slug="main",
                        name="隔壁的據點", address="隔壁的地址")
        found = await pickup_points.get_point(self.pool, self.tenant_id, "main")
        self.assertEqual(found["name"], "我家的據點")
        self.assertEqual(found["tenant_id"], self.tenant_id)
        self.assertIsNone(
            await pickup_points.get_point(self.pool, self.tenant_id, "no-such-point"))


# ================================================ 營業時間：兩欄只有一份輸入

class HoursSingleSourceTests(unittest.TestCase):
    """sql/038 明寫的那個代價：hours_text 與 hours 會漂移。

    後台（app/admin_catalog.py）收掉它的方式是**不給人漂移的機會**——
    表單只收一份班表，`hours_from_schedule` 組出 JSONB，`describe_hours`
    把同一份 JSONB 講成那句人看的話。這一組驗的就是「同源」這件事本身。
    這一組刻意不需要資料庫：這是後台那一頁最重要的保證。
    """

    def _schedule(self, **over):
        kwargs = dict(weekdays=[1, 2, 3, 4, 5], open_at="09:00", close_at="18:00")
        kwargs.update(over)
        return pickup_points.hours_from_schedule(**kwargs)

    def test_a_the_text_and_the_structure_come_from_the_same_input(self):
        hours = self._schedule(break_start="12:00", break_end="13:00")
        text = pickup_points.describe_hours(hours)
        self.assertIn("週一至週五", text)
        self.assertIn("09:00", text)
        self.assertIn("12:00", text)
        self.assertEqual(
            pickup_points.hours_drift({"hours_text": text, "hours": hours}), "",
            "同一份輸入產生的兩欄竟然被判定為漂移")

    def test_b_two_columns_that_disagree_are_called_out(self):
        """漂移不會自動被修好，但一定要被講出來。

        安靜地幫人選一邊，等於替一個沒有人核可過的營業時間背書。
        """
        hours = self._schedule(open_at="10:00", close_at="19:00")
        warning = pickup_points.hours_drift(
            {"hours_text": "每天 08:00-22:00", "hours": hours})
        self.assertTrue(warning, "兩欄講的不是同一件事，卻沒有任何警告")
        self.assertIn("每天 08:00-22:00", warning, "警告要講出顧客看到的是哪一句")
        self.assertIn("10:00", warning, "警告要講出「現在有沒有開」是照哪一份算的")

    def test_c_text_only_is_a_legal_state_not_a_drift(self):
        """只填文字是設計裡合法的填法，這時 is_open_now 回「不知道」。"""
        point = {"hours_text": "每週三公休，其餘 10:00-20:00", "hours": None}
        self.assertEqual(pickup_points.hours_drift(point), "")
        self.assertIsNone(pickup_points.is_open_now(point))

    def test_d_a_broken_schedule_is_refused_instead_of_falling_back(self):
        """service_hours 對讀不懂的欄位是退回預設值（週一至五 09–18）。

        那對客服班表是對的（總比整條流程掛掉好），對門市是災難——
        一份亂填的班表會讓我們回答顧客「現在有開」而他撲了個空。
        所以這裡必須**退件**，不能沿用那個寬容。
        """
        for bad in ({"open_at": "18:00", "close_at": "09:00"},
                    {"open_at": "9點", "close_at": "18:00"},
                    {"open_at": "09:00", "close_at": "25:00"},
                    {"weekdays": []},
                    {"weekdays": [0]},
                    {"weekdays": [8]},
                    {"weekdays": ["星期一"]},
                    {"break_start": "08:00", "break_end": "09:30"}):
            with self.assertRaises(pickup_points.PickupPointError, msg=f"{bad} 竟然過了"):
                self._schedule(**bad)

    def test_e_the_form_fields_survive_a_round_trip(self):
        """拆回表單的那幾格，要能原樣組回同一份班表。

        `schedule_fields` 與 `hours_from_schedule` 是一拆一組的一對；
        對不起來的話，編輯一次據點就會把班表改掉，而畫面上看不出來。
        """
        hours = self._schedule(weekdays=[1, 3, 5], open_at="10:30",
                               close_at="19:30", break_start="14:00",
                               break_end="15:00")
        fields = pickup_points.schedule_fields(hours)
        again = pickup_points.hours_from_schedule(
            weekdays=fields["weekdays"], open_at=fields["open"],
            close_at=fields["close"], break_start=fields["break_start"],
            break_end=fields["break_end"])
        self.assertEqual(again, hours)

    def test_f_an_empty_schedule_offers_a_usable_default(self):
        """沒有班表時給預設值而不是空白：空白的表單會讓人直接跳去純文字，
        於是「現在有沒有開」永遠答不出來——而那正是這兩欄存在的理由。"""
        fields = pickup_points.schedule_fields(None)
        self.assertEqual(fields["weekdays"], [1, 2, 3, 4, 5])
        self.assertEqual(fields["open"], "09:00")
        self.assertEqual(fields["break_start"], "")

    def test_g_a_json_string_from_the_driver_is_still_understood(self):
        """asyncpg 沒註冊 jsonb codec 時讀回來的是字串（同 is_open_now 的處理）。"""
        hours = self._schedule()
        self.assertEqual(pickup_points.describe_hours(json.dumps(hours)),
                         pickup_points.describe_hours(hours))
        self.assertEqual(pickup_points.describe_hours("這不是 JSON"), "")

    def test_h_the_description_is_the_one_the_customer_already_knows(self):
        """那句話走 service_hours.describe()，不自己排版。

        看 AST 不看字串：模組說明裡也提到了 describe。
        """
        called = {node.func.attr for node in ast.walk(TREE)
                  if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
        self.assertIn("resolve_service_hours", called)


# ============================================== 位置訊息真的走得到這個模組

class _Conn:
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


def _a_point(**over) -> dict:
    base = {"id": 1, "tenant_id": 1, "slug": "taichung", "name": "台中旗艦店",
            "address": "台中市西屯區文心路一段 1 號", "phone": "04-1234-5678",
            "hours_text": "週一至週五 09:00–18:00", "hours": None,
            "latitude": 24.15, "longitude": 120.65, "note": None,
            "sort_order": 100, "is_active": True}
    base.update(over)
    return base


class LocationWiringTests(unittest.IsolatedAsyncioTestCase):
    """顧客傳一個位置訊息過來時，這個模組真的會被呼叫到。

    在這一刀之前，位置訊息掉在 `app/channels/line_channel.py` 的「非文字」
    分支裡，只拿得到一句「目前只能穩定處理文字」——對一個已經把自己位置
    交出來的人，那等於白問。而 `nearest_points` 早就做好了、測試也綠。
    """

    def _app(self, rows):
        conn = _Conn(rows)
        app = SimpleNamespace(state=SimpleNamespace(pool=_Pool(conn)))
        return app, conn

    def _event(self, latitude=24.16, longitude=120.66):
        return {"type": "message", "replyToken": "rt-1",
                "message": {"type": "location", "latitude": latitude,
                            "longitude": longitude}}

    async def _run(self, rows, event):
        app, conn = self._app(rows)
        sent = []

        async def fake_reply(token, text, access_token, options=None):
            sent.append((token, text, options))

        with mock.patch.object(line_channel, "reply", fake_reply):
            await line_channel._reply_nearest_points(
                app, event, Tenant(id=1, slug="alpha", name="甲品牌"), "token")
        return sent, conn

    async def test_a_a_location_gets_the_nearest_points_back(self):
        sent, conn = await self._run(
            [_a_point(slug="near", name="很近的點", latitude=24.16, longitude=120.66),
             _a_point(slug="far", name="很遠的點", latitude=25.03, longitude=121.56)],
            self._event())
        self.assertEqual(len(sent), 1, "位置訊息沒有得到任何回覆")
        _token, text, _options = sent[0]
        self.assertIn("很近的點", text)
        self.assertLess(text.index("很近的點"), text.index("很遠的點"),
                        "最近的那個沒有排在最前面")
        self.assertIn("公里", text, "沒有告訴顧客有多遠")
        self.assertIn("直線", text,
                      "沒有講明這是直線距離——顧客會拿它當成走路的時間")
        self.assertTrue(conn.calls, "回覆組出來了卻沒有查過資料庫")
        # 比對的是 WHERE 裡那個等值條件，不是「SQL 裡有沒有 tenant_id 這幾個字」——
        # `_COLUMNS` 的 SELECT 清單本來就含 tenant_id，光找那幾個字的話，
        # 把 WHERE 的品牌條件整條拿掉，這個斷言照樣是綠的（2026-09-05 突變驗證實測）。
        self.assertTrue(all("tenant_id = $1" in sql for sql, _ in conn.calls),
                        f"查據點的 SQL 沒有在 WHERE 帶品牌條件：{conn.calls}")

    async def test_b_a_broken_coordinate_says_so_instead_of_guessing(self):
        """壞座標不能靜靜當成 (0, 0)：那會回一組「離幾內亞灣最近」的據點，
        而那個答案看起來跟正確答案一樣理直氣壯。"""
        sent, conn = await self._run([_a_point()], self._event(latitude=999))
        self.assertEqual(len(sent), 1)
        _token, text, _options = sent[0]
        self.assertNotIn("台中旗艦店", text, "壞座標竟然還是回了一組據點")
        self.assertIn("地區", text, "沒有告訴顧客接下來可以怎麼做")

    async def test_c_a_brand_with_no_points_says_something_rather_than_nothing(self):
        """空字串送出去是一則空白訊息，顧客只會以為系統壞了（而且還花掉額度）。"""
        sent, _conn = await self._run([], self._event())
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0][1].strip(), "回了一則空白訊息")

    async def test_d_no_reply_token_means_no_reply_attempt(self):
        event = self._event()
        event.pop("replyToken")
        sent, conn = await self._run([_a_point()], event)
        self.assertEqual(sent, [])
        self.assertEqual(conn.calls, [], "沒有回覆對象卻還是查了一次資料庫")

    def test_e_the_webhook_really_routes_location_messages_here(self):
        """webhook 裡真的有那個分支，而且它叫的是 `_reply_nearest_points`。

        看 AST 不看字串：檔案裡的說明段落也提到了這個名字。
        """
        source = (ROOT / "app" / "channels" / "line_channel.py").read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "line_webhook":
                called = {call.func.id for call in ast.walk(node)
                          if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)}
                self.assertIn("_reply_nearest_points", called,
                              "位置訊息又掉回「只能處理文字」那個分支了")
                return
        self.fail("line_channel 裡找不到 line_webhook，這份測試的前提已經不成立")

    def test_f_the_pickup_wiring_reuses_the_existing_menu_detection(self):
        """問答那一側接的是 line_menu 既有的意圖代碼，不是另寫一套比對。"""
        for question in ("購買地點", "要去哪裡買", "哪裡可以買"):
            self.assertIn(line_menu.detect(question),
                          line_channel.PICKUP_MENU_KINDS,
                          f"「{question}」沒有被接到據點清單")
        for kind in line_channel.PICKUP_MENU_KINDS:
            self.assertIn(kind, line_menu.REPLIES,
                          f"{kind} 不是 line_menu 認得的意圖")

    async def test_g_asking_where_to_buy_lists_the_real_points(self):
        app, conn = self._app([_a_point(name="台中旗艦店")])
        messages = await line_channel._catalog_messages(
            app, Tenant(id=1, slug="alpha", name="甲品牌"), "purchase_location",
            "先講一句話", ["聯絡客服人員"])
        self.assertIsNotNone(messages, "有據點卻沒有列出來")
        self.assertEqual(len(messages), 2)
        self.assertIn("台中旗艦店", messages[1]["text"])
        self.assertIn("台中市西屯區", messages[1]["text"])
        self.assertIn("quickReply", messages[1])
        self.assertTrue(conn.calls)

    async def test_h_no_points_falls_back_to_the_old_text(self):
        app, _conn = self._app([])
        self.assertIsNone(await line_channel._catalog_messages(
            app, Tenant(id=1, slug="alpha", name="甲品牌"), "purchase_location",
            "先講一句話", []))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
