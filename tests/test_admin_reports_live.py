"""報表補齊的四樣東西，拿真的 PostgreSQL 與真的 HTTP 請求各跑一次。

為什麼不能只靠 `tests/test_admin_reports.py` 的假連線：

  1. **端點存在不等於端點能用。** `/admin/reports.csv` 是字面路徑，
     只要哪天有人在它前面加一條 `/admin/reports/{something}`，FastAPI 會拿
     "reports.csv" 去轉型別，使用者收到一頁 422——而路由清單、log 與
     `app.openapi()` 全部看起來正常。那種壞法只有真的送一個請求進去才看得見，
     所以這裡四個 dataset 各打一次，看的是 200 與 text/csv，不是「函式回傳了東西」。

  2. **假 pool 對 SQL 合不合法沒有意見。** 這次新增的三句查詢裡有
     `count(DISTINCT ...) >= 2` 的 HAVING、`LEFT JOIN LATERAL ... GROUP BY`、
     以及 `round(avg(...))` 的型別——本專案有前科（sql/026 刪掉唯一約束後
     ON CONFLICT 當場失效，而 1782 條測試全綠）。只有資料庫答得出來這幾句對不對。

  3. **品牌牆的 deny 面要真的被走過一次。** 這裡有一個真的越不過去的人
     （只被授權一個品牌），他打開報表頁與四份 CSV，隔壁品牌的數字、品牌名、
     問句一個字都不能出現。用全域 admin 做這件事等於整段牆沒被走到。

  4. **「匯出的是統計，不是對話」要用產出來證明。** 顧客的長訊息與工單逐字稿裡
     各埋一個哨兵，四份 CSV 與頁面都不准出現它們——不管它是從哪個變數、
     用哪種寫法流出去的。這是 2026-09-06 每日 CSV 那條行為測試的同族。

端點走 httpx 的 ASGI transport 而不是 TestClient：TestClient 會另外起一個
事件迴圈，而 asyncpg 的連線池綁在測試自己的迴圈上，兩者混用會炸
（沿用 tests/test_admin_member_tags_live.py 的做法）。
"""
import pathlib
import sys
import unittest
import uuid
from unittest import mock

import httpx
from fastapi import FastAPI

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import admin as page  # noqa: E402
from app.admin_auth import Actor  # noqa: E402

# 只有本人講得出來的一句話：夠長、夾帶個資、而且只有一位顧客講過。
# 它同時是兩道設計的靶——60 字上限與「兩位不同顧客」——所以它出現在任何
# 報表輸出上，都代表其中一道破了。
SENTINEL = "這句話只在對話正文裡，不該出現在報表上：我住台北市中山區某某路一段九十九號五樓，身分證 A123456789，請幫我安排到府評估"
# 工單逐字稿的哨兵：報表不碰 handoffs.transcript，但要有東西證明它真的沒被帶出去。
TRANSCRIPT_SENTINEL = "逐字稿哨兵：客服說我幫您記下電話 0912-345-678"

# 隔壁品牌的資料一律帶這個記號，deny 面只要找它就好。
THEIRS = "隔壁品牌獨有問句"


class FakeTenant:
    def __init__(self, id_, name, slug):
        self.id, self.name, self.slug = id_, name, slug


class FakeTenants:
    def __init__(self, tenants):
        self._tenants = list(tenants)

    def all(self):
        return self._tenants


