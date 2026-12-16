"""服務／品牌兩頁的品牌牆：真 PostgreSQL、真 HTTP，allow 與 deny 各走一次。

## 這裡在補哪兩個洞

2026-09-07 逐條實查 `@router.get` 且會查庫的 handler 之後，除了前一天修掉的
`/admin/gaps`，還有兩頁只問了 `_authed()`（有沒有登入）：

* `/admin/services`（`app/admin.py` 的 `services_page`）——兩句查詢都沒有品牌
  條件。下面那張表逐列印出**每一個品牌**的代稱、顯示名稱、所屬服務、網域數與
  知識庫大小。外洩的不是顧客講過的話，是**客戶名單**：一個品牌的客服看得到
  這套系統還服務誰、對方的知識庫多大、歸在哪一個營運分組底下。

* `/admin/tenants`（`app/admin.py` 的 `tenants_page`）——更嚴重，因為它印的是
  設定本身：轉真人通知收件信箱、允許嵌入的網域、招呼語與快捷按鈕，以及 LINE 的
  Bot User ID（`credentials->>'destination'`，多品牌分流的鑰匙）明文躺在
  `value=` 裡。channel secret 與 token 只印「已設定／尚未設定」，值沒有印出來，
  但那兩顆狀態燈本身就是別家品牌的接線進度。

第二個洞的形狀值得記下來：**寫入的門早就鎖了**。`save_tenant` 在 2026-09-01
的稽核之後加了 `_allowed()`（見該函式上方的註解），所以「改不了別家品牌」是
真的；但印出同一份資料的 GET 沒有跟著鎖，於是「看不到別家品牌」從來不是。
權限檢查跟著「會不會改到資料」走，而外洩只需要「印不印得出來」。

## 為什麼要真的資料庫、真的請求

1. **假 pool 對 SQL 合不合法沒有意見。** 本專案有前科（sql/026 刪掉唯一約束後
   `ON CONFLICT` 當場失效，1782 條測試全綠）。這次動到的是 `LEFT JOIN` 的
   `ON` 子句與一個相關子查詢的 `EXISTS`——名單條件擺在 `ON` 還是 `WHERE`，
   語意完全不同（擺到 `WHERE` 會把外連接變成內連接），而這件事只有資料庫
   答得出來。

2. **deny 面要真的被一個越不過去的人走過。** 這裡的 actor 只被授權一個品牌。
   用全域 admin 做這件事等於整段牆沒被走到。

3. **不比對原始碼字串。** 這個 repo 剛拆掉一批「只知道某一行怎麼拼」的假護欄
   （見 `tests/test_guard_quality.py`）。SQL 一字不動、只換掉傳進去的名單，
   跨品牌後門就開了而測試全綠——所以這裡看的是**回應裡有什麼**。

## 資料為什麼要擺成「兩個服務群組」

服務那一頁修了兩處，而兩處要分開驗得到：

* 共用群組裡放「我家」與「隔壁」兩個品牌 → 驗 `ON` 子句上的名單。這一列的
  服務名稱本來就該看得到（我家在裡面），牆漏掉時變的是**數字**：品牌數、
  文件數、段落數會把隔壁的加進來。
* 鄰家專屬群組裡只放隔壁的品牌 → 驗 `WHERE` 裡的 `EXISTS`。牆漏掉時變的是
  **多出一整列**：一個我一個品牌都沒有的服務群組。

只有一個服務群組的話，拿掉 `EXISTS` 不會有任何可見差異，那一處就等於沒被測到。

端點走 httpx 的 ASGI transport 而不是 TestClient：TestClient 會另外起一個事件
迴圈，而 asyncpg 的連線池綁在測試自己的迴圈上，兩者混用會炸
（沿用 tests/test_admin_gaps_brand_wall_live.py 的做法）。
"""
import json
import pathlib
import re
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


class FakeTenant:
    def __init__(self, id_, name, slug):
        self.id, self.name, self.slug = id_, name, slug


class FakeTenants:
    def __init__(self, tenants):
        self._tenants = list(tenants)

    def all(self):
        return self._tenants


