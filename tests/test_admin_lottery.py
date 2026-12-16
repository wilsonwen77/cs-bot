"""抽獎後台：每一個端點都真的被送進去跑過一次。

## 為什麼這一檔堅持「真的呼叫端點」

2026-09-05 的獨立審查抓到一個 Major：某個端點的解包參數個數寫錯，
按下去必定 500，而該檔所有測試都只在比對原始碼片段——沒有一條真的走過
那個端點，所以全綠。原始碼比對測得到「這幾個字有沒有出現」，
測不到「這段程式跑不跑得起來」，而後者才是使用者按下按鈕時遇到的東西。

所以這裡的每一條斷言只有兩種來源：

  * 真的送一個 HTTP 請求進去（httpx 的 ASGI transport，與後台同一個
    事件迴圈，所以底下接的是真的 asyncpg 連線池）；
  * 或者查資料庫、或者走 AST。

**沒有任何一條靠比對原始碼字串。** 註解與 docstring 會把
「不准做 X」的測試騙成永遠綠或永遠紅（這個專案一天內被騙過兩次），
所以要問「程式有沒有呼叫 X」時，問的是 AST 而不是字串。

## 這一檔要守的兩件事

1. **開獎只能一次。** 第二次要被擋下來，而且第一批中獎者一個都不能變。
   這條保護有兩道鎖（程式的條件式 UPDATE、資料庫的 UNIQUE），
   拿掉任何一道，這裡的測試都要變紅。
2. **每個端點自己檢查品牌。** lottery_id 是流水號，網址上改個數字就是別家的
   抽獎；建立端點的 tenant_id 更是直接從表單欄位送上來的外部輸入。
   而且「別人家的」與「根本不存在」必須回一模一樣的結果，
   否則這支端點就是一台品牌探測器。
"""
import ast
import pathlib
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from fastapi import FastAPI  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import admin_lottery, forms, lottery, member_tags, members  # noqa: E402
from app.admin_auth import Actor  # noqa: E402

