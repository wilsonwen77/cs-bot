"""短網址點擊歸戶的真資料庫測試：重點不是「認得出人」，是「認錯人的時候會怎樣」。

認得出人只有一種對的樣子，很容易寫綠。真正值錢的是另外兩件事：

    偽造的識別碼**不會**被相信——因為「點過這檔活動的人」是分眾條件，
    它決定下一則訊息發給誰。算錯一筆的後果不是報表數字難看，
    是一個從沒表達過興趣的人開始收到行銷訊息，而我們手上唯一的依據
    是一筆偽造的點擊。

    識別碼壞掉時顧客**照樣**看得到目的地——025 那一刀在 record_click 的
    docstring 裡就把這條寫死了：統計失敗是我們的損失，點了沒反應是顧客的損失。
    歸戶只是統計的一部分，沒有資格改寫那個結論。

所以底下的 deny 面故意寫得比 allow 面多，而且每一條偽造測試都同時斷言
兩件事：沒有算到別人頭上（member_id 是 NULL），而且還是 302 轉出去了。
只斷言其中一件的話，把驗證改成「一律拒絕」或「一律相信」都會有一半是綠的。

為什麼要真 DB：鹽存在資料庫、驗證讀的是那一列的鹽，而「一連結一把鹽」
正是跨連結盜用擋得下來的唯一原因。用假物件測等於測我自己寫的假物件。
"""
import pathlib
import sys
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import members, short_links  # noqa: E402
from app.channels import link_channel  # noqa: E402


