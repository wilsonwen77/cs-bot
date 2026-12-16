"""短網址點擊有沒有真的進到會員時間軸：真資料庫、真端點。

## 為什麼要有這一檔

`app/member_activity.record_link_click` 從寫好的那天起就沒有任何呼叫端。
它自己的單元測試（tests/test_member_activity.py）全綠，證明的是「這個函式
會寫出正確的一筆」——但沒有人呼叫它，所以實際產生量是 0。

而 link_click 這個事件型別有三個消費端：

    journeys.INBOUND_EVENTS   把它算成「他有來互動」
    segments 的 did_event     「點過這檔活動的人」這個分眾條件
    後台會員頁的時間軸        標籤「點了連結」

三個讀的、零個寫的。症狀不是報錯，是**喚回旅程去敲一個上週才點過連結的人**，
而那封訊息在顧客眼裡就是「我們根本沒在看」。

## 為什麼一定要打端點，而不是直接呼叫函式

直接呼叫 `record_link_click` 只證明函式對——那正是原本就已經全綠的事。
這裡要證明的是「顧客點下去之後那一筆真的會出現」，所以走的是
`link_channel.follow_short_link()` 本人。這個專案已經被上過一次課：
路由存在、清單看起來正常，實際打下去回 422。端點存在不等於端點能用。
"""
import pathlib
import sys
import uuid
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import members, short_links  # noqa: E402
from app.channels import link_channel  # noqa: E402


class LinkClickReachesTheTimelineTests(IsolatedSchemaTestCase):
    WHAT = "短網址點擊接線（顧客點下去之後，時間軸上有沒有那一筆）"
    PREFIX = "linkwire"
    EXTRA_MIGRATIONS = ("025-short-links.sql", "032-click-attribution.sql")

    TARGET = "https://brand.example/promo?id=7"
    BASE = "https://links.example"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.tenant_id = await self._brand()
        self.code = await short_links.create(self.pool, self.tenant_id, self.TARGET)
        self.member_id = await self._member(self.tenant_id)

    # ------------------------------------------------------------ 造資料
    async def _brand(self) -> int:
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"lw-{stamp}", f"接線測試服務 {stamp}")
            return await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"lw-{stamp}", f"接線測試品牌 {stamp}", sid)

    async def _member(self, tenant_id: int) -> int:
        member_id = await members.ensure_member(
            self.pool, tenant_id=tenant_id, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")
        self.assertIsNotNone(member_id, "會員沒建起來，後面的斷言全是假的")
        return member_id

    def _request(self):
        return SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(pool=self.pool)),
            headers={"user-agent": "pytest-agent", "referer": None},
            query_params={},
        )

    async def _follow_as(self, member_id: int | None):
        """走完顧客那一趟：組出他專屬的短網址，然後真的打進端點。"""
        url = await short_links.personal_url(
            self.pool, self.code, member_id, base_url=self.BASE)
        segment = url.partition("/r/")[2]
        self.assertTrue(segment, f"短網址沒有路徑片段：{url}")
        return await link_channel.follow_short_link(segment, self._request())

    async def _timeline(self, member_id: int) -> list:
        """這個人身上的事件，依時間排序。品牌牆同樣帶在查詢裡。"""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT event_type, source, tenant_id FROM member_events"
                " WHERE member_id = $1 ORDER BY id", member_id)
        return [dict(r) for r in rows]

    # -------------------------------------------------------------- allow
    async def test_a_click_by_a_known_member_shows_up_on_the_timeline(self):
        """這一條就是接線本身。拆掉 link_channel 那一句呼叫，它必須變紅。"""
        response = await self._follow_as(self.member_id)
        self.assertEqual(response.status_code, 302, "顧客沒有被送到目的地")

        timeline = await self._timeline(self.member_id)
        self.assertEqual(
            [e["event_type"] for e in timeline], [members.LINK_CLICK],
            "顧客點了連結，會員時間軸上卻什麼都沒有——喚回旅程會把他當成失聯")
        # source 帶的是純短碼：識別碼（誰點的那一段）不進事件，
        # 與 short_link_clicks 那一端的規則一致。
        self.assertEqual(timeline[0]["source"], f"link:{self.code}")
        self.assertEqual(timeline[0]["tenant_id"], self.tenant_id)

    async def test_the_click_count_still_gets_recorded_too(self):
        """兩張表各記各的：接了時間軸不代表可以不記點擊數。

        少了這條，把 record_click 換成 record_link_click（而不是兩句都留）
        也會全綠，然後連結成效報表從此歸零。
        """
        await self._follow_as(self.member_id)
        async with self.pool.acquire() as conn:
            clicks = await conn.fetchval(
                "SELECT count(*) FROM short_link_clicks c"
                "  JOIN short_links l ON l.id = c.link_id WHERE l.code = $1",
                self.code)
        self.assertEqual(clicks, 1, "點擊數沒有被記下來")

    # --------------------------------------------------------------- deny
    async def test_an_anonymous_click_writes_no_event_but_still_redirects(self):
        """認不出人的點擊沒有時間軸可以掛，但顧客一定要看得到目的地。

        兩件事要一起斷言：只驗「沒寫事件」的話，把整句呼叫刪掉也是綠的；
        只驗「有轉址」的話，把事件寫給隨便一個人也是綠的。
        """
        response = await self._follow_as(None)
        self.assertEqual(response.status_code, 302)
        async with self.pool.acquire() as conn:
            total = await conn.fetchval(
                "SELECT count(*) FROM member_events WHERE event_type = $1",
                members.LINK_CLICK)
        self.assertEqual(total, 0, "認不出人卻硬記了一筆——那筆掛在誰身上？")

    async def test_a_member_from_another_brand_is_not_credited(self):
        """簽章對、但人不是這個品牌的：不記，而且照樣轉址。

        簽章用的是這條連結自己的鹽，所以「別的品牌的會員 id」是簽得出來的
        （personal_url 不看品牌，見它的 docstring）。擋下來的是寫入那一句的
        品牌牆，帶的是**連結的** tenant_id。少了那道牆，A 品牌的連結就能
        在 B 品牌的顧客身上長出互動紀錄，而分眾正是照這個紀錄挑人的。
        """
        other_tenant = await self._brand()
        outsider = await self._member(other_tenant)

        response = await self._follow_as(outsider)
        self.assertEqual(response.status_code, 302, "品牌牆不該影響顧客看到頁面")
        self.assertEqual(
            await self._timeline(outsider), [],
            "別的品牌的連結在這個人身上寫出了互動紀錄——分眾會照這筆挑錯人")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    import unittest
    unittest.main()
