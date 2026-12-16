"""短網址與點擊追蹤的真資料庫測試。

為什麼要真 DB：這一刀的價值幾乎全在 SQL 語義——過期的連結有沒有真的
查不到、停用的有沒有真的關掉、不重複會員數算的是不是同一群人。
這些用假物件測等於測我自己寫的假物件。

deny 面是重點，而且比分眾那一刀更硬：短網址是**對不特定公眾開放**的端點，
它會把真人送去別的網站。轉址目標一旦能被請求參數影響，我們的網域就成了
釣魚工具（open redirect），而且是印在 DM 與海報上收不回來的那種。
"""
import pathlib
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import members, short_links  # noqa: E402
from app.channels import link_channel  # noqa: E402


class _ExplodingPool:
    """連 acquire 都拿不到連線的池子——模擬資料庫掛掉。"""

    def acquire(self):
        raise RuntimeError("資料庫連線池爆了")


class _DiesAfterFirstUse:
    """第一次 acquire 給真連線，之後一律爆炸。

    用來製造「解析成功、但記點擊時資料庫掛了」這個關鍵情境：
    顧客該不該看到目的地？該。這個替身就是為了證明這件事。
    """

    def __init__(self, real):
        self._real = real
        self.uses = 0

    def acquire(self):
        self.uses += 1
        if self.uses == 1:
            return self._real.acquire()
        raise RuntimeError("資料庫連線池爆了")