class BrandRosterWallBase(IsolatedSchemaTestCase):
    """兩頁共用同一批資料：它們印的是同一份品牌名冊，只是欄位深淺不同。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        self.stamp = stamp
        # 三個代稱刻意做成三個不同的字首，而不是同一個字首加尾碼——
        # 「theirs」是「mine」的子字串的話，assertNotIn 會被自家的代稱誤觸。
        self.my_slug = f"mineonly{stamp}"
        self.their_slug = f"nextdoor{stamp}"
        self.faraway_slug = f"faraway{stamp}"
        self.my_name = f"我家品牌{stamp}"
        self.their_name = f"隔壁品牌{stamp}"
        self.faraway_name = f"遠方品牌{stamp}"
        self.shared_service_name = f"共用群組{stamp}"
        self.their_service_name = f"鄰家專屬群組{stamp}"

        # /admin/tenants 會逐欄印出來的設定。每一個都取成獨一無二的字串，
        # 這樣 assertNotIn 命中時，指得出來是哪一個欄位漏的。
        self.their_notify_email = f"ops-{stamp}@nextdoor.example"
        self.their_welcome = f"隔壁品牌獨有招呼語{stamp}"
        self.their_origin = f"https://nextdoor-{stamp}.example"
        self.their_line_destination = f"Unextdoor{stamp}"
        self.my_notify_email = f"me-{stamp}@mine.example"
        self.my_welcome = f"我家獨有招呼語{stamp}"
        self.my_origin = f"https://mine-{stamp}.example"

        async with self.pool.acquire() as conn:
            self.shared_service_id = await conn.fetchval(
                "INSERT INTO services(slug,name,description) VALUES($1,$2,$3) RETURNING id",
                f"shared-{stamp}", self.shared_service_name, "共用的營運分組")
            self.their_service_id = await conn.fetchval(
                "INSERT INTO services(slug,name,description) VALUES($1,$2,$3) RETURNING id",
                f"theirs-{stamp}", self.their_service_name, "我一個品牌都沒有的分組")

            self.my_tenant_id = await self._brand(
                conn, self.my_slug, self.my_name, self.shared_service_id,
                self.my_origin, self.my_notify_email, self.my_welcome)
            self.their_tenant_id = await self._brand(
                conn, self.their_slug, self.their_name, self.shared_service_id,
                self.their_origin, self.their_notify_email, self.their_welcome)
            self.faraway_tenant_id = await self._brand(
                conn, self.faraway_slug, self.faraway_name, self.their_service_id,
                f"https://faraway-{stamp}.example", f"far-{stamp}@x.example",
                f"遠方招呼語{stamp}")

            # 隔壁品牌的 LINE 接線：destination 是明文印在畫面上的那一個。
            await conn.execute(
                "INSERT INTO tenant_channels(tenant_id,kind,credentials)"
                " VALUES($1,'line',$2::jsonb)",
                self.their_tenant_id,
                json.dumps({"destination": self.their_line_destination,
                            "channel_secret": f"secret-{stamp}",
                            "channel_token": f"token-{stamp}"}))

            # 知識量：三家各不相同，服務那一頁的數字才驗得出是誰的。
            # 我家 1 份文件 2 段；隔壁 1 份 3 段（同一個服務群組，會被加總進來）。
            await self._knowledge(conn, self.my_tenant_id, chunks=2)
            await self._knowledge(conn, self.their_tenant_id, chunks=3)
            await self._knowledge(conn, self.faraway_tenant_id, chunks=1)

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
            FakeTenant(self.my_tenant_id, self.my_name, self.my_slug),
            FakeTenant(self.their_tenant_id, self.their_name, self.their_slug),
            FakeTenant(self.faraway_tenant_id, self.faraway_name, self.faraway_slug)])
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://roster.test", follow_redirects=False,
            cookies={"csbot_admin": "x"})

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._patches:
            patch.stop()
        await super().asyncTearDown()

    @staticmethod
    async def _brand(conn, slug, name, service_id, origin, notify_email, welcome) -> int:
        return await conn.fetchval(
            "INSERT INTO tenants(slug,name,service_id,allowed_origins,settings)"
            " VALUES($1,$2,$3,$4,$5::jsonb) RETURNING id",
            slug, name, service_id, [origin],
            json.dumps({"notify_email": notify_email, "welcome_text": welcome}))

    @staticmethod
    async def _knowledge(conn, tenant_id: int, *, chunks: int) -> None:
        """一份文件加 n 個段落。段落不給 embedding：這兩頁只數 count(*)。

        `kb_chunks` 也有自己的 `tenant_id` 而且 NOT NULL（sql/002 把品牌下放到
        段落，讓向量檢索不必回頭 JOIN 文件）——漏掉它會在 setUp 就整批炸掉，
        而那種「全部紅」跟「牆失效」在摘要上長得一模一樣。
        """
        document_id = await conn.fetchval(
            "INSERT INTO kb_documents(tenant_id,title) VALUES($1,$2) RETURNING id",
            tenant_id, f"文件 {tenant_id}")
        for index in range(chunks):
            await conn.execute(
                "INSERT INTO kb_chunks(document_id,tenant_id,chunk_index,content)"
                " VALUES($1,$2,$3,$4)", document_id, tenant_id, index, f"段落 {index}")

    async def _body(self, url: str) -> str:
        response = await self.client.get(url)
        self.assertEqual(response.status_code, 200,
                         f"{url} 沒有回 200，後面的斷言全都不算數")
        return response.text

    @staticmethod
    def _row_containing(body: str, needle: str) -> str:
        """把含有 needle 的那一列 <tr> 挖出來。

        斷言整頁「有沒有出現 2」是沒有意義的（頁面到處都是數字）；
        要問的是「**那一列**的品牌數是幾」，所以先縮到列再看儲存格。
        """
        for row in re.findall(r"<tr>.*?</tr>", body, re.S):
            if needle in row:
                return row
        return ""

    @staticmethod
    def _services_section(body: str) -> str:
        """只取上半部的「服務群組」那張表。

        為什麼要切：下半部的品牌表**第一欄印的就是服務名稱**。整頁搜尋
        「有沒有出現鄰家群組」的話，品牌表漏水也會讓這條紅——於是兩句查詢
        擠在同一條斷言上，突變報告分不出壞的是哪一句。
        這是第一輪突變真的踩到的事：拿掉品牌表的牆，本來只該紅一條，
        結果紅了三條，其中一條紅的理由跟它要守的東西無關。
        """
        start = body.index("<h2>服務群組</h2>")
        return body[start:body.index("<h2>所有品牌與網域內容</h2>", start)]


class ServicesPageBrandWallTests(BrandRosterWallBase):
    WHAT = "服務與品牌頁的品牌牆（品牌名冊與知識量不得跨品牌外洩）"
    PREFIX = "svcwall"

    # ------------------------------------------------------------ allow 面
    async def test_i_can_see_my_own_brand_and_its_service(self):
        """先證明這條路真的有資料，否則所有 assertNotIn 都是空話。"""
        body = await self._body("/admin/services")
        self.assertIn(self.my_slug, body, "自己的品牌代稱應該印在品牌表裡")
        self.assertIn(self.my_name, body)
        self.assertIn(self.shared_service_name, body,
                      "我家所屬的服務群組應該看得到")

    async def test_my_own_brands_knowledge_counts_are_still_right(self):
        """allow 面不能只證明「看得到」，還要證明數字沒有被牆改掉。"""
        row = self._row_containing(await self._body("/admin/services"), self.my_slug)
        self.assertTrue(row, "品牌表裡找不到自己那一列")
        self.assertIn("<td>1</td><td>2</td>", row,
                      f"我家應該是 1 份文件 2 個段落，實際那一列是：{row}")

    # ------------------------------------------------------------- deny 面
    async def test_the_other_brands_never_appear_in_the_brand_table(self):
        """⚠️ 突變要打的第一條：拿掉品牌表那句的 `t.id = ANY($1)`，這裡必須紅。"""
        body = await self._body("/admin/services")
        # 正對照，必須先跑（2026-09-07 補）。下面那句 `leaks == []` 在 body 是空的時候
        # 也會成立——`[… if needle in body]` 對空字串產出空清單，那不是「沒有外洩」，
        # 是**檢查根本沒發生**。`_body` 裡的 `status_code == 200` 救不了這一格：
        # 它問的是通道通不通，這裡問的是內容有沒有渲染出來，兩個問題不同。
        # 所以正對照要看**同一個 body**：我自己的品牌得在裡面。
        self.assertIn(self.my_slug, body,
                      "我自己的品牌都沒出現在這一頁，下面那句「別家沒外洩」不算數")
        leaks = [f"外洩了{what}"
                 for what, needle in (
                     ("隔壁品牌的代稱", self.their_slug),
                     ("隔壁品牌的名稱", self.their_name),
                     ("遠方品牌的代稱", self.faraway_slug),
                     ("遠方品牌的名稱", self.faraway_name))
                 if needle in body]
        self.assertEqual(leaks, [], "服務與品牌頁把別家的客戶名單端給我看了：\n  "
                                    + "\n  ".join(leaks))

    async def test_the_shared_services_totals_count_only_my_own_brand(self):
        """⚠️ 突變要打的第二條：拿掉服務那句 `LEFT JOIN tenants` 的 ON 名單。

        這一列的服務名稱本來就該看得到（我家在裡面），所以外洩的形狀不是
        多一列，是**數字被灌水**：牆漏掉時品牌數 1→2、文件數 1→2、段落數 2→5。
        只斷言「看得到這個服務」不夠——名稱一樣、數字含著隔壁的營運量，
        那仍然是在告訴我隔壁有多大。
        """
        section = self._services_section(await self._body("/admin/services"))
        row = self._row_containing(section, self.shared_service_name)
        self.assertTrue(row, "服務表裡找不到共用群組那一列")
        self.assertIn("<td>1</td><td>1</td><td>2</td>", row,
                      "共用群組的品牌／文件／段落數應該只算我家（1／1／2），"
                      f"實際那一列是：{row}")

    async def test_a_service_group_i_have_no_brand_in_is_invisible(self):
        """⚠️ 突變要打的第三條：拿掉服務那句 WHERE 裡的 EXISTS，這裡必須紅。

        鄰家專屬群組底下一個我的品牌都沒有。牆漏掉時它會整列冒出來——
        那等於告訴我「這套系統還有一個我碰不到的營運分組，裡面有 1 個品牌」。

        只看上半部那張表：下半部的品牌表第一欄也印服務名稱，整頁搜尋會讓
        這條被另一句查詢的漏水誤觸（見 `_services_section`）。
        """
        section = self._services_section(await self._body("/admin/services"))
        # 正對照，同一個 section：我自己的群組要在裡面。少了它，切出來的 section
        # 是空字串時 assertNotIn 照樣通過（2026-09-07 補，理由同上一條）。
        self.assertIn(self.shared_service_name, section,
                      "我自己的服務群組都不在這一段裡，下面那句「別家的不在」不算數")
        self.assertNotIn(self.their_service_name, section)

    async def test_someone_authorized_for_nothing_sees_nothing(self):
        """沒有被授權任何品牌的人，看到的是空清單而不是全部。

        空名單在 SQL 裡是 `= ANY('{}')`，恆偽——這是 fail-closed 的形狀。
        如果哪天有人「順手」把空名單當成「不過濾」，這條會紅。
        """
        self.actor = Actor(8, "nobody", "沒有品牌的人", "agent", frozenset())
        body = await self._body("/admin/services")
        for needle in (self.my_slug, self.their_slug, self.faraway_slug,
                       self.shared_service_name, self.their_service_name):
            self.assertNotIn(needle, body)
        self.assertIn("還沒有服務群組", body, "應該落在空狀態，而不是看到全部")

    # ------------------------------------------------------------ admin 面
    async def test_the_global_admin_still_sees_every_brand(self):
        """放寬只給全域 admin。沒有這條，上面的 deny 也可能是因為整頁壞了而通過。"""
        self.actor = Actor(1, "boss", "總管理員", "admin", frozenset())
        body = await self._body("/admin/services")
        for needle in (self.my_slug, self.their_slug, self.faraway_slug,
                       self.shared_service_name, self.their_service_name):
            self.assertIn(needle, body)


class TenantsPageBrandWallTests(BrandRosterWallBase):
    WHAT = "品牌管理頁的品牌牆（通知信箱、網域、招呼語與 LINE destination）"
    PREFIX = "tnwall"

    # ------------------------------------------------------------ allow 面
    async def test_i_can_still_edit_my_own_brand(self):
        """先證明這條路真的有資料：自家的每一個設定欄位都要填得出來。"""
        body = await self._body("/admin/tenants")
        for what, needle in (("代稱", self.my_slug), ("名稱", self.my_name),
                             ("通知信箱", self.my_notify_email),
                             ("招呼語", self.my_welcome),
                             ("網域白名單", self.my_origin)):
            self.assertIn(needle, body, f"自家的{what}應該還看得到")

    async def test_my_own_service_group_is_still_selected_in_the_dropdown(self):
        """服務下拉篩掉太多就會安靜地改壞資料，所以這條跟外洩一樣重要。

        選項裡少了自家品牌所屬的那一個服務，`selected` 會落空、瀏覽器改選
        第一項，然後使用者按下「儲存」就把品牌換到別的服務群組去
        （`save_tenant` 收的是 service_id）。沒有人會看到錯誤訊息。
        """
        body = await self._body("/admin/tenants")
        self.assertIn(f'<option value="{self.shared_service_id}" selected>', body,
                      "自家品牌所屬的服務群組沒有留在下拉選單裡並被選中")

    # ------------------------------------------------------------- deny 面
    async def test_the_other_brands_settings_never_reach_my_page(self):
        """⚠️ 突變要打的第四條：拿掉品牌那句的 `t.id = ANY($1)`，這裡必須紅。

        逐欄檢查而不是只看代稱：牆漏掉時這一整張表單都會渲染出來，
        而裡面每一個欄位的嚴重度不一樣——通知信箱是營運聯絡人，
        LINE 的 destination 是多品牌分流的鑰匙。哪一個漏了要指得出來。
        """
        body = await self._body("/admin/tenants")
        # 正對照，同一個 body（2026-09-07 補）：這一頁真的把我的品牌設定渲染出來了，
        # 下面那份逐欄檢查才有意義。整頁空白時 leaks 也會是空的。
        self.assertIn(self.my_slug, body,
                      "我自己的品牌設定都沒渲染出來，下面那份逐欄檢查不算數")
        leaks = [f"外洩了{what}"
                 for what, needle in (
                     ("隔壁品牌的代稱", self.their_slug),
                     ("隔壁品牌的名稱", self.their_name),
                     ("隔壁品牌的轉真人通知信箱", self.their_notify_email),
                     ("隔壁品牌的招呼語", self.their_welcome),
                     ("隔壁品牌的網域白名單", self.their_origin),
                     ("隔壁品牌的 LINE Bot User ID", self.their_line_destination),
                     ("遠方品牌的代稱", self.faraway_slug))
                 if needle in body]
        self.assertEqual(leaks, [], "品牌管理頁把別家品牌的設定端給我看了：\n  "
                                    + "\n  ".join(leaks))

    async def test_a_service_group_i_have_no_brand_in_stays_out_of_the_dropdown(self):
        """⚠️ 突變要打的第五條：拿掉服務下拉那句的 EXISTS，這裡必須紅。"""
        body = await self._body("/admin/tenants")
        # 正對照，同一個 body（2026-09-07 補）：我自己的群組要在下拉裡。
        self.assertIn(self.shared_service_name, body,
                      "我自己的服務群組都不在下拉裡，下面那句「別家的不在」不算數")
        self.assertNotIn(self.their_service_name, body)

    async def test_someone_authorized_for_nothing_sees_no_brand_at_all(self):
        self.actor = Actor(8, "nobody", "沒有品牌的人", "agent", frozenset())
        body = await self._body("/admin/tenants")
        # 正對照，同一個 body（2026-09-07 補）。這個人沒有任何品牌，所以**不能**拿
        # 「我的品牌有出現」當正對照——他本來就什麼品牌都不該看到。改證「這一頁真的
        # 渲染出來了」：頁面標題由 _page() 無條件輸出，整頁空白或 500 時它不會在。
        # 沿用同一支檔案裡 test_someone_authorized_for_nothing_sees_nothing 的做法
        # （那條用的是「還沒有服務群組」這個空狀態字串），只是這一頁沒有對應的空狀態。
        #
        # ⚠️ **這一道的限度**：「品牌管理」出現在側邊導覽列（app/admin.py:1080 的
        # nav-group），而 _page() 每一頁都輸出它。所以它證明的是**外框渲染了**，
        # 不是品牌區塊渲染了——**一個外框正常、品牌表整個沒出來的頁面照樣會過**。
        # 它比 _body() 裡那句 status_code == 200 強一級（往裡面多走一步），但同一族。
        #
        # 為什麼不寫得更強：這一頁**沒有**「你還沒有被授權任何品牌」這種空狀態，
        # 所以品牌區塊自己沒有任何輸出可以斷言（對照組：/admin/services 有
        # 「還沒有任何啟用中的品牌」，admin.py:1472，所以那一頁的同型測試有東西可用）。
        # 這是**這一頁目前的天花板，不是這條測試的天花板**——補上非 admin 專屬的
        # 那句空狀態之後（B12），這裡就能升級成斷言那句話，那時天花板才真的被拆掉。
        self.assertIn("品牌管理", body, "這一頁根本沒渲染出來，下面那串「什麼都看不到」不算數")
        for needle in (self.my_slug, self.their_slug, self.faraway_slug,
                       self.their_notify_email, self.their_line_destination,
                       self.shared_service_name, self.their_service_name):
            self.assertNotIn(needle, body)

    # ------------------------------------------------------------ admin 面
    async def test_the_global_admin_still_sees_every_brand(self):
        self.actor = Actor(1, "boss", "總管理員", "admin", frozenset())
        body = await self._body("/admin/tenants")
        for needle in (self.my_slug, self.their_slug, self.faraway_slug,
                       self.their_line_destination, self.their_service_name):
            self.assertIn(needle, body)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
