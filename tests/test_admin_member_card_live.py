"""會員頁的顧客卡三欄，拿真的 PostgreSQL 與真的 HTTP 請求各跑一次（2026-09-06，T-3 之 1）。

三個安靜失敗，每個各一條測試守著：

  1. **取錯張卡。** 顧客卡是每次重算就 INSERT 一筆新的（不是 UPDATE），正式庫 118 場對話
     有 2 張以上。取到舊的那張不會報錯，只會顯示舊資料——客服照著舊身份判斷，
     沒有人會發現。這裡塞兩張卡，驗頁面拿到新的那張、而且舊的那張不在頁面上。
  2. **隔壁品牌的資料算進來。** 同一個 external_user_id 在兩個品牌是兩個顧客
     （團隊 2026-09-03 裁定）。工單數若沒帶 tenant_id，隔壁品牌那個人的工單會被加進來。
     這裡讓隔壁品牌的同名顧客有工單，驗這一頁只數自己家的。
  3. **判不出來時畫面是空的。** 空欄位跟「功能壞了」在畫面上長得一樣——同一天兩次實犯。
     驗「尚未判定」不會以原字出現，而是換成那句對每個品牌都成立的提示。

走 httpx 的 ASGI transport 而不是 TestClient：TestClient 另起事件迴圈，
asyncpg 的連線池綁在測試自己的迴圈上，混用會炸（沿用 tests/test_admin_catalog.py）。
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
from app import admin_members as page, members  # noqa: E402
from app.admin_auth import Actor  # noqa: E402
from app.store import CUSTOMER_CARD_PREFIX  # noqa: E402


class FakeTenant:
    def __init__(self, id_, name, slug):
        self.id, self.name, self.slug = id_, name, slug


class FakeTenants:
    def __init__(self, tenants):
        self._tenants = list(tenants)

    def all(self):
        return self._tenants


def _card(identity: str, interest: str, need: str) -> str:
    """跟 store._infer_customer_card 同一種格式。"""
    return CUSTOMER_CARD_PREFIX + "\n".join([
        "【顧客卡】", f"可能身份：{identity}", f"關注方向：{interest}",
        "已提供聯絡方式：否", "上次互動：第一次來訪", "曾轉人工：否", f"最近需求：{need}"])


class MemberCardTests(IsolatedSchemaTestCase):
    WHAT = "會員頁顧客卡三欄（取最新一張、品牌牆、判不出來的提示）"
    PREFIX = "membercard"
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "027-forms.sql", "039-tag-retire.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        self.uid = "U" + uuid.uuid4().hex
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"card-{stamp}", f"顧客卡測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"card-{stamp}", "我家品牌", sid)
            self.other_tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"card2-{stamp}", "隔壁品牌", sid)
        # 同一個外部 id 在兩個品牌各是一位顧客。
        self.member_id = await members.ensure_member(
            self.pool, tenant_id=self.tenant_id, channel="line", external_user_id=self.uid)
        self.other_member_id = await members.ensure_member(
            self.pool, tenant_id=self.other_tenant_id, channel="line", external_user_id=self.uid)
        # 一個沒有任何對話的會員：三欄都判不出來。
        self.blank_member_id = await members.ensure_member(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id="U" + uuid.uuid4().hex)
        async with self.pool.acquire() as conn:
            self.conv_id = await conn.fetchval(
                "INSERT INTO conversations(tenant_id, channel, external_user_id) "
                "VALUES($1,'line',$2) RETURNING id", self.tenant_id, self.uid)
            other_conv = await conn.fetchval(
                "INSERT INTO conversations(tenant_id, channel, external_user_id) "
                "VALUES($1,'line',$2) RETURNING id", self.other_tenant_id, self.uid)
            # 舊卡先進、新卡後進：id 大的是新的。
            await conn.execute(
                "INSERT INTO messages(conversation_id, role, content, model_used) "
                "VALUES($1,'system',$2,'memory-card')",
                self.conv_id, _card("通路/代理", "方案報價", "想問經銷價"))
            await conn.execute(
                "INSERT INTO messages(conversation_id, role, content, model_used) "
                "VALUES($1,'system',$2,'memory-card')",
                self.conv_id, _card("家屬/照顧者", "外出安全", "媽媽會自己跑出去"))
            # 我家：2 張工單，其中一張被催了 3 次。隔壁家同一個人：5 張工單，不該算進來。
            for count in (1, 3):
                await conn.execute(
                    "INSERT INTO handoffs(conversation_id, reason, transcript, lang, escalation_count) "
                    "VALUES($1,'user_request','顧客：轉真人','zh-TW',$2)", self.conv_id, count)
            for _ in range(5):
                await conn.execute(
                    "INSERT INTO handoffs(conversation_id, reason, transcript, lang) "
                    "VALUES($1,'user_request','隔壁家的','zh-TW')", other_conv)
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
            base_url="http://members.test", follow_redirects=False,
            cookies={"csbot_admin": "x"})

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._patches:
            patch.stop()
        await super().asyncTearDown()

    async def _page(self, member_id: int) -> str:
        response = await self.client.get(f"/admin/members/{member_id}")
        self.assertEqual(response.status_code, 200, response.text[:300])
        return response.text

    async def test_a_the_page_shows_the_newest_card_not_the_oldest(self):
        """⚠️ 突變要打的那條：ORDER BY m.id DESC 改成 ASC，這裡必須紅。"""
        text = await self._page(self.member_id)
        self.assertIn("家屬/照顧者", text)
        self.assertIn("外出安全", text)
        self.assertIn("媽媽會自己跑出去", text)
        self.assertNotIn("通路/代理", text, "拿到舊的那張卡了")
        self.assertNotIn("想問經銷價", text, "拿到舊的那張卡了")

    async def test_b_handoffs_are_counted_per_brand_with_urgings(self):
        """我家 2 張、共催 1+3=4 次。隔壁家同一個人有 5 張，一張都不能算進來。"""
        text = await self._page(self.member_id)
        self.assertIn("<b>2</b> 張工單", text)
        self.assertIn("共催 <b>4</b> 次", text)
        self.assertNotIn("<b>7</b> 張工單", text, "隔壁品牌的工單被算進來了（品牌牆漏了）")

    async def test_c_the_other_brand_sees_its_own_count_only(self):
        self.actor = Actor(8, "bob", "小明", "agent", frozenset({self.other_tenant_id}))
        text = await self._page(self.other_member_id)
        self.assertIn("<b>5</b> 張工單", text)
        self.assertNotIn("家屬/照顧者", text, "隔壁品牌看到了我家的顧客卡")

    async def test_d_an_undetermined_card_explains_itself_instead_of_showing_a_blank(self):
        """空欄位跟「功能壞了」長得一樣，所以判不出來要說出來，而且那句話不能提品牌名。"""
        text = await self._page(self.blank_member_id)
        self.assertIn(page.CARD_UNDETERMINED_HINT, text)
        self.assertNotIn("尚未判定", text, "原字面值外洩到畫面上了")
        self.assertIn("沒有轉過人工", text)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