class ShortLinkTests(IsolatedSchemaTestCase):
    WHAT = "短網址與點擊追蹤"
    PREFIX = "shortlinks"
    EXTRA_MIGRATIONS = ("025-short-links.sql",)

    TARGET = "https://brand.example/promo?id=7"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.brand_a = await self._brand("a")
        self.brand_b = await self._brand("b")

    async def _brand(self, tag: str) -> int:
        stamp = f"{tag}-{uuid.uuid4().hex[:8]}"
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"link-{stamp}", f"短網址測試服務 {stamp}")
            return await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"link-{stamp}", f"短網址測試品牌 {stamp}", sid)

    async def _link_id(self, code: str) -> int:
        async with self.pool.acquire() as conn:
            return await conn.fetchval("SELECT id FROM short_links WHERE code=$1", code)

    def _request(self, pool=None):
        """假的 Request：只給端點真正會用到的東西。

        query_params 刻意塞一個惡意目標——端點若哪天開始讀它，
        下面的 open redirect 測試就會紅。
        """
        return SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(pool=pool or self.pool)),
            headers={"user-agent": "pytest-agent", "referer": "https://example.org/post"},
            query_params={"url": "https://phishing.example/steal",
                          "target": "https://phishing.example/steal"},
        )

    # ------------------------------------------------------------ allow
    async def test_creating_a_link_gives_back_a_code_that_resolves(self):
        code = await short_links.create(self.pool, self.brand_a, self.TARGET,
                                        campaign="autumn", created_by="wilson")
        self.assertEqual(len(code), short_links.CODE_LENGTH)
        self.assertEqual(await short_links.resolve(self.pool, code), self.TARGET)

    async def test_clicks_and_stats_count_people_not_just_hits(self):
        """同一個人點三次是「一位會員、三次點擊」，不是三個人。

        這個數字會被拿去算轉換率，算成三個人會讓分母憑空變大。
        """
        code = await short_links.create(self.pool, self.brand_a, self.TARGET)
        member_id = await members.ensure_member(
            self.pool, tenant_id=self.brand_a, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")
        self.assertTrue(await short_links.record_click(self.pool, code, member_id))
        self.assertTrue(await short_links.record_click(self.pool, code, member_id))
        # 認不出人的匿名點擊：算次數，不算人頭。
        self.assertTrue(await short_links.record_click(
            self.pool, code, user_agent="curl/8", referer=None))

        result = await short_links.stats(self.pool, await self._link_id(code),
                                         tenant_id=self.brand_a)
        self.assertEqual(result["clicks"], 3)
        self.assertEqual(result["members"], 1)
        self.assertIsNotNone(result["last_click_at"])

    async def test_a_link_nobody_clicked_reports_zero_not_nothing(self):
        """「還沒有人點」與「查無此連結」是兩件事，後台要分得出來。"""
        code = await short_links.create(self.pool, self.brand_a, self.TARGET)
        result = await short_links.stats(self.pool, await self._link_id(code),
                                         tenant_id=self.brand_a)
        self.assertEqual(result["clicks"], 0)
        self.assertIsNone(result["last_click_at"])

    async def test_the_endpoint_redirects_and_records(self):
        code = await short_links.create(self.pool, self.brand_a, self.TARGET)
        response = await link_channel.follow_short_link(code, self._request())
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], self.TARGET)
        result = await short_links.stats(self.pool, await self._link_id(code),
                                         tenant_id=self.brand_a)
        self.assertEqual(result["clicks"], 1)

    # ------------------------------------------------------------- deny
    async def test_http_targets_are_refused(self):
        """http 連結在 LINE 裡會安靜失效——顧客只看到點了沒反應。"""
        with self.assertRaises(short_links.ShortLinkError):
            await short_links.create(self.pool, self.brand_a, "http://brand.example/promo")

    async def test_targets_that_are_not_urls_at_all_are_refused(self):
        for bad in ("", "   ", "brand.example/promo", "javascript:alert(1)",
                    "//brand.example/promo"):
            with self.subTest(bad=bad):
                with self.assertRaises(short_links.ShortLinkError):
                    await short_links.create(self.pool, self.brand_a, bad)

    async def test_targets_with_a_newline_are_refused(self):
        """換行會被塞進 Location 標頭，等於讓建立者多寫一組回應標頭。"""
        with self.assertRaises(short_links.ShortLinkError):
            await short_links.create(
                self.pool, self.brand_a,
                "https://brand.example/a\r\nSet-Cookie: admin=1")

    async def test_a_link_without_a_brand_is_refused(self):
        with self.assertRaises(short_links.ShortLinkError):
            await short_links.create(self.pool, 0, self.TARGET)

    async def test_an_expired_link_stops_resolving(self):
        code = await short_links.create(self.pool, self.brand_a, self.TARGET)
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE short_links SET expires_at=$2 WHERE code=$1",
                code, datetime.now(timezone.utc) - timedelta(hours=1))
        self.assertIsNone(await short_links.resolve(self.pool, code))

    async def test_a_link_expiring_later_still_resolves(self):
        """過期判斷寫錯方向的話，這條會跟上一條同時綠——所以兩條都要。"""
        code = await short_links.create(
            self.pool, self.brand_a, self.TARGET,
            expires_at=datetime.now(timezone.utc) + timedelta(days=1))
        self.assertEqual(await short_links.resolve(self.pool, code), self.TARGET)

    async def test_a_deactivated_link_stops_resolving(self):
        code = await short_links.create(self.pool, self.brand_a, self.TARGET)
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE short_links SET is_active=FALSE WHERE code=$1", code)
        self.assertIsNone(await short_links.resolve(self.pool, code))

    async def test_an_unknown_code_resolves_to_nothing(self):
        self.assertIsNone(await short_links.resolve(self.pool, "ZZZZZZZ"))
        self.assertIsNone(await short_links.resolve(self.pool, ""))

    async def test_stats_never_cross_brands(self):
        """link_id 是流水號，猜得到；沒有品牌牆就等於公開別家的活動成效。"""
        code = await short_links.create(self.pool, self.brand_a, self.TARGET)
        link_id = await self._link_id(code)
        self.assertIsNotNone(await short_links.stats(self.pool, link_id,
                                                     tenant_id=self.brand_a))
        self.assertIsNone(await short_links.stats(self.pool, link_id,
                                                  tenant_id=self.brand_b))

    async def test_an_unknown_link_id_has_no_stats(self):
        self.assertIsNone(await short_links.stats(self.pool, 987654321,
                                                  tenant_id=self.brand_a))

    # ------------------------------------------------- open redirect 防護
    async def test_the_redirect_ignores_any_target_in_the_request(self):
        """假 Request 身上帶著 ?url=釣魚網站；目的地必須還是資料庫裡那一個。

        這是整個檔案裡最重要的一條：一旦請求能決定去哪，我們的網域就成了
        釣魚連結——長得像我們、點下去卻不是我們。
        """
        code = await short_links.create(self.pool, self.brand_a, self.TARGET)
        response = await link_channel.follow_short_link(code, self._request())
        self.assertEqual(response.headers["location"], self.TARGET)
        self.assertNotIn("phishing", response.headers["location"])

    def test_the_redirect_endpoint_never_reads_the_request_for_a_target(self):
        """原始碼層面再確認一次：端點根本沒有讀請求參數的能力。

        上一條測的是現在的行為；這一條擋的是「有人之後好心加一個
        ?next= 支援」——那種修改看起來很無害，實際上就是 open redirect。
        """
        source = (ROOT / "app" / "channels" / "link_channel.py").read_text(encoding="utf-8")
        for forbidden in ("query_params", "request.query", "request.url",
                          "url=", "next=", "redirect_uri"):
            self.assertNotIn(
                forbidden, source,
                f"轉址端點出現可疑的請求來源：{forbidden}——目的地只能來自資料庫。")
        self.assertIn("RedirectResponse(target", source,
                      "轉址目標必須是 resolve() 回來的那個變數。")

    async def test_an_over_long_code_is_refused_without_touching_the_database(self):
        response = await link_channel.follow_short_link("Z" * 200, self._request(_ExplodingPool()))
        self.assertEqual(response.status_code, 404)

    # ----------------------------------------- 記點擊不能擋住顧客
    async def test_recording_a_click_never_raises(self):
        """契約：這個函式永遠不拋。轉址端點就是靠這條契約才敢直接呼叫它。"""
        self.assertFalse(await short_links.record_click(_ExplodingPool(), "AbC2xyz"))

    async def test_a_broken_click_recorder_still_sends_the_customer_through(self):
        code = await short_links.create(self.pool, self.brand_a, self.TARGET)
        pool = _DiesAfterFirstUse(self.pool)   # 解析拿得到連線，記點擊時炸掉
        response = await link_channel.follow_short_link(code, self._request(pool))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], self.TARGET)
        self.assertEqual(pool.uses, 2, "第二次 acquire 沒發生，等於沒真的試著記點擊")

    async def test_recording_a_click_on_an_unknown_code_is_not_an_error(self):
        self.assertFalse(await short_links.record_click(self.pool, "ZZZZZZZ"))

    # ------------------------------------------------------ 對顧客講人話
    async def test_a_dead_link_gets_a_human_page_not_a_json_error(self):
        """點連結的是真人，不是前端程式。JSON 錯誤對他毫無意義。"""
        response = await link_channel.follow_short_link("ZZZZZZZ", self._request())
        self.assertEqual(response.status_code, 404)
        self.assertTrue(response.media_type.startswith("text/html"))
        body = response.body.decode("utf-8")
        self.assertNotIn("detail", body)
        self.assertIn("連結", body)

    # --------------------------------------------------------- 短碼本身
    def test_short_codes_avoid_confusable_characters(self):
        """短碼會被印在紙上讓人照著打；0/O 與 1/l/I 打錯會落到別人的短碼上。"""
        for bad in "0O1lI":
            self.assertNotIn(bad, short_links._ALPHABET,
                             f"短碼字元集含易混淆字元：{bad}")
        codes = {short_links._new_code() for _ in range(200)}
        self.assertEqual(len(codes), 200, "短碼重複了，亂數來源有問題")
        for code in codes:
            self.assertTrue(set(code) <= set(short_links._ALPHABET))

    async def test_two_links_never_share_a_code(self):
        codes = {await short_links.create(self.pool, self.brand_a, self.TARGET)
                 for _ in range(10)}
        self.assertEqual(len(codes), 10)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