class ClickAttributionTests(IsolatedSchemaTestCase):
    WHAT = "短網址點擊歸戶（帶簽章的識別碼，偽造不了）"
    PREFIX = "clickattr"
    EXTRA_MIGRATIONS = ("025-short-links.sql", "032-click-attribution.sql")

    TARGET = "https://brand.example/promo?id=7"
    BASE = "https://links.example"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.tenant_id = await self._brand()
        self.code = await short_links.create(self.pool, self.tenant_id, self.TARGET)
        self.member_id = await self._member()
        self.other_member_id = await self._member()

    # ------------------------------------------------------------ 造資料
    async def _brand(self) -> int:
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"attr-{stamp}", f"歸戶測試服務 {stamp}")
            return await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"attr-{stamp}", f"歸戶測試品牌 {stamp}", sid)

    async def _member(self) -> int:
        member_id = await members.ensure_member(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")
        self.assertIsNotNone(member_id, "會員沒建起來，後面的斷言全是假的")
        return member_id

    def _request(self):
        """假的 Request：只給端點真正會用到的東西。

        query_params 裡刻意塞一個假身分——這一刀把識別碼放進路徑，
        正是為了讓端點永遠不必讀請求參數。它哪天開始讀，這裡就會出事。
        """
        return SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(pool=self.pool)),
            headers={"user-agent": "pytest-agent", "referer": None},
            query_params={"m": "999999", "member_id": "999999"},
        )

    async def _personal(self, member_id: int | None = None, code: str | None = None) -> str:
        return await short_links.personal_url(
            self.pool, code or self.code, member_id or self.member_id,
            base_url=self.BASE)

    def _segment(self, url: str) -> str:
        """把完整網址切回端點真正收到的那一段路徑。"""
        head, _, segment = url.partition("/r/")
        self.assertEqual(head, self.BASE, f"短網址的前半段不對：{url}")
        self.assertTrue(segment, f"短網址沒有路徑片段：{url}")
        return segment

    async def _follow(self, segment: str):
        return await link_channel.follow_short_link(segment, self._request())

    async def _clicked_by(self, code: str | None = None) -> list:
        """這條連結被誰點過，依時間排序。認不出人的那些是 None。"""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT c.member_id FROM short_link_clicks c"
                "  JOIN short_links l ON l.id = c.link_id"
                " WHERE l.code = $1 ORDER BY c.id", code or self.code)
        return [row["member_id"] for row in rows]

    async def _salt(self, code: str) -> str:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT click_salt FROM short_links WHERE code = $1", code)

    def _assert_went_through(self, response):
        """轉址成功——每一條偽造測試都要順帶驗這件事。

        少了這半邊，把驗證改成「一律拒絕」也會是綠的，
        而那個版本會讓所有被偽造過網址的顧客看到 404。
        """
        self.assertEqual(response.status_code, 302,
                         "識別碼的問題不該讓顧客看不到目的地")
        self.assertEqual(response.headers["location"], self.TARGET)

    # ------------------------------------------------------------- allow
    async def test_a_personal_link_names_the_person_who_clicked(self):
        """整條路走一遍：發送端組網址 → 顧客點 → 這一筆記在他頭上。"""
        response = await self._follow(self._segment(await self._personal()))
        self._assert_went_through(response)
        self.assertEqual(await self._clicked_by(), [self.member_id])

        async with self.pool.acquire() as conn:
            link_id = await conn.fetchval(
                "SELECT id FROM short_links WHERE code=$1", self.code)
        result = await short_links.stats(self.pool, link_id, tenant_id=self.tenant_id)
        self.assertEqual(result["clicks"], 1)
        self.assertEqual(result["members"], 1,
                         "識別碼有認出人的話，不重複會員數就不會是 0")

    async def test_a_plain_short_link_still_works_and_stays_anonymous(self):
        """舊網址（沒有識別碼）在這一刀之後必須完全照舊。

        這些網址已經印在 DM、海報、上一檔活動的訊息裡，收不回來了。
        """
        response = await self._follow(self.code)
        self._assert_went_through(response)
        self.assertEqual(await self._clicked_by(), [None])

    async def test_personal_url_falls_back_to_the_plain_link_with_nobody_to_name(self):
        """認不出人不是發送失敗。回 None 會讓該發的訊息發不出去。"""
        for nobody in (None, 0):
            with self.subTest(nobody=nobody):
                url = await short_links.personal_url(
                    self.pool, self.code, nobody, base_url=self.BASE)
                self.assertEqual(url, f"{self.BASE}/r/{self.code}")

    async def test_an_unknown_code_still_gets_a_sendable_url(self):
        """短碼查不到時發一條不帶識別碼的網址，而不是讓整批發送炸掉。"""
        url = await short_links.personal_url(
            self.pool, "ZZZZZZZ", self.member_id, base_url=self.BASE)
        self.assertEqual(url, f"{self.BASE}/r/ZZZZZZZ")

    async def test_two_people_get_different_identifiers_on_the_same_link(self):
        mine = await self._personal(self.member_id)
        theirs = await self._personal(self.other_member_id)
        self.assertNotEqual(mine, theirs)
        self.assertEqual(await self._clicked_by(), [])
        self._assert_went_through(await self._follow(self._segment(theirs)))
        self.assertEqual(await self._clicked_by(), [self.other_member_id])

    async def test_the_public_base_url_setting_is_what_gets_sent(self):
        """沒有明講 base_url 時走設定值——發出去的網址必須是對外那一個。"""
        with patch.object(short_links.settings, "public_base_url", "https://ut.example/"):
            url = await short_links.personal_url(self.pool, self.code, self.member_id)
        self.assertTrue(url.startswith(f"https://ut.example/r/{self.code}~"), url)

    # -------------------------------------------------------------- deny
    async def test_wearing_someone_elses_id_is_not_believed(self):
        """把識別碼裡的會員 id 換成別人，簽章不動。

        這是整個檔案最重要的一條：能改得動就等於能決定「誰算點過這檔活動」，
        而那正是下一則行銷訊息的發送名單。
        """
        code, _, signature = self._segment(await self._personal()).split("~")
        response = await self._follow(f"{code}~{self.other_member_id}~{signature}")
        self._assert_went_through(response)
        self.assertEqual(await self._clicked_by(), [None],
                         "偽造的識別碼被相信了——點擊算到了別人頭上")

    async def test_a_tampered_signature_is_not_believed(self):
        """簽章改一個字元就該作廢。"""
        segment = self._segment(await self._personal())
        broken = segment[:-1] + ("A" if segment[-1] != "A" else "B")
        self._assert_went_through(await self._follow(broken))
        self.assertEqual(await self._clicked_by(), [None])

    async def test_an_identifier_minted_for_another_link_does_not_work_here(self):
        """A 連結的識別碼貼到 B 連結上就該失效。

        擋得下來的唯一原因是鹽一條連結一把（外加簽章訊息裡帶了短碼）。
        改成一把全站金鑰的話，這一條會立刻紅——那正是它存在的用途。
        """
        other_code = await short_links.create(self.pool, self.tenant_id, self.TARGET)
        stolen = self._segment(await self._personal(code=other_code))
        _, claimed, signature = stolen.split("~")

        self._assert_went_through(await self._follow(f"{self.code}~{claimed}~{signature}"))
        self.assertEqual(await self._clicked_by(), [None],
                         "別條連結的識別碼在這裡被接受了")
        self.assertEqual(await self._clicked_by(other_code), [],
                         "點的是這條連結，不該記到那條上")

    async def test_a_signature_from_a_stale_salt_is_not_believed(self):
        """鹽換掉之後，舊識別碼當場作廢——這是「輪替」這件事的定義。"""
        segment = self._segment(await self._personal())
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE short_links SET click_salt='replaced' WHERE code=$1", self.code)
        self._assert_went_through(await self._follow(segment))
        self.assertEqual(await self._clicked_by(), [None])

    async def test_malformed_identifiers_never_cost_the_customer_the_page(self):
        """各種壞掉的形狀：一律當匿名點擊，一律照樣轉址。

        全形數字那一條不是湊數：`str.isdigit()` 認得「１２３」而 `int()` 照吃，
        少了 ASCII 檢查的話，同一個人就有兩種寫法，而其中一種繞得過去。
        """
        salt = await self._salt(self.code)
        forms = {
            "只有分隔字元": f"{self.code}~~",
            "少一段": f"{self.code}~{self.member_id}",
            "多一段": f"{self.code}~{self.member_id}~x~y",
            "會員 id 不是數字": f"{self.code}~abc~{short_links._sign(salt, self.code, 1)}",
            "全形數字": f"{self.code}~１２３~{short_links._sign(salt, self.code, 123)}",
            "負數": f"{self.code}~-1~{short_links._sign(salt, self.code, -1)}",
            "超長會員 id": f"{self.code}~{'9' * 40}~sig",
            "空簽章": f"{self.code}~{self.member_id}~",
        }
        for label, segment in forms.items():
            with self.subTest(form=label):
                async with self.pool.acquire() as conn:
                    await conn.execute(
                        "DELETE FROM short_link_clicks c USING short_links l"
                        " WHERE c.link_id = l.id AND l.code = $1", self.code)
                self._assert_went_through(await self._follow(segment))
                self.assertEqual(await self._clicked_by(), [None],
                                 f"{label}：壞掉的識別碼被當成某個人了")

    async def test_an_over_long_path_never_reaches_the_database(self):
        """長度先擋。識別碼放寬了上限，不是取消了上限。"""
        response = await self._follow(f"{self.code}~{'9' * 500}~x")
        self.assertEqual(response.status_code, 404)

    # -------------------------------------------------------- 相依與退化
    async def test_every_link_gets_its_own_salt(self):
        """共用鹽等於沒有分連結——跨連結盜用會全部通過。"""
        codes = [self.code]
        codes += [await short_links.create(self.pool, self.tenant_id, self.TARGET)
                  for _ in range(3)]
        salts = {await self._salt(code) for code in codes}
        self.assertEqual(len(salts), len(codes), "有連結共用了同一把鹽")
        for salt in salts:
            self.assertGreaterEqual(len(salt or ""), 32, "鹽太短，猜得出來就沒有意義")

    async def test_a_deleted_member_degrades_to_an_anonymous_click(self):
        """人被刪了（個資刪除請求），他手上那條連結還在世界上而且還會被點。

        識別碼驗得過但外鍵指向一個不存在的人。這一筆必須退化成匿名點擊，
        而不是整列寫不進去——那會連「這條連結被點了一次」都一起丟掉。
        這個風險是這一刀帶進來的：在這之前 member_id 永遠是 NULL。
        """
        segment = self._segment(await self._personal())
        async with self.pool.acquire() as conn:
            await conn.execute("DELETE FROM members WHERE id=$1", self.member_id)
        self._assert_went_through(await self._follow(segment))
        self.assertEqual(await self._clicked_by(), [None],
                         "點擊整筆掉了——連『被點過一次』都沒留下來")

    async def test_a_url_with_nowhere_to_point_is_refused_at_send_time(self):
        """沒設對外網址時組出來的是相對路徑，貼進 LINE 是一條點不開的連結。

        這種錯要在按下發送前吵，不能等顧客點了才發現（同 create() 的取捨）。
        """
        with self.assertRaises(short_links.ShortLinkError):
            await short_links.personal_url(self.pool, self.code, self.member_id,
                                           base_url="")
        with self.assertRaises(short_links.ShortLinkError):
            await short_links.personal_url(self.pool, "", self.member_id,
                                           base_url=self.BASE)

    # ------------------------------------------------------------ 原始碼
    def test_the_signature_is_compared_in_constant_time(self):
        """`==` 會在第一個不同的字元就回來，那個時間差可以把簽章磨出來。

        這一條看的是原始碼，因為時間差在測試裡量不穩——量得到的時候
        它早就是個 flaky test 了，而量不到不代表它不存在。
        """
        source = (ROOT / "app" / "short_links.py").read_text(encoding="utf-8")
        self.assertIn("hmac.compare_digest(", source,
                      "簽章比對沒有用 compare_digest，時間差會洩漏簽章")

    def test_the_redirect_endpoint_still_reads_no_request_parameters(self):
        """識別碼走路徑而不是 query，為的就是不要碰這條線。

        `tests/test_short_links.py` 已經有一條同樣意思的測試；這裡再放一條，
        是因為「把識別碼改成 ?m= 會方便一點」是這一刀之後最自然的下一個念頭，
        而那個念頭同時就是 open redirect 的第一步。
        """
        source = (ROOT / "app" / "channels" / "link_channel.py").read_text(encoding="utf-8")
        for forbidden in ("query_params", "request.query", "request.url"):
            self.assertNotIn(forbidden, source,
                             f"轉址端點開始讀請求了：{forbidden}")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
