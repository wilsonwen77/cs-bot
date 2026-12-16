"""知識缺口頁的品牌牆：拿真的 PostgreSQL、真的 HTTP 請求各走一次 allow 與 deny。

## 這裡在補哪一個洞

2026-09-06 讀原始碼確認：`/admin/gaps` 從頭到尾沒有解析過 actor，只問了
`_authed()`（有沒有登入）。兩句查詢都沒有任何品牌條件，而品牌 slug 就印在
表格第一欄——所以任何一個登入的後台使用者，看得到**其他品牌顧客逐字問的問句**。
原因分佈那句更徹底，連 `WHERE` 都沒有：它把別的品牌的轉真人筆數加進統計裡，
外洩的形狀比較不明顯，但那是別人的營運量。

## 為什麼要真的資料庫、真的請求

1. **假 pool 對 SQL 合不合法沒有意見。** 本專案有前科（sql/026 刪掉唯一約束後
   `ON CONFLICT` 當場失效，而 1782 條測試全綠）。這次動到的是動態組出來的
   `$n` 編號——`where` 有「真缺口/全部」與「有沒有關鍵字」四種組合，編號各不相同，
   算錯一個就是 asyncpg 當場拋錯或條件接錯欄位。只有資料庫答得出來那四種組合對不對。

2. **deny 面要真的被一個越不過去的人走過。** 這裡的 actor 只被授權一個品牌，
   他打開缺口頁的四種組合，隔壁品牌的 slug 與問句一個字都不能出現。
   用全域 admin 做這件事等於整段牆沒被走到。

3. **不比對原始碼字串。** 這個 repo 剛拆掉一批「只知道某一行怎麼拼」的假護欄
   （見 `tests/test_guard_quality.py`）。SQL 一字不動、只換掉傳進去的名單，
   跨品牌後門就開了而測試全綠——所以這裡看的是**回應裡有什麼**，不是程式長什麼樣。

## 為什麼既有的掃描器沒抓到它

`tests/test_admin_tenant_authorization.py` 明文寫著 `if "tenant_id" not in params: continue`，
而缺口頁是清單頁，網址上根本沒有 tenant_id——品牌要從 actor 反推。
那支掃描器守的是「拿編號去動某個物件」的使用點，這一頁在它視線之外。

端點走 httpx 的 ASGI transport 而不是 TestClient：TestClient 會另外起一個事件迴圈，
而 asyncpg 的連線池綁在測試自己的迴圈上，兩者混用會炸
（沿用 tests/test_admin_reports_live.py 的做法）。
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

# 隔壁品牌獨有的字串。deny 面只要找它們就好，而且它們刻意不含共用的詞，
# 免得斷言被頁面上的說明文字或導覽列意外滿足。
THEIR_QUESTION = "隔壁品牌獨有問句：鞋墊可以放進烘鞋機嗎"
THEIR_NOISE_QUESTION = "隔壁品牌獨有問句：我要找真人"

# 自家的問句。allow 面要靠它證明「這條路真的有資料」——
# 少了這一步，下面所有「不該出現」的斷言都會被一頁空白滿足，
# 而空狀態跟品牌牆生效在畫面上長得一模一樣。
MY_QUESTION = "我家獨有問句：鞋墊多久要換一次"
MY_NOISE_QUESTION = "我家獨有問句：可以請客服打給我嗎"


class FakeTenant:
    def __init__(self, id_, name, slug):
        self.id, self.name, self.slug = id_, name, slug


class FakeTenants:
    def __init__(self, tenants):
        self._tenants = list(tenants)

    def all(self):
        return self._tenants


class AdminGapsBrandWallLiveTests(IsolatedSchemaTestCase):
    WHAT = "知識缺口頁的品牌牆（顧客逐字問句與原因分佈不得跨品牌外洩）"
    PREFIX = "gapwall"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        # slug 刻意做成兩個不同的字首，而不是同一個字首加尾碼——
        # 「theirs」是「mine」的子字串的話，assertNotIn 會被自家的 slug 誤觸。
        self.my_slug = f"mineonly{stamp}"
        self.their_slug = f"nextdoor{stamp}"
        async with self.pool.acquire() as conn:
            service_id = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"gapsvc-{stamp}", f"缺口測試服務 {stamp}")
            self.my_tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                self.my_slug, "我家品牌", service_id)
            self.their_tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                self.their_slug, "隔壁品牌", service_id)

            # 我家：兩筆真缺口（同一句被問兩次，才驗得到 GROUP BY 的次數）＋一筆雜訊。
            await self._ask(conn, self.my_tenant_id, MY_QUESTION, "low_confidence", 0.21)
            await self._ask(conn, self.my_tenant_id, MY_QUESTION, "low_confidence", 0.19)
            await self._ask(conn, self.my_tenant_id, MY_NOISE_QUESTION, "user_request", None)
            # 隔壁：一筆真缺口＋一筆我家沒有的原因。
            # 「我家沒有的原因」是原因分佈那句的靶：牆沒補的話，
            # 「高風險」這個標籤會出現在我的頁面上，而我家一筆都沒有。
            await self._ask(conn, self.their_tenant_id, THEIR_QUESTION, "low_confidence", 0.11)
            await self._ask(conn, self.their_tenant_id, THEIR_NOISE_QUESTION, "high_risk", None)

        # 只被授權一個品牌的真人。品牌牆要驗，就得有一個真的越不過去的人。
        self.actor = Actor(7, "amy", "小美", "agent", frozenset({self.my_tenant_id}))
        self._patches = [
            mock.patch.object(page, "_authed", lambda token: True),
            mock.patch.object(page, "actor_from_token", lambda token: self.actor)]
        for patch in self._patches:
            patch.start()

        app = FastAPI()
        app.include_router(page.router)
        app.state.pool = self.pool
        app.state.tenants = FakeTenants([
            FakeTenant(self.my_tenant_id, "我家品牌", self.my_slug),
            FakeTenant(self.their_tenant_id, "隔壁品牌", self.their_slug)])
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://gaps.test", follow_redirects=False,
            cookies={"csbot_admin": "x"})

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._patches:
            patch.stop()
        await super().asyncTearDown()

    @staticmethod
    async def _ask(conn, tenant_id: int, question: str, reason: str, score) -> None:
        """造一筆缺口：一通對話裡先有顧客問句，後面跟著一則帶 handoff_reason 的助理訊息。

        v_knowledge_gaps 是用 LATERAL 往回找「id 比我小的最後一則 user 訊息」，
        所以兩則訊息的順序（而不只是存在）才是這筆資料成立的條件。
        每一句都開一通新對話，免得回頭找到的是上一題的問句。
        """
        conversation_id = await conn.fetchval(
            "INSERT INTO conversations(tenant_id,channel,external_user_id,status)"
            " VALUES($1,'line',$2,'bot') RETURNING id",
            tenant_id, f"gap-user-{uuid.uuid4().hex[:10]}")
        await conn.execute(
            "INSERT INTO messages(conversation_id,role,content) VALUES($1,'user',$2)",
            conversation_id, question)
        await conn.execute(
            "INSERT INTO messages(conversation_id,role,content,top_score,handoff_reason)"
            " VALUES($1,'assistant','已為您轉接真人客服',$2,$3)",
            conversation_id, score, reason)

    async def _body(self, url: str) -> str:
        response = await self.client.get(url)
        self.assertEqual(response.status_code, 200,
                         f"{url} 沒有回 200，後面的斷言全都不算數")
        return response.text

    # ------------------------------------------------------------ allow 面
    async def test_i_can_see_my_own_brands_gaps(self):
        """先證明這條路真的有資料，否則所有 assertNotIn 都是空話。"""
        body = await self._body("/admin/gaps")
        self.assertIn(MY_QUESTION, body)
        self.assertIn(self.my_slug, body, "自己的品牌 slug 應該印在第一欄")
        self.assertIn("<td>2</td>", body, "同一句被問兩次，次數欄應該是 2")

    async def test_i_can_still_search_within_my_own_brand(self):
        """加了品牌條件之後，關鍵字搜尋（另一個 $n）還要能用。"""
        body = await self._body("/admin/gaps?q=" + "多久要換")
        self.assertIn(MY_QUESTION, body)

    async def test_the_all_tab_still_shows_my_own_handoff_records(self):
        body = await self._body("/admin/gaps?view=all")
        self.assertIn(MY_NOISE_QUESTION, body, "「全部轉真人紀錄」要看得到自己的雜訊列")

    # ------------------------------------------------------------- deny 面
    async def test_the_other_brands_customer_questions_never_reach_my_page(self):
        """⚠️ 突變要打的第一條：把主查詢的 `tenant = ANY(...)` 拿掉，這裡必須紅。

        刻意**不用** `self.subTest`：subtest 的失敗在 pytest 短摘要裡印的是
        `SUBFAIL` 而不是 `FAILED`，突變報告會認不得它，於是「護欄有效」與
        「假綠」在報告上長得一模一樣。改成收集犯案清單、最後斷言一次——
        既保有「哪一種組合外洩」的資訊，又只產生一條 FAILED。
        """
        surfaces = {
            "真缺口": await self._body("/admin/gaps"),
            "全部轉真人紀錄": await self._body("/admin/gaps?view=all"),
            "搜尋（真缺口）": await self._body("/admin/gaps?q=" + "鞋墊"),
            "搜尋（全部）": await self._body("/admin/gaps?view=all&q=" + "隔壁"),
        }
        leaks = [f"{where} 外洩了{what}"
                 for where, body in surfaces.items()
                 for what, needle in (("隔壁品牌的顧客問句", THEIR_QUESTION),
                                      ("隔壁品牌的轉接問句", THEIR_NOISE_QUESTION),
                                      ("隔壁品牌的 slug", self.their_slug))
                 if needle in body]
        self.assertEqual(leaks, [], "知識缺口頁把別家品牌的東西端給我看了：\n  "
                                    + "\n  ".join(leaks))

    async def test_the_reason_breakdown_counts_only_my_own_brand(self):
        """⚠️ 突變要打的第二條：把原因分佈那句的 `WHERE` 拿掉，這裡必須紅。

        這一段不印問句，所以外洩沒有那麼顯眼；驗的是**數字**：
        「檢索低分」我家有 2 筆、隔壁有 1 筆，牆沒補的話會變成 3；
        「高風險」我家一筆都沒有，牆沒補的話這個標籤會憑空出現在我的頁面上。
        只斷言標籤不夠——標籤一樣、數字被灌水，也是別人的營運量。
        """
        body = await self._body("/admin/gaps")
        self.assertIn("檢索低分 2", body,
                      "原因分佈把隔壁品牌的筆數也算進來了（或這段根本沒算出東西）")
        self.assertNotIn("高風險", body,
                         "我家一筆高風險都沒有，這個標籤只可能來自隔壁品牌")

    async def test_someone_authorized_for_nothing_sees_nothing(self):
        """沒有被授權任何品牌的人，看到的是空清單而不是全部。

        空名單在 SQL 裡是 `= ANY('{}')`，恆偽——這是 fail-closed 的形狀。
        如果哪天有人「順手」把空名單當成「不過濾」，這條會紅。
        """
        self.actor = Actor(8, "nobody", "沒有品牌的人", "agent", frozenset())
        body = await self._body("/admin/gaps")
        for needle in (MY_QUESTION, THEIR_QUESTION, self.my_slug, self.their_slug):
            self.assertNotIn(needle, body)
        self.assertIn("目前沒有知識熱點紀錄", body, "應該落在空狀態，而不是看到全部")


class ADisabledBrandStillCountsForTheGlobalAdminTests(AdminGapsBrandWallLiveTests):
    """品牌停用之後，它過去的缺口不能從全域 admin 眼前消失。

    這條是補品牌牆時**自己造出來**的副作用，不是原本就有的病：
    牆的名單來自 `TenantRegistry`，而 registry 只載 `is_active` 的品牌。
    於是品牌一停用，這一頁就一筆都不列——但同一個後台的總覽 KPI
    （`app/admin.py` 的 `gaps7`）對 admin 是 `scope = None`，直接 JOIN
    tenants 算全部，**仍然數得到**。

    兩個數字打架，比其中一個偏低更糟：看的人無從判斷哪一個才對，
    而「缺口變少了」跟「品牌停用了」在畫面上長得一模一樣。
    缺口頁是稽核用途，停用品牌的歷史正是稽核最需要看的東西。

    這裡用「registry 裡沒有這個品牌」來表示停用——那正是 registry
    對停用品牌的實際行為，不是模擬出來的近似。
    """

    PREFIX = "gapwalladmin"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        # 隔壁品牌停用了：registry 不再吐它，但資料庫裡的歷史缺口還在。
        self.client._transport.app.state.tenants = FakeTenants([
            FakeTenant(self.my_tenant_id, "我家品牌", self.my_slug)])

    async def test_the_global_admin_still_sees_a_disabled_brands_history(self):
        self.actor = Actor(1, "boss", "總管理員", "admin", frozenset())
        body = await self._body("/admin/gaps")
        self.assertIn(THEIR_QUESTION, body,
                      "停用品牌的歷史缺口對 admin 消失了，但總覽 KPI 還數得到它")
        self.assertIn(MY_QUESTION, body)

    async def test_the_reason_breakdown_also_covers_the_disabled_brand(self):
        """分佈那一句是另一條 SQL，會被單獨改漏。

        「高風險」只有隔壁品牌有，所以它出現與否就是那句 SQL 有沒有跟上。
        """
        self.actor = Actor(1, "boss", "總管理員", "admin", frozenset())
        body = await self._body("/admin/gaps?view=all")
        self.assertIn("高風險", body)

    async def test_an_agent_still_cannot_see_the_disabled_brand(self):
        """放寬只給全域 admin。同一個停用品牌，一般客服看不到。

        沒有這條，上面兩條也可能是因為牆整個失效而通過。
        """
        self.actor = Actor(7, "amy", "小美", "agent", frozenset({self.my_tenant_id}))
        body = await self._body("/admin/gaps")
        self.assertNotIn(THEIR_QUESTION, body)
        self.assertNotIn(self.their_slug, body)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
