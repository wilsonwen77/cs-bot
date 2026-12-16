"""表單的「填完自動貼的標籤」不得跨品牌：真 PostgreSQL、真 HTTP 各走一次 allow 與 deny。

## 這裡在補哪一個洞

2026-09-07 實測確認（不是讀原始碼推的，是真的跑過一次）：

  1. `/admin/form-setup` 的「填完自動貼的標籤」下拉列的是 `_TAG_LIST`
     ——`tenant_id = ANY($1)`，也就是**這個人看得到的所有品牌**的標籤。
     而一份表單只屬於一個品牌。
  2. 建立時完全不驗：POST 一個隔壁品牌的標籤 slug 進去，回 303、表單建好、
     `completion_tag_slug` 就是那個外人的 slug。
  3. 後果實測：連送三份回覆，三份都是 `('submitted', False)`，
     `form_responses` 有 3 列、`member_tag_links` 0 列。也就是**每一份填完
     都貼標失敗**，只留一行 warning 在日誌裡。

第 3 條才是這個檔案存在的理由：貼標失敗的形狀是「這個活動的標籤一直是空的」，
而那跟「還沒有人填」在後台畫面上長得一模一樣。這個 repo 反覆在拆的就是這種病
（見 tests/test_admin_gaps_brand_wall_live.py 的空狀態警告）。

## 為什麼要真資料庫、真請求

* **假 pool 對 SQL 合不合法沒有意見。** 本專案有前科：sql/026 刪掉唯一約束後
  `ON CONFLICT` 當場失效，而 1782 條測試全綠。這次新增的是一句
  `SELECT 1 FROM member_tags WHERE tenant_id = $1 AND slug = $2` 與一句 UPDATE，
  只有真的資料庫答得出它們對不對。
* **allow 面一定要有。** 少了它，把整個功能弄壞（例如一律拒絕）也會全綠。
  所以這裡不只驗「存得進去」，還一路走到顧客提交、真的貼上標籤為止——
  那才是這個功能存在的目的。
* **不比對原始碼字串。** 本 repo 剛因為 `assertIn("apply=True", 函式原始碼)`
  被自己的 docstring 騙過一次（那句話正好寫在說明裡）。這裡全部看回應與資料庫。

## 突變要打的位置

`app/forms.py` 的 `_require_own_tag`：把那句 `raise FormError` 拿掉，
下面標了「⚠️ 突變」的兩條 deny 測試必須紅，而 allow 那幾條必須維持綠。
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
from app import admin_forms as page  # noqa: E402
from app import forms, member_tags, members  # noqa: E402
from app.admin_auth import Actor  # noqa: E402


class FakeTenant:
    def __init__(self, id_, name, slug):
        self.id, self.name, self.slug = id_, name, slug


class FakeTenants:
    def __init__(self, tenants):
        self._tenants = list(tenants)

    def all(self):
        return self._tenants


class CompletionTagBrandWallTests(IsolatedSchemaTestCase):
    WHAT = "表單完成標籤的品牌牆（選到別品牌的標籤會讓每一份填完都貼標失敗）"
    PREFIX = "formtag"
    # 039 是標籤退役（is_active），本檔的下拉會用到它。
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "027-forms.sql", "039-tag-retire.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        # 兩個品牌的 slug 刻意用不同字首而不是同一個字首加尾碼：
        # 「theirs」是「mine」的子字串的話，assertNotIn 會被自家的字誤觸。
        self.my_brand = f"mineonly{stamp}"
        self.their_brand = f"nextdoor{stamp}"
        async with self.pool.acquire() as conn:
            service_id = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"ftsvc-{stamp}", f"完成標籤測試服務 {stamp}")
            self.mine = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                self.my_brand, "我家品牌", service_id)
            self.theirs = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                self.their_brand, "隔壁品牌", service_id)

        self.my_tag = f"mytag{stamp}"
        self.my_other_tag = f"myother{stamp}"
        self.their_tag = f"theirtag{stamp}"
        await member_tags.create_tag(self.pool, tenant_id=self.mine,
                                     slug=self.my_tag, name="九月報名")
        await member_tags.create_tag(self.pool, tenant_id=self.mine,
                                     slug=self.my_other_tag, name="十月報名")
        await member_tags.create_tag(self.pool, tenant_id=self.theirs,
                                     slug=self.their_tag, name="隔壁九月報名")

        # 關鍵設定：這個人**兩個品牌都有權限**。
        # 這不是權限漏洞的測試——原本的 _allowed 那道牆是好的，
        # 這裡要抓的是它擋不到的那一種錯：一個合法使用者在自己看得到的
        # 兩個品牌之間選錯，而系統從頭到尾沒有說一句話。
        self.actor = Actor(7, "amy", "小美", "agent",
                           frozenset({self.mine, self.theirs}))
        self._patches = [
            mock.patch.object(page, "_authed", lambda token: True),
            mock.patch.object(page, "actor_from_token", lambda token: self.actor)]
        for patch in self._patches:
            patch.start()

        app = FastAPI()
        app.include_router(page.router)
        app.state.pool = self.pool
        app.state.tenants = FakeTenants([
            FakeTenant(self.mine, "我家品牌", self.my_brand),
            FakeTenant(self.theirs, "隔壁品牌", self.their_brand)])
        # 走 httpx 的 ASGI transport 而不是 TestClient：TestClient 會另外起一個
        # 事件迴圈，而 asyncpg 的連線池綁在測試自己的迴圈上，混用會炸
        # （沿用 tests/test_admin_gaps_brand_wall_live.py 的做法）。
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://formtag.test", follow_redirects=False,
            cookies={"csbot_admin": "x"})

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._patches:
            patch.stop()
        await super().asyncTearDown()

    # ------------------------------------------------------------ 工具
    async def _create(self, *, slug: str, tag: str, tenant_id: int | None = None):
        return await self.client.post("/admin/form-setup/forms", data={
            "tenant_id": str(tenant_id or self.mine), "slug": slug,
            "title": "九月保養講座報名", "kind": "signup", "capacity": "",
            "completion_tag_slug": tag})

    async def _stored_tag(self, slug: str, tenant_id: int | None = None):
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(
                "SELECT id, completion_tag_slug FROM forms"
                " WHERE tenant_id = $1 AND slug = $2",
                tenant_id or self.mine, slug)

    async def _redirect_message(self, response) -> str:
        """把 303 的目的地讀出來看，重導向帶的那句話才是使用者真正看到的東西。"""
        self.assertEqual(response.status_code, 303,
                         f"預期 303，拿到 {response.status_code}；後面的斷言不算數")
        target = response.headers["location"]
        body = (await self.client.get(target)).text
        return body

    # ---------------------------------------------------------- allow 面
    async def test_a_tag_from_my_own_brand_is_accepted(self):
        """先證明這條路是通的，否則所有「被擋下來」的斷言都可能只是功能壞了。"""
        response = await self._create(slug="sep-ok", tag=self.my_tag)
        self.assertEqual(response.status_code, 303)
        row = await self._stored_tag("sep-ok")
        self.assertIsNotNone(row, "自家品牌的標籤竟然建不出表單")
        self.assertEqual(row["completion_tag_slug"], self.my_tag)

    async def test_the_tag_really_gets_attached_when_someone_finishes(self):
        """allow 面走到底：建表單 → 出題 → 開放 → 顧客填完 → 標籤真的貼上去。

        只驗「slug 存進資料庫」是不夠的：那一欄存的是字串，存得進去不代表
        貼得上去——這整個缺陷的形狀就是「存進去了，然後每一份都失敗」。
        所以這條一路跑到 member_tag_links 有沒有那一列為止。
        """
        response = await self._create(slug="sep-flow", tag=self.my_tag)
        self.assertEqual(response.status_code, 303)
        form_id = (await self._stored_tag("sep-flow"))["id"]

        question_id = await forms.add_question(
            self.pool, form_id=form_id, kind=forms.SINGLE,
            prompt="要參加哪一場？", options=["上午場", "下午場"])
        async with self.pool.acquire() as conn:
            await conn.execute(page._SET_STATUS, form_id, forms.OPEN)

        member_id = await members.ensure_member(
            self.pool, tenant_id=self.mine, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")
        got = await forms.submit(self.pool, form_id=form_id, member_id=member_id,
                                 answers={str(question_id): "上午場"})

        self.assertEqual(got["status"], forms.SUBMITTED)
        self.assertTrue(got["tagged"], "填完了卻沒貼上標籤，這個功能等於不存在")
        self.assertEqual([t["slug"] for t in
                          await member_tags.tags_of(self.pool, member_id)],
                         [self.my_tag])

    async def test_the_setup_page_still_offers_my_own_brands_tags(self):
        body = (await self.client.get("/admin/form-setup")).text
        self.assertIn(self.my_tag, body, "自家標籤不在頁面上，下拉等於空的")
        self.assertIn(self.my_other_tag, body)

    async def test_the_dropdown_says_which_brand_each_tag_belongs_to(self):
        """沒有 JS 就沒辦法在切換品牌時重畫下拉（這個檔案禁止 <script>），
        所以退而求其次：每一個標籤都被歸在自己品牌的 optgroup 底下。

        這條守的是「使用者不必用猜的」。真正擋下來的是後端那道檢查，
        由下面的 deny 面負責——這兩件事要分開驗，混在一起的話，
        畫面改壞了會被後端的綠燈蓋過去。
        """
        body = (await self.client.get("/admin/form-setup")).text
        card = body.split("建立表單")[1].split("建立標籤")[0]
        select = card.split("completion_tag_slug")[1].split("</select>")[0]
        for group in select.split("<optgroup")[1:]:
            label = group.split("label='")[1].split("'")[0]
            owner = "我家品牌" if self.my_tag in group or self.my_other_tag in group \
                else "隔壁品牌" if self.their_tag in group else None
            if owner is not None:
                self.assertEqual(label, owner,
                                 f"標籤被歸到錯的品牌底下：{group[:120]}")
        self.assertIn("我家品牌", select, "下拉裡看不出標籤屬於哪個品牌")

    async def test_i_can_change_the_tag_afterwards(self):
        """建錯了不必連題目一起重建——這一條就是「只能刪掉整份重建」的解藥。"""
        await self._create(slug="sep-edit", tag=self.my_tag)
        form_id = (await self._stored_tag("sep-edit"))["id"]
        await forms.add_question(self.pool, form_id=form_id, kind=forms.TEXT,
                                 prompt="有什麼想先問的嗎？")

        response = await self.client.post(
            f"/admin/form-setup/forms/{form_id}/completion-tag",
            data={"completion_tag_slug": self.my_other_tag})
        self.assertEqual(response.status_code, 303)

        self.assertEqual((await self._stored_tag("sep-edit"))["completion_tag_slug"],
                         self.my_other_tag)
        async with self.pool.acquire() as conn:
            self.assertEqual(
                await conn.fetchval(
                    "SELECT count(*) FROM form_questions WHERE form_id = $1", form_id),
                1, "改一個標籤不該動到題目")

    async def test_i_can_change_it_back_to_no_tag_at_all(self):
        await self._create(slug="sep-clear", tag=self.my_tag)
        form_id = (await self._stored_tag("sep-clear"))["id"]
        response = await self.client.post(
            f"/admin/form-setup/forms/{form_id}/completion-tag",
            data={"completion_tag_slug": ""})
        self.assertEqual(response.status_code, 303)
        self.assertIsNone((await self._stored_tag("sep-clear"))["completion_tag_slug"])

    async def test_changing_the_tag_still_works_after_someone_has_answered(self):
        """有回覆的表單鎖的是**題目**，不是標籤。

        兩者的代價不同：改題目會讓既有答案對到一道沒有人被問過的問題，
        改標籤只影響下一個填完的人。把標籤一起鎖住，等於讓「選錯下拉」
        的唯一救法變成整份重建，而重建出來的是另一份統計。
        """
        await self._create(slug="sep-locked", tag=self.my_tag)
        form_id = (await self._stored_tag("sep-locked"))["id"]
        question_id = await forms.add_question(
            self.pool, form_id=form_id, kind=forms.SINGLE,
            prompt="哪一場？", options=["上午場", "下午場"])
        async with self.pool.acquire() as conn:
            await conn.execute(page._SET_STATUS, form_id, forms.OPEN)
        member_id = await members.ensure_member(
            self.pool, tenant_id=self.mine, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")
        await forms.submit(self.pool, form_id=form_id, member_id=member_id,
                           answers={str(question_id): "上午場"})

        response = await self.client.post(
            f"/admin/form-setup/forms/{form_id}/completion-tag",
            data={"completion_tag_slug": self.my_other_tag})
        self.assertEqual(response.status_code, 303)
        self.assertEqual((await self._stored_tag("sep-locked"))["completion_tag_slug"],
                         self.my_other_tag)

    # ----------------------------------------------------------- deny 面
    async def test_a_tag_from_another_brand_never_gets_stored(self):
        """⚠️ 突變要打的第一條：拿掉 forms._require_own_tag 的 raise，這裡必須紅。

        送的是**直接 POST**，不是從下拉選的——畫面擋得住手滑，擋不住這個。
        """
        response = await self._create(slug="sep-cross", tag=self.their_tag)
        row = await self._stored_tag("sep-cross")
        self.assertIsNone(
            row, "隔壁品牌的標籤被存進我家表單了；每一份填完都會貼標失敗，"
                 "而後台只看得到「標籤一直是空的」")
        body = await self._redirect_message(response)
        self.assertIn(self.their_tag, body,
                      "擋下來了卻不說是哪個標籤，使用者只會再選一次同一個")

    async def test_a_tag_that_exists_nowhere_never_gets_stored(self):
        """打錯字跟選錯品牌是同一種失敗（都是貼不上），所以走同一道關卡。"""
        response = await self._create(slug="sep-typo", tag="tag-that-never-existed")
        self.assertIsNone(await self._stored_tag("sep-typo"))
        self.assertEqual(response.status_code, 303)

    async def test_editing_to_another_brands_tag_is_refused_too(self):
        """⚠️ 突變要打的第二條：新的「改標籤」端點若不驗，就是同一個洞的新入口。"""
        await self._create(slug="sep-edit-cross", tag=self.my_tag)
        form_id = (await self._stored_tag("sep-edit-cross"))["id"]
        response = await self.client.post(
            f"/admin/form-setup/forms/{form_id}/completion-tag",
            data={"completion_tag_slug": self.their_tag})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            (await self._stored_tag("sep-edit-cross"))["completion_tag_slug"],
            self.my_tag, "改標籤的端點放行了隔壁品牌的標籤")

    async def test_the_form_page_never_offers_another_brands_tag(self):
        """這一頁已經知道表單屬於哪個品牌，所以它的下拉是真的過濾過的。"""
        await self._create(slug="sep-page", tag=self.my_tag)
        form_id = (await self._stored_tag("sep-page"))["id"]
        body = (await self.client.get(f"/admin/form-setup/forms/{form_id}")).text
        self.assertIn(self.my_tag, body, "自家標籤都不在，這頁的下拉是空的")
        self.assertNotIn(self.their_tag, body, "表單頁把隔壁品牌的標籤端出來了")
        self.assertNotIn(self.their_brand, body)

    async def test_a_form_already_pointing_at_a_foreign_tag_says_so_out_loud(self):
        """資料庫裡本來就有這種列（這道檢查是後補的），而他們現在唯一看得到的
        症狀是「標籤一直沒有人」。這一頁必須自己戳破它，否則沒有人會發現。

        用直接 UPDATE 造出這個狀態，而不是走建立端點——建立端點現在會擋，
        而要驗的正是「擋之前就已經存在的那些列」。
        """
        await self._create(slug="sep-legacy", tag=self.my_tag)
        form_id = (await self._stored_tag("sep-legacy"))["id"]
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE forms SET completion_tag_slug = $2 WHERE id = $1",
                form_id, self.their_tag)

        body = (await self.client.get(f"/admin/form-setup/forms/{form_id}")).text
        self.assertIn("貼不上", body, "壞掉的設定在摘要區沒有任何標記")
        self.assertIn(self.their_tag, body, "沒說是哪一個標籤壞了")
        self.assertIn("每一份填完的回覆都貼標失敗", body,
                      "沒說出後果，使用者會繼續以為是沒有人填")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