class AdminReportsLiveTests(IsolatedSchemaTestCase):
    WHAT = "報表補齊（CSV 匯出、慢回覆、轉人工轉換率、熱門問題排行）的品牌牆與逐字稿外洩"
    PREFIX = "reports"
    # REPORTS_SQL 讀 handoffs.assigned_at，那一欄是 005 加的，不在核心清單裡。
    EXTRA_MIGRATIONS = ("005-agent-presence.sql", "041-handoff-actor-ids.sql",)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"rep-{stamp}", f"報表測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"rep-{stamp}", "我家品牌", sid)
            self.other_tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"rep2-{stamp}", "隔壁品牌", sid)
            await self._seed(conn, self.tenant_id, "mine", "我家的熱門問句")
            await self._seed(conn, self.other_tenant_id, "theirs", THEIRS)
            # 哨兵只放在**我家**的資料裡：它不出現在輸出上時，原因必須是
            # 「排行與 CSV 本來就不搬對話」，而不是「被品牌牆擋掉了」。
            mine = await conn.fetchval(
                "SELECT id FROM conversations WHERE tenant_id=$1 ORDER BY id LIMIT 1",
                self.tenant_id)
            await conn.execute(
                "INSERT INTO messages(conversation_id,role,content,latency_ms) VALUES($1,'user',$2,NULL)",
                mine, SENTINEL)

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
        app.state.tenants = FakeTenants([
            FakeTenant(self.tenant_id, "我家品牌", "mine"),
            FakeTenant(self.other_tenant_id, "隔壁品牌", "theirs")])
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://reports.test", follow_redirects=False,
            cookies={"csbot_admin": "x"})

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._patches:
            patch.stop()
        await super().asyncTearDown()

    # ------------------------------------------------------------ 造資料
    @staticmethod
    async def _seed(conn, tenant_id: int, prefix: str, hot_question: str) -> None:
        """一個品牌造三通對話：兩位顧客問同一句（上得了排行）、一通慢回覆＋工單。"""
        ids = []
        for index in range(3):
            ids.append(await conn.fetchval(
                "INSERT INTO conversations(tenant_id,channel,external_user_id,status)"
                " VALUES($1,'line',$2,'bot') RETURNING id",
                tenant_id, f"{prefix}-user-{index}-{uuid.uuid4().hex[:6]}"))
        # 兩位不同顧客問同一句：排行的門檻是「兩位不同顧客」，不是「被問兩次」。
        for conversation_id in ids[:2]:
            await conn.execute(
                "INSERT INTO messages(conversation_id,role,content,latency_ms)"
                " VALUES($1,'user',$2,NULL)", conversation_id, hot_question)
        # 同一位顧客問第二次，讓「被問次數」與「顧客數」是兩個不同的數字。
        await conn.execute(
            "INSERT INTO messages(conversation_id,role,content,latency_ms)"
            " VALUES($1,'user',$2,NULL)", ids[0], hot_question)
        # 慢回覆：14.2 秒，遠超過 8 秒門檻。
        await conn.execute(
            "INSERT INTO messages(conversation_id,role,content,latency_ms)"
            " VALUES($1,'assistant',$2,14200)", ids[2], f"{prefix} 這則回得很慢")
        # 一通轉真人並結案，讓轉換率與結案率都算得出來（3 通裡 1 通＝33%）。
        await conn.execute(
            "INSERT INTO handoffs(conversation_id,reason,transcript,lang,assigned_at,resolved_at)"
            " VALUES($1,'customer_request',$2,'zh-TW',NOW()-INTERVAL '20 minutes',NOW())",
            ids[2], f"{prefix} 工單\n{TRANSCRIPT_SENTINEL}")

    async def _csv(self, dataset: str) -> httpx.Response:
        response = await self.client.get(f"/admin/reports.csv?dataset={dataset}")
        self.assertEqual(response.status_code, 200,
                         f"{dataset} 的 CSV 沒有回 200——422 通常代表路由被參數路由吃掉了")
        self.assertIn("text/csv", response.headers["content-type"])
        return response

    # -------------------------------------------------- 端點真的被呼叫到
    async def test_the_reports_page_really_renders_the_four_sections(self):
        response = await self.client.get("/admin/reports")
        self.assertEqual(response.status_code, 200)
        body = response.text
        for section in ("客服營運報表", "轉人工轉換率", "慢回覆", "熱門問題排行"):
            self.assertIn(section, body)
        # 資料真的算出來了，否則下面所有「不該出現」的斷言都會被空輸出滿足。
        self.assertIn("我家的熱門問句", body)
        self.assertIn("14.2 秒", body)
        self.assertIn("33%", body, "3 通對話有 1 通轉真人，轉換率應該是 33%")

    async def test_every_dataset_downloads_as_a_csv(self):
        for dataset in ("kpi", "conversion", "slow", "questions"):
            with self.subTest(dataset=dataset):
                response = await self._csv(dataset)
                self.assertIn("attachment;", response.headers["content-disposition"])
                self.assertGreater(len(response.text.strip().splitlines()), 1,
                                   "只有表頭沒有資料列，這份 CSV 等於沒驗到")

    async def test_the_csv_links_on_the_page_are_the_ones_that_work(self):
        """頁面上印的網址與真的走得通的網址必須是同一個。

        連結寫錯時，測試打自己組的網址會全綠，而使用者按頁面上那顆按鈕拿到 404。
        """
        page_body = (await self.client.get("/admin/reports")).text
        for dataset in ("kpi", "conversion", "slow", "questions"):
            href = f"/admin/reports.csv?dataset={dataset}&period=day"
            with self.subTest(dataset=dataset):
                self.assertIn(href, page_body)
                self.assertEqual((await self.client.get(href)).status_code, 200)

    # -------------------------------------------------- 品牌牆的 deny 面
    async def test_the_page_never_shows_the_other_brands_numbers(self):
        body = (await self.client.get("/admin/reports")).text
        self.assertIn("我家品牌", body)
        self.assertNotIn(THEIRS, body, "隔壁品牌的問句出現在我的報表頁上")
        self.assertNotIn("隔壁品牌", body, "隔壁品牌的名字出現在我的報表頁上")

    async def test_top_question_csv_is_walled_off_from_the_other_brand(self):
        text = (await self._csv("questions")).text
        self.assertIn("我家的熱門問句", text)
        self.assertNotIn(THEIRS, text)
        self.assertNotIn("隔壁品牌", text)

    async def test_slow_reply_csv_is_walled_off_from_the_other_brand(self):
        text = (await self._csv("slow")).text
        self.assertIn("我家品牌", text)
        self.assertNotIn("隔壁品牌", text)
        self.assertNotIn("theirs", text)

    async def test_conversion_csv_is_walled_off_from_the_other_brand(self):
        text = (await self._csv("conversion")).text
        self.assertIn("我家品牌", text)
        self.assertNotIn("隔壁品牌", text)

    async def test_kpi_csv_is_walled_off_from_the_other_brand(self):
        text = (await self._csv("kpi")).text
        self.assertIn("我家品牌", text)
        self.assertNotIn("隔壁品牌", text)

    # -------------------------------------------------- 匯出的是統計，不是對話
    async def test_no_export_ever_carries_a_customers_own_words(self):
        """⚠️ 突變要打的那條：把 TOP_QUESTIONS_SQL 的兩道門檻拆掉，這裡必須紅。

        刻意**不用** `self.subTest`：subtest 的失敗在 pytest 短摘要裡印的是
        `SUBFAIL` 而不是 `FAILED`，`scripts/mutate.py` 的 FAIL_LINE 認不得它。
        於是突變明明把哨兵放了出來，突變報告卻寫「新增變紅 0 條」——
        護欄有效與假綠在報告上長得一模一樣，這一輪驗證就等於沒做。
        寫成「收集犯案清單、最後斷言一次」既保有哪一面外洩的資訊，又只產生一條 FAILED。
        """
        surfaces = {"頁面": (await self.client.get("/admin/reports")).text}
        for dataset in ("kpi", "conversion", "slow", "questions"):
            surfaces[dataset] = (await self._csv(dataset)).text
        leaks = [f"{where} 外洩了 {name}"
                 for where, text in surfaces.items()
                 for name, needle in (("顧客的長訊息", SENTINEL),
                                      ("身分證字號", "A123456789"),
                                      ("工單逐字稿", TRANSCRIPT_SENTINEL))
                 if needle in text]
        self.assertEqual(leaks, [], "報表匯出的是統計，不是對話：\n  " + "\n  ".join(leaks))

    async def test_a_question_only_one_customer_asked_never_makes_the_ranking(self):
        """排行的隱私門檻不是靠長度僥倖成立的，短句也一樣要兩位顧客才上榜。"""
        async with self.pool.acquire() as conn:
            lonely = await conn.fetchval(
                "SELECT id FROM conversations WHERE tenant_id=$1 ORDER BY id LIMIT 1",
                self.tenant_id)
            await conn.execute(
                "INSERT INTO messages(conversation_id,role,content,latency_ms)"
                " VALUES($1,'user','我叫王小明電話0912345678',NULL)", lonely)
        text = (await self._csv("questions")).text
        self.assertIn("我家的熱門問句", text, "先確認這條路真的有資料，否則下一句是空話")
        self.assertNotIn("王小明", text)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
