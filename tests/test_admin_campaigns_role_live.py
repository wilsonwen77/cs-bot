"""群發的「看」與「做」要分開守：一般客服看得到、按不下去（真資料庫、真 HTTP）。

為什麼有這一檔（2026-09-06，T-2）：

`knowledge_changes.approve` 要求 admin 或 supervisor，而群發的 `_guard` 只檢查
登入與品牌歸屬、沒有角色。於是同品牌的一般客服改不了知識庫，卻核准得了群發——
而群發守的東西更不可逆。Codex 指出、cs-bot-71 複驗屬實。

修法是把一支 `_guard` 拆成 `_guard_view`（詳情頁）與 `_guard_act`（核准／取消／預演）。
拆開之後最容易出的錯不是「少擋」，是「多擋」：**詳情頁被角色擋住的話，一般客服連
查都查不了**——那比少一道角色檢查更直接地擋住工作。所以這裡第一條測的是 allow 面。

deny 面照 tests/test_admin_member_tags_live.py 的標準：只看 403 不夠，「擋了」與
「擋了但還是寫進去了」在狀態碼上一模一樣，資料庫那一列也要一個字都沒變。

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
from app import admin_campaigns as page, broadcast, line_messages, members, segments  # noqa: E402
from app.admin_auth import Actor  # noqa: E402


class FakeTenant:
    def __init__(self, id_, name, slug):
        self.id, self.name, self.slug = id_, name, slug


class FakeTenants:
    def __init__(self, tenants):
        self._tenants = list(tenants)

    def all(self):
        return self._tenants

    def get(self, tenant_id):
        return next((t for t in self._tenants if t.id == tenant_id), None)


class CampaignRoleTests(IsolatedSchemaTestCase):
    WHAT = "群發後台的角色關卡（一般客服看得到、核准／取消／預演按不下去）"
    PREFIX = "bc_role"
    EXTRA_MIGRATIONS = ("024-member-tags.sql", "030-broadcast-campaigns.sql")

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"role-{stamp}", f"角色關卡測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"role-{stamp}", "我家品牌", sid)
        await members.ensure_member(
            self.pool, tenant_id=self.tenant_id, channel="line",
            external_user_id="U" + uuid.uuid4().hex)
        self.campaign_id = await broadcast.create_campaign(
            self.pool, tenant_id=self.tenant_id, name="秋季保養",
            criteria=segments.Criteria(tenant_id=self.tenant_id),
            messages=line_messages.as_request(line_messages.text_message("秋季保養提醒")),
            created_by="tester")
        # 兩個人都只被授權這一個品牌，差別只在角色。品牌牆不是這一檔要驗的東西，
        # 所以刻意讓歸屬比對必過——紅了才能確定紅在角色、不是紅在品牌。
        self.agent = Actor(7, "amy", "小美", "agent", frozenset({self.tenant_id}))
        self.supervisor = Actor(8, "bob", "小明", "supervisor", frozenset({self.tenant_id}))
        self.actor = self.agent
        self._patches = [
            mock.patch.object(page, "_authed", lambda token: True),
            mock.patch.object(page, "actor_from_token", lambda token: self.actor)]
        for patch in self._patches:
            patch.start()
        app = FastAPI()
        app.include_router(page.router)
        app.state.pool = self.pool
        app.state.tenants = FakeTenants([FakeTenant(self.tenant_id, "我家品牌", "mine")])
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://campaigns.test", follow_redirects=False,
            cookies={"csbot_admin": "x"})

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._patches:
            patch.stop()
        await super().asyncTearDown()

    async def _status(self) -> str:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT status FROM broadcast_campaigns WHERE id = $1", self.campaign_id)

    # ------------------------------------------------------------- allow 面
    async def test_a_an_agent_can_still_open_the_detail_page(self):
        """拆守衛最容易出的錯是多擋。一般客服要查得到這一檔給了誰、預估多少人。"""
        response = await self.client.get(f"/admin/campaigns/{self.campaign_id}")
        self.assertEqual(response.status_code, 200,
                         f"一般客服打不開群發詳情頁：{response.status_code}——"
                         "角色檢查擋到「看」了，那比少一道檢查更直接擋住工作")
        self.assertIn("秋季保養", response.text)

    async def test_b_a_supervisor_can_approve(self):
        self.actor = self.supervisor
        response = await self.client.post(f"/admin/campaigns/{self.campaign_id}/approve")
        self.assertEqual(response.status_code, 303, response.text[:200])
        self.assertEqual(await self._status(), broadcast.APPROVED)

    # -------------------------------------------------------------- deny 面
    async def test_c_an_agent_cannot_approve_and_the_row_does_not_move(self):
        """⚠️ 這是角色關卡的 deny 面，也是突變驗證要打的那一條。

        拿掉 _guard_act 裡的角色比對，一般客服就核准得了群發，而核准是
        「送出」前的最後一道人為關卡。只斷言 403 不夠：資料庫那一列也要還是草稿。
        """
        response = await self.client.post(f"/admin/campaigns/{self.campaign_id}/approve")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(await self._status(), broadcast.DRAFT,
                         "被擋下來的核准還是把狀態改掉了")

    async def test_d_an_agent_cannot_cancel(self):
        """取消不在 Codex 原本點名的範圍，但 knowledge_changes 對 reject 同樣要求
        supervisor；群發的取消是同一種「改狀態」的動作，沒有理由放寬。"""
        response = await self.client.post(
            f"/admin/campaigns/{self.campaign_id}/cancel", data={"reason": "測試"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(await self._status(), broadcast.DRAFT)

    async def test_e_an_agent_cannot_dry_run(self):
        """預演不改活動狀態，但它會把「誰會收到」整份算出來給人看——那是名單。"""
        response = await self.client.post(
            f"/admin/campaigns/{self.campaign_id}/dry-run", data={"allow_list": ""})
        self.assertEqual(response.status_code, 403)
        async with self.pool.acquire() as conn:
            rows = await conn.fetchval(
                "SELECT count(*) FROM broadcast_deliveries WHERE campaign_id = $1",
                self.campaign_id)
        self.assertEqual(rows, 0, "被擋下來的預演還是寫了送達列")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