SOURCE = (ROOT / "app" / "admin_lottery.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


class FakeTenant:
    """`app.state.tenants.all()` 回的東西只被用到這三個屬性。"""

    def __init__(self, tenant_id: int, name: str, slug: str):
        self.id, self.name, self.slug = tenant_id, name, slug


class FakeTenants:
    def __init__(self, items):
        self._items = list(items)

    def all(self):
        return list(self._items)


class LotteryAdminTests(IsolatedSchemaTestCase):
    """後台六個端點，接真的 PostgreSQL 跑。"""

    WHAT = "抽獎後台（清單／建立／開放截止／開獎確認／開獎）"
    PREFIX = "adminlot"
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "027-forms.sql", "035-lottery.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            service_id = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"lot-{stamp}", f"抽獎後台服務 {stamp}")
            # 兩個品牌：mine 是這位客服有授權的，other 是別人家的。
            # 兩個都真的存在，才測得出「別人家的」與「不存在」回同一個結果。
            self.mine = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"lot-mine-{stamp}", "我家品牌", service_id)
            self.other = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"lot-other-{stamp}", "別人家品牌", service_id)

        self.actor = Actor(7, "amy", "小美", "agent", frozenset({self.mine}))
        self.app = FastAPI()
        self.app.include_router(admin_lottery.router)
        self.app.state.pool = self.pool
        self.app.state.tenants = FakeTenants([
            FakeTenant(self.mine, "我家品牌", f"lot-mine-{stamp}"),
            FakeTenant(self.other, "別人家品牌", f"lot-other-{stamp}"),
        ])
        # _authed 與 actor_from_token 是 admin_lottery 在 import 時綁進來的名字，
        # 所以要換掉的是這個模組上的那兩個名字，不是 app.admin 上的。
        self._patches = [
            mock.patch.object(admin_lottery, "_authed", lambda token: bool(token)),
            mock.patch.object(admin_lottery, "actor_from_token",
                              lambda token: self.actor if token else None),
        ]
        for patch in self._patches:
            patch.start()
        self.client = AsyncClient(
            transport=ASGITransport(app=self.app), base_url="http://admin",
            follow_redirects=False, cookies={"csbot_admin": "x"})

        self.form_id = await forms.create_form(
            self.pool, tenant_id=self.mine, slug=f"entry-{stamp}",
            title="抽獎報名表", kind=forms.SIGNUP)
        self.question_id = await forms.add_question(
            self.pool, form_id=self.form_id, kind=forms.SINGLE,
            prompt="你想抽哪一個獎？", options=["A 獎", "B 獎"], required=True)
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE forms SET status='open' WHERE id=$1", self.form_id)
        self.stamp = stamp

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._patches:
            patch.stop()
        await super().asyncTearDown()

    # ------------------------------------------------------------ 造資料

    async def _member(self, tenant_id: int | None = None) -> int:
        return await members.ensure_member(
            self.pool, tenant_id=tenant_id or self.mine, channel="line",
            external_user_id=f"U{uuid.uuid4().hex}")

    async def _lottery(self, *, tenant_id: int | None = None, winner_count: int = 2,
                       require_tag_slug: str | None = None,
                       opens_at=None, closes_at=None, form_id=None) -> int:
        tenant_id = tenant_id or self.mine
        if form_id is None and tenant_id != self.mine:
            # 別人家的抽獎要綁別人家的表單，否則 create_lottery 的同品牌檢查會擋下。
            form_id = await forms.create_form(
                self.pool, tenant_id=tenant_id, slug=f"other-{uuid.uuid4().hex[:6]}",
                title="別人家的報名表", kind=forms.SIGNUP)
        return await lottery.create_lottery(
            self.pool, tenant_id=tenant_id, slug=f"draw-{uuid.uuid4().hex[:6]}",
            name="秋季感謝祭抽獎", prize="足弓量測體驗券", winner_count=winner_count,
            entry_form_id=form_id or self.form_id, require_tag_slug=require_tag_slug,
            opens_at=opens_at, closes_at=closes_at, created_by="setup")

    async def _enter(self, lottery_id: int, count: int) -> list[int]:
        ids = []
        for _ in range(count):
            member_id = await self._member()
            await lottery.enter(self.pool, lottery_id=lottery_id, member_id=member_id,
                                answers={str(self.question_id): "A 獎"})
            ids.append(member_id)
        return ids

    async def _status(self, lottery_id: int) -> str:
        async with self.pool.acquire() as conn:
            return await conn.fetchval("SELECT status FROM lotteries WHERE id=$1",
                                       lottery_id)

    async def _draw_rows(self, lottery_id: int) -> int:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT count(*) FROM lottery_draws WHERE lottery_id=$1", lottery_id)

    async def _winner_ids(self, lottery_id: int) -> list[int]:
        async with self.pool.acquire() as conn:
            return [r["member_id"] for r in await conn.fetch(
                "SELECT member_id FROM lottery_winners WHERE lottery_id=$1"
                " ORDER BY rank", lottery_id)]

    async def _open_and_close(self, lottery_id: int, entrants: int = 5) -> list[int]:
        await self.client.post(f"/admin/lottery/{lottery_id}/status",
                               data={"status": lottery.OPEN})
        ids = await self._enter(lottery_id, entrants)
        await self.client.post(f"/admin/lottery/{lottery_id}/status",
                               data={"status": lottery.CLOSED})
        return ids

    async def _draw_through_the_ui(self, lottery_id: int):
        """走完人真的會走的兩步：先看確認頁，再送出確認頁上的那份表單。"""
        async with self.pool.acquire() as conn:
            slug = await conn.fetchval("SELECT slug FROM lotteries WHERE id=$1",
                                       lottery_id)
        confirm = await self.client.get(f"/admin/lottery/{lottery_id}/draw")
        drawn = await self.client.post(
            f"/admin/lottery/{lottery_id}/draw",
            data={"understood": "yes", "slug": slug})
        return confirm, drawn

    # -------------------------------------------------- 每個端點真的跑一次

    async def test_the_list_page_renders_with_a_real_lottery_on_it(self):
        """GET /admin/lottery。這一條就是那個 Major 的護欄：
        端點跑不跑得起來，只有真的送一個請求進去才知道。"""
        mine = await self._lottery()
        response = await self.client.get("/admin/lottery")
        self.assertEqual(response.status_code, 200, response.text[:400])
        self.assertIn("秋季感謝祭抽獎", response.text)

        # 別人家的抽獎不可以出現在我的清單裡。
        #
        # 判斷依據是**抽獎編號**而不是「名字出現幾次」：兩筆測試資料同名，
        # 而同一列本來就會把名字印在標題與按鈕上不只一次，所以數字串
        # 分不出「別家的漏進來了」與「自家那筆印了兩次」——那正是第一版
        # 這條測試紅掉的原因，它紅的不是它想守的那件事。
        theirs = await self._lottery(tenant_id=self.other)
        response = await self.client.get("/admin/lottery")
        self.assertIn(f"/admin/lottery/{mine}/", response.text,
                      "自家的抽獎不見了")
        self.assertNotIn(f"/admin/lottery/{theirs}/", response.text,
                         "清單把別家品牌的抽獎也列出來了")

    async def test_creating_a_lottery_through_the_form_really_writes_one(self):
        """POST /admin/lottery/create。斷言查資料庫，不看畫面上寫了什麼。"""
        slug = f"new-{self.stamp}"
        response = await self.client.post("/admin/lottery/create", data={
            "tenant_id": str(self.mine), "slug": slug, "name": "冬季抽獎",
            "prize": "保養組", "winner_count": "3",
            "entry_form_id": str(self.form_id), "require_tag_slug": "",
            "opens_at": "", "closes_at": ""})
        self.assertEqual(response.status_code, 303, response.text[:400])
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT tenant_id, status, winner_count, require_tag_slug,"
                " opens_at, entry_form_id FROM lotteries WHERE slug=$1", slug)
        self.assertIsNotNone(row, "端點回了 303，但資料庫裡沒有這一場抽獎")
        self.assertEqual(row["tenant_id"], self.mine)
        self.assertEqual(row["winner_count"], 3)
        self.assertEqual(row["entry_form_id"], self.form_id)
        # 建出來一定是草稿：建立的當下獎品說明還沒寫完，這時若已經能收報名，
        # 先看到連結的人會用一份半套設定參加。
        self.assertEqual(row["status"], lottery.DRAFT)
        # 畫面上留白的意思是「不限」，不是「空字串」——
        # 空字串的資格標籤會被 create_lottery 當成打錯的設定而拒絕。
        self.assertIsNone(row["require_tag_slug"])
        self.assertIsNone(row["opens_at"])

    async def test_the_detail_page_renders_before_and_after_the_draw(self):
        """GET /admin/lottery/{id}。開獎前後是兩條不同的分支，兩條都要跑過。"""
        lottery_id = await self._lottery()
        before = await self.client.get(f"/admin/lottery/{lottery_id}")
        self.assertEqual(before.status_code, 200, before.text[:400])
        self.assertIn("還沒開獎", before.text)

        await self._open_and_close(lottery_id)
        await self._draw_through_the_ui(lottery_id)
        after = await self.client.get(f"/admin/lottery/{lottery_id}")
        self.assertEqual(after.status_code, 200, after.text[:400])
        self.assertIn("中獎名單", after.text)

    async def test_the_status_endpoint_opens_and_closes_for_real(self):
        """POST /admin/lottery/{id}/status。斷言的是資料庫裡的狀態。"""
        lottery_id = await self._lottery()
        await self.client.post(f"/admin/lottery/{lottery_id}/status",
                               data={"status": lottery.OPEN})
        self.assertEqual(await self._status(lottery_id), lottery.OPEN)
        await self.client.post(f"/admin/lottery/{lottery_id}/status",
                               data={"status": lottery.CLOSED})
        self.assertEqual(await self._status(lottery_id), lottery.CLOSED)

    async def test_the_status_endpoint_refuses_to_be_used_as_a_draw_button(self):
        """開獎要走它自己的兩步端點。

        少了這一條，把 status 改成 'drawn' 就繞過了整套二次確認——
        而那正是「不可逆的動作不能跟可逆的動作長得一樣」這個設計的全部意義。
        """
        lottery_id = await self._lottery()
        await self._open_and_close(lottery_id)
        response = await self.client.post(f"/admin/lottery/{lottery_id}/status",
                                          data={"status": lottery.DRAWN})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(await self._status(lottery_id), lottery.CLOSED,
                         "用 status 端點就把抽獎開掉了")
        self.assertEqual(await self._draw_rows(lottery_id), 0)

    async def test_the_confirm_page_writes_absolutely_nothing(self):
        """GET /admin/lottery/{id}/draw 只是預演，一列都不能寫。

        這一條的價值在於：確認頁若不小心真的抽了，畫面看起來完全正常
        （它本來就會顯示人數），要等到有人按下「確定開獎」被拒絕才會發現。
        """
        lottery_id = await self._lottery()
        await self._open_and_close(lottery_id, entrants=4)
        response = await self.client.get(f"/admin/lottery/{lottery_id}/draw")
        self.assertEqual(response.status_code, 200, response.text[:400])
        self.assertIn("不可逆", response.text, "確認頁沒有把「按下去就定案」講清楚")
        self.assertEqual(await self._draw_rows(lottery_id), 0, "確認頁真的抽了")
        self.assertEqual(await self._status(lottery_id), lottery.CLOSED)

    async def test_drawing_through_the_ui_writes_winners_and_a_snapshot(self):
        """POST /admin/lottery/{id}/draw。開完之後四個問題都要答得出來。"""
        lottery_id = await self._lottery(winner_count=2)
        entrant_ids = await self._open_and_close(lottery_id, entrants=5)
        _confirm, drawn = await self._draw_through_the_ui(lottery_id)
        self.assertEqual(drawn.status_code, 303, drawn.text[:400])

        async with self.pool.acquire() as conn:
            draw = await conn.fetchrow(
                "SELECT drawn_by, method, entrant_count, winner_count"
                " FROM lottery_draws WHERE lottery_id=$1", lottery_id)
        self.assertIsNotNone(draw, "端點回了 303，但資料庫裡沒有開獎紀錄")
        self.assertEqual(draw["entrant_count"], 5)   # 誰參加了
        self.assertEqual(draw["winner_count"], 2)    # 誰中獎
        self.assertEqual(draw["method"], lottery.METHOD)   # 怎麼抽的
        # 誰按的。少了它，事後沒有人負責得起這一次開獎。
        self.assertEqual(draw["drawn_by"], "amy")
        winners = await self._winner_ids(lottery_id)
        self.assertEqual(len(winners), 2)
        self.assertTrue(set(winners) <= set(entrant_ids),
                        "中獎者不在參加者名單裡")
        self.assertEqual(await self._status(lottery_id), lottery.DRAWN)

    # ------------------------------------------------ 這一刀的靈魂：只能一次

    async def test_the_same_lottery_cannot_be_drawn_twice_through_the_ui(self):
        """開獎只能一次，而且第一批中獎者一個都不能變。

        這是本檔最重要的一條。開兩次等於有兩批中獎者，而第一批可能已經被
        通知了——到那一步撤回哪一批都會得罪人。
        突變驗證就是拿這條開刀：把 `lottery._CLAIM_DRAW` 的
        `drawn_at IS NULL` 拿掉，這一條必須變紅。
        """
        lottery_id = await self._lottery(winner_count=2)
        await self._open_and_close(lottery_id, entrants=6)
        await self._draw_through_the_ui(lottery_id)
        first = await self._winner_ids(lottery_id)
        self.assertEqual(len(first), 2)

        _again_confirm, again = await self._draw_through_the_ui(lottery_id)
        self.assertEqual(again.status_code, 303)
        self.assertEqual(await self._draw_rows(lottery_id), 1,
                         "同一場抽獎開出了第二次開獎紀錄")
        self.assertEqual(await self._winner_ids(lottery_id), first,
                         "第二次開獎把中獎名單換掉了")

    async def test_the_confirm_page_redirects_once_the_lottery_is_drawn(self):
        """開過的場次不該再看到確認頁——那顆按鈕按下去註定被拒絕，
        而讓人按一顆註定失敗的按鈕，比不給他按更難懂。"""
        lottery_id = await self._lottery()
        await self._open_and_close(lottery_id)
        await self._draw_through_the_ui(lottery_id)
        response = await self.client.get(f"/admin/lottery/{lottery_id}/draw")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"],
                         f"/admin/lottery/{lottery_id}")

    async def test_a_draw_without_the_confirmation_checkbox_does_nothing(self):
        """POST 是誰都能自己發的，所以「人真的看過那句警語」需要一個證據。"""
        lottery_id = await self._lottery()
        await self._open_and_close(lottery_id)
        async with self.pool.acquire() as conn:
            slug = await conn.fetchval("SELECT slug FROM lotteries WHERE id=$1",
                                       lottery_id)
        response = await self.client.post(f"/admin/lottery/{lottery_id}/draw",
                                          data={"slug": slug})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(await self._draw_rows(lottery_id), 0,
                         "沒有勾確認就抽了")
        self.assertEqual(await self._status(lottery_id), lottery.CLOSED)

    async def test_a_confirmation_meant_for_another_lottery_is_refused(self):
        """一份為別場抽獎開著的分頁重送出去，不可以抽到這一場。
        抽錯場沒有回頭路，所以確認表單要帶著它是為哪一場產生的證據。"""
        target = await self._lottery()
        await self._open_and_close(target)
        response = await self.client.post(
            f"/admin/lottery/{target}/draw",
            data={"understood": "yes", "slug": "someone-elses-slug"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(await self._draw_rows(target), 0,
                         "用別場抽獎的確認表單就把這一場抽掉了")

    # ---------------------------------------------------------- 品牌牆

    async def test_every_id_addressed_endpoint_refuses_another_brands_lottery(self):
        """越權測試。突變驗證的第二刀就拿這條開刀：
        把某個端點的 `_allowed` 檢查拿掉，這一條必須變紅。"""
        stranger = await self._lottery(tenant_id=self.other)
        for method, path in (
                ("GET", f"/admin/lottery/{stranger}"),
                ("POST", f"/admin/lottery/{stranger}/status"),
                ("GET", f"/admin/lottery/{stranger}/draw"),
                ("POST", f"/admin/lottery/{stranger}/draw")):
            with self.subTest(endpoint=path, method=method):
                response = await (self.client.get(path) if method == "GET"
                                  else self.client.post(path, data={
                                      "status": lottery.OPEN, "understood": "yes",
                                      "slug": "x"}))
                self.assertEqual(response.status_code, 403, response.text[:200])
                self.assertIn("ROLE_FORBIDDEN", response.text)
        # 別人家的抽獎完全沒有被動到。
        self.assertEqual(await self._status(stranger), lottery.DRAFT)
        self.assertEqual(await self._draw_rows(stranger), 0)

    async def test_a_missing_lottery_looks_exactly_like_someone_elses(self):
        """分得出來的話，這個端點就變成「用編號掃出別家品牌有哪些抽獎」的工具。"""
        stranger = await self._lottery(tenant_id=self.other)
        missing = stranger + 100000
        theirs = await self.client.get(f"/admin/lottery/{stranger}")
        nobodys = await self.client.get(f"/admin/lottery/{missing}")
        self.assertEqual(theirs.status_code, nobodys.status_code)
        self.assertEqual(theirs.text, nobodys.text)

    async def test_creating_under_another_brand_is_refused(self):
        """建立端點的 tenant_id 是使用者送上來的外部輸入。"""
        slug = f"stolen-{self.stamp}"
        response = await self.client.post("/admin/lottery/create", data={
            "tenant_id": str(self.other), "slug": slug, "name": "偷來的抽獎",
            "prize": "獎", "winner_count": "1",
            "entry_form_id": str(self.form_id)})
        self.assertEqual(response.status_code, 303)
        async with self.pool.acquire() as conn:
            self.assertIsNone(
                await conn.fetchval("SELECT id FROM lotteries WHERE slug=$1", slug),
                "替別人家品牌建出了一場抽獎")

    async def test_an_anonymous_visitor_never_reaches_any_endpoint(self):
        """沒登入的人在碰到資料之前就要被擋下來。"""
        lottery_id = await self._lottery()
        async with AsyncClient(transport=ASGITransport(app=self.app),
                               base_url="http://admin",
                               follow_redirects=False) as anonymous:
            for method, path in (
                    ("GET", "/admin/lottery"),
                    ("POST", "/admin/lottery/create"),
                    ("GET", f"/admin/lottery/{lottery_id}"),
                    ("POST", f"/admin/lottery/{lottery_id}/status"),
                    ("GET", f"/admin/lottery/{lottery_id}/draw"),
                    ("POST", f"/admin/lottery/{lottery_id}/draw")):
                with self.subTest(endpoint=path):
                    response = await (anonymous.get(path) if method == "GET"
                                      else anonymous.post(path, data={}))
                    self.assertEqual(response.status_code, 200)
                    self.assertIn("password", response.text.lower())
        self.assertEqual(await self._draw_rows(lottery_id), 0)

    # ------------------------------------------- 清單的人數不可以跟開獎不一樣

    async def test_the_listed_entrant_count_matches_what_the_draw_would_use(self):
        """清單顯示「報名 50 人」而開獎說「從 43 人裡抽」，
        沒有人分得出是哪一邊算錯了——而那正是抽獎最不能出現的疑問。

        `admin_lottery._LIST` 的那段子查詢是 `lottery._ENTRANTS` 的翻版，
        這一條就是把兩邊釘在一起：任何一邊改了條件而另一邊沒跟上，就變紅。
        條件挑的是最容易漏掉的三種——期間外、候補、沒有資格標籤。
        """
        now = datetime.now(timezone.utc)
        tag_slug = f"vip-{uuid.uuid4().hex[:6]}"
        await member_tags.create_tag(
            self.pool, tenant_id=self.mine, slug=tag_slug, name="VIP")
        lottery_id = await self._lottery(
            require_tag_slug=tag_slug,
            opens_at=now - timedelta(hours=1), closes_at=now + timedelta(hours=1))
        await self.client.post(f"/admin/lottery/{lottery_id}/status",
                               data={"status": lottery.OPEN})

        # 有標籤、期間內 → 算數
        for _ in range(3):
            member_id = await self._member()
            await member_tags.attach(self.pool, member_id=member_id,
                                     tag_slug=tag_slug, source="test")
            await lottery.enter(self.pool, lottery_id=lottery_id, member_id=member_id,
                                answers={str(self.question_id): "A 獎"})
        # 沒有標籤 → 不算
        for _ in range(2):
            member_id = await self._member()
            await lottery.enter(self.pool, lottery_id=lottery_id, member_id=member_id,
                                answers={str(self.question_id): "A 獎"})
        # 有標籤但回覆時間落在活動期間之外 → 不算
        late_member = await self._member()
        await member_tags.attach(self.pool, member_id=late_member,
                                 tag_slug=tag_slug, source="test")
        await lottery.enter(self.pool, lottery_id=lottery_id, member_id=late_member,
                            answers={str(self.question_id): "A 獎"})
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE form_responses SET submitted_at = $2"
                " WHERE form_id=$1 AND member_id=$3",
                self.form_id, now - timedelta(days=5), late_member)

        expected = len(await lottery.entrants(self.pool, lottery_id))
        async with self.pool.acquire() as conn:
            listed = [dict(r) for r in await conn.fetch(
                admin_lottery._LIST, [self.mine])]
        mine_row = next(r for r in listed if r["id"] == lottery_id)
        self.assertEqual(mine_row["entrants"], expected,
                         "清單的報名人數與開獎會用的人數不一樣")
        self.assertEqual(expected, 3)


class NoNotifyButtonTests(unittest.TestCase):
    """後台不可以長出「通知中獎者」。

    看的是 AST，不是字串：檔頭本來就在解釋「為什麼這裡不送訊息」，
    用字串比對的話這條測試會被那句解釋騙成永遠綠或永遠紅
    （這個專案一天內被同型的坑騙過兩次）。
    """

    def _imported_modules(self) -> set[str]:
        names = set()
        for node in ast.walk(TREE):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    names.add(node.module.split(".")[0])
                names.update(alias.name for alias in node.names)
        return names

    def test_nothing_that_can_send_a_message_is_even_imported(self):
        """不是靠自律不送，是沒有東西可以送——沿用 app/lottery.py 自己的作法。"""
        # `line_messages` 與 `campaign_handoff` 不在禁區裡，理由不同但都成立：
        #
        #   line_messages 只把文字組成 LINE 的訊息物件，它沒有任何送出的能力
        #   ——組一份稿子跟寄出去是兩件事。
        #   campaign_handoff 建的是**草稿**，而草稿還要走完審核、明確的
        #   allow_list 與狀態檢查才送得出去；它自己也有測試盯著不准呼叫
        #   send_campaign 或 approve。
        #
        # 真正要擋的是「能把訊息送到顧客手上」的那幾支。禁區列得太寬的代價
        # 是下一個人為了加一顆合理的按鈕，把整條護欄拆掉——那比放行一個
        # 無害的 import 危險得多。
        for forbidden in ("broadcast_sender", "notify", "journey_runner",
                          "journeys"):
            self.assertNotIn(forbidden, self._imported_modules(),
                             f"後台 import 了 {forbidden}，中獎名單旁邊遲早會長出一顆通知鈕")

    def test_the_draw_is_the_only_place_that_passes_apply_true(self):
        """apply=True 只准出現在開獎那一支函式裡。

        別的地方冒出 apply=True，最可能的意思是有人把預演改成了真的做——
        而預演正是這個後台在按下開獎之前唯一能走到的地方。
        """
        for node in ast.walk(TREE):
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            if node.name == "draw_now":
                continue
            for inner in ast.walk(node):
                if not isinstance(inner, ast.Call):
                    continue
                for keyword in inner.keywords:
                    if keyword.arg == "apply":
                        self.assertNotEqual(
                            getattr(keyword.value, "value", None), True,
                            f"{node.name} 第 {inner.lineno} 行傳了 apply=True")

    def test_every_endpoint_is_actually_registered_on_the_router(self):
        """護欄的護欄：上面那些測試若因為路由沒掛上而收到 404，
        它們仍然可能因為斷言太寬鬆而綠掉。這裡直接數路由。"""
        registered = {(sorted(route.methods)[0], route.path)
                      for route in admin_lottery.router.routes}
        self.assertEqual(registered, {
            ("GET", "/admin/lottery"),
            ("POST", "/admin/lottery/create"),
            ("GET", "/admin/lottery/{lottery_id}"),
            ("POST", "/admin/lottery/{lottery_id}/status"),
            ("GET", "/admin/lottery/{lottery_id}/draw"),
            ("POST", "/admin/lottery/{lottery_id}/draw"),
            # 建立通知草稿。它不送訊息——貼標之後在分眾群發建一份草稿，
            # 而草稿仍要走完審核、明確的 allow_list 與狀態檢查才送得出去。
            # 登記在這裡是刻意的：新增端點必須被顯式寫下來，
            # 否則「後台不會送訊息」這句話會在某次改版後安靜地不再成立。
            ("POST", "/admin/lottery/{lottery_id}/notify-draft"),
        })


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
