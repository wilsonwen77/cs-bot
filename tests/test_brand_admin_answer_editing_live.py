"""多品牌管理員：登入 → 回答修訂 → 提案 → 核准（真 PostgreSQL、真 HTTP、真 cookie）。

這一刀問的不是「零件在不在」，是「一個真的人從登入到改完字，中間有沒有斷」。
形狀照 tests/test_admin_short_links_live.py：IsolatedSchemaTestCase ＋ httpx ASGI
＋ 多品牌隔離。登入不 mock actor——卡上第一條就是「管理員建 supervisor、那人登得進」。

EXTRA_MIGRATIONS：
  * 009 —— 知識修訂表（見 KnowledgePageEntryTests）
  * 007 —— admin_sessions（login 的 persist_session 會寫）
  * 014 —— must_change_password（create_user / authenticate 會讀寫）
核心遷移清單裡沒有後兩支；少了它們，「真登入」在隔離 schema 裡第一步就炸。

核准路徑會打 embedding 與 BM25：這一檔 mock embed、掛空的 FakeRetriever，
否則測到的是外部服務在不在，不是後台權限與寫入。
"""
from __future__ import annotations

import pathlib
import re
import sys
import unittest
import uuid
from unittest import mock
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import admin as page, admin_auth  # noqa: E402


class FakeTenant:
    def __init__(self, id_, name, slug):
        self.id, self.name, self.slug = id_, name, slug


class FakeTenants:
    def __init__(self, tenants):
        self._tenants = list(tenants)

    def all(self):
        return self._tenants


class FakeRetriever:
    async def build_bm25_index(self):
        return None


class BrandAdminAnswerEditingLiveTests(IsolatedSchemaTestCase):
    WHAT = "多品牌管理員登入後台、只見自家品牌、提案並核准回答修訂"
    PREFIX = "brandans"
    EXTRA_MIGRATIONS = (
        "007-admin-sessions.sql",
        "009-knowledge-change-workflow.sql",
        "014-admin-invite-first-login.sql",
    )

    async def asyncSetUp(self):
        await super().asyncSetUp()
        # 核准會走 knowledge_changes.approve → INSERT INTO kb_chunks，而那張表有
        # 一個 `vector` 欄位，型別由 public 底下的 pgvector 擴充提供。
        # IsolatedSchemaTestCase 的 search_path 刻意**只給隔離 schema**
        # （db_isolated_schema.pool_settings 的註解說明了理由：少一張表要立刻紅，
        # 不要安靜落到別處），所以照預設跑會炸 `type "vector" does not exist`。
        #
        # 照 tests/test_knowledge_changes.py:109 的既有做法補上 public，理由一字不改：
        # **測試庫（*_test）的 public 是空的，落過去只會報錯，不會碰到正式資料。**
        # 隔離 schema 仍排第一，所以本來就存在的表照樣走隔離的那一份。
        import asyncpg

        await self.pool.close()
        self.pool = await asyncpg.create_pool(
            self.dsn, min_size=1, max_size=self.POOL_MAX_SIZE,
            server_settings={"search_path": f'"{self.schema}", public'})

        stamp = uuid.uuid4().hex[:8]
        self.stamp = stamp
        # 品牌名刻意無共同子字串，assertNotIn 才不會被自家名稱誤觸。
        self.brand_a_name = f"品牌甲{stamp}"
        self.brand_b_name = f"品牌乙{stamp}"
        self.brand_a_slug = f"brandalpha{stamp}"
        self.brand_b_slug = f"brandbeta{stamp}"

        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"ans-{stamp}", f"回答修訂測試服務 {stamp}")
            self.brand_a = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                self.brand_a_slug, self.brand_a_name, sid)
            self.brand_b = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                self.brand_b_slug, self.brand_b_name, sid)

        self.admin_username = f"root{stamp}"
        self.admin_password = f"AdminPass-{stamp}-12"
        self.admin_id = await admin_auth.create_user(
            self.pool, self.admin_username, "系統管理員", "admin",
            self.admin_password, [])
        # create_user 強制 must_change_password=TRUE；本檔掛的是裸 FastAPI，
        # 沒有 main.py 的強制改密中介層。把旗標清掉，否則正式環境會先被改密頁
        # 攔住——那是另一條路，不是這一刀要驗的「回答修訂」斷點。
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE admin_users SET must_change_password=FALSE WHERE id=$1",
                self.admin_id)

        # _authed 在 settings.admin_token 未設時一律 False——具名 session 也進不去。
        # 正式環境靠 .env；這裡補一個不會撞上 session token 的值。
        self._admin_token = f"live-token-{stamp}"
        self._patches = [
            mock.patch.object(page.settings, "admin_token", self._admin_token),
            mock.patch("app.knowledge_changes.embed",
                       new=AsyncMock(return_value=[0.0] * 1024)),
        ]
        for patch in self._patches:
            patch.start()

        app = FastAPI()
        app.include_router(page.router)
        app.state.pool = self.pool
        app.state.tenants = FakeTenants([
            FakeTenant(self.brand_a, self.brand_a_name, self.brand_a_slug),
            FakeTenant(self.brand_b, self.brand_b_name, self.brand_b_slug),
        ])
        app.state.retriever = FakeRetriever()
        self.app = app
        # base_url 必須是 https。`app/admin.py:1223` 依 `PUBLIC_BASE_URL` 是不是
        # https 來決定登入 cookie 要不要標 Secure，而這台的 .env 是 https——
        # 走 http:// 的話 cookie 進得了 response.cookies（那只是在讀 Set-Cookie 標頭），
        # 但**不會被送回去**，於是每一個需要登入的端點都回 401 ADMIN_UNAUTHORIZED，
        # 看起來像登入壞了。2026-09-08 第一次跑就卡在這裡。
        #
        # 順帶一個更值得記的：`_login` 斷言 "csbot_admin" in response.cookies **通過了**，
        # 而 cookie 其實一次都沒被送回。**那條斷言證明的是「伺服器有下發」，
        # 不是「客戶端會帶著它」**——兩件事差很遠，而它讀起來像同一件。
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://brandans.test", follow_redirects=False)

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._patches:
            patch.stop()
        admin_auth._SESSIONS.clear()
        await super().asyncTearDown()

    # ------------------------------------------------------------- 幫手
    async def _login(self, username: str, password: str) -> httpx.Response:
        self.client.cookies.clear()
        response = await self.client.post(
            "/admin/login", data={"username": username, "password": password})
        self.assertEqual(response.status_code, 303, response.text[:300])
        self.assertIn("csbot_admin", response.cookies,
                      "登入成功卻沒有下發 csbot_admin cookie")
        return response

    async def _create_account(self, *, username: str, display_name: str,
                              role: str, password: str, tenant_ids: list[int]) -> None:
        """走真的 POST /admin/accounts/create。呼叫前必須已是 admin 登入態。

        `tenant_ids` 是複選欄位，要送出重複的同名欄位。**寫法只有一種能用**：
        dict 的值放 list（`{"tenant_ids": ["3", "7"]}`），httpx 會編成
        `tenant_ids=3&tenant_ids=7`。

        不能寫成 list of tuples——那條路 httpx 0.28 會判定成「你要上傳原始內容」，
        回一個 `IteratorByteStream`（同步的），於是 AsyncClient 直接拒收：
            RuntimeError: Attempted to send an sync request with an AsyncClient instance.
        錯誤訊息完全沒提到 data 的形狀，2026-09-08 第一次跑就是卡在這裡，
        七條全紅而且看起來像登入壞了。
        """
        fields: dict[str, object] = {
            "username": username,
            "display_name": display_name,
            "role": role,
            "password": password,
            "tenant_ids": [str(tid) for tid in tenant_ids],
        }
        response = await self.client.post("/admin/accounts/create", data=fields)
        self.assertEqual(response.status_code, 303, response.text[:300])
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE admin_users SET must_change_password=FALSE WHERE username=$1",
                username)

    async def _make_supervisor_for_a(self) -> tuple[str, str]:
        username = f"sup{self.stamp}"
        password = f"Supervisor-{self.stamp}-12"
        await self._login(self.admin_username, self.admin_password)
        await self._create_account(
            username=username, display_name="品牌甲主管",
            role="supervisor", password=password, tenant_ids=[self.brand_a])
        return username, password

    async def _make_agent_for_a(self) -> tuple[str, str]:
        username = f"agent{self.stamp}"
        password = f"AgentPass-{self.stamp}-12"
        await self._login(self.admin_username, self.admin_password)
        await self._create_account(
            username=username, display_name="品牌甲客服",
            role="agent", password=password, tenant_ids=[self.brand_a])
        return username, password

    async def _make_nobody(self) -> tuple[str, str]:
        username = f"nobody{self.stamp}"
        password = f"NobodyPass-{self.stamp}-12"
        await self._login(self.admin_username, self.admin_password)
        await self._create_account(
            username=username, display_name="零授權帳號",
            role="agent", password=password, tenant_ids=[])
        return username, password

    async def _propose(self, tenant_id: int, *, question: str, answer: str,
                       reason: str) -> httpx.Response:
        return await self.client.post("/admin/knowledge/propose", data={
            "tenant_id": str(tenant_id),
            "question": question,
            "answer": answer,
            "reason": reason,
            "target_chunk_id": "",
        })

    async def _request_count(self, tenant_id: int | None = None) -> int:
        async with self.pool.acquire() as conn:
            if tenant_id is None:
                return await conn.fetchval(
                    "SELECT count(*)::int FROM knowledge_change_requests")
            return await conn.fetchval(
                "SELECT count(*)::int FROM knowledge_change_requests WHERE tenant_id=$1",
                tenant_id)

    async def _latest_request(self, tenant_id: int) -> dict | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT * FROM knowledge_change_requests
                    WHERE tenant_id=$1 ORDER BY id DESC LIMIT 1""", tenant_id)
        return dict(row) if row else None

    @staticmethod
    def _empty_blocks(text: str):
        return re.findall(r"""class=['"]empty['"]>(.{0,600}?)</div>""", text, re.S)

    # ------------------------------------------------------- 1. 建帳＋登入
    async def test_1_admin_creates_a_supervisor_who_can_log_in(self):
        """壞掉時：店長帳號建不起來或登不進去，整條回答修訂路從頭就斷。"""
        username, password = await self._make_supervisor_for_a()

        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, role, is_active FROM admin_users WHERE username=$1", username)
            grants = await conn.fetch(
                "SELECT tenant_id FROM admin_user_tenants WHERE user_id=$1", row["id"])
        self.assertEqual(row["role"], "supervisor")
        self.assertTrue(row["is_active"])
        self.assertEqual({g["tenant_id"] for g in grants}, {self.brand_a},
                         "建帳時勾的品牌沒寫進 admin_user_tenants——後面的品牌牆斷言會變空話")

        login = await self._login(username, password)
        # 清過 must_change_password 之後應進總覽，不是改密頁。
        self.assertEqual(login.headers.get("location"), "/admin")

        page_resp = await self.client.get("/admin/knowledge")
        self.assertEqual(page_resp.status_code, 200, page_resp.text[:300])
        self.assertIn("回答內容管理工作台", page_resp.text)

    # ----------------------------------------------- 2. 品牌牆（讀）
    async def test_2_supervisor_sees_only_brand_a_on_knowledge_page(self):
        """壞掉時：隔壁品牌的名字／代稱出現在自家後台，等於客戶名單外洩。"""
        username, password = await self._make_supervisor_for_a()
        await self._login(username, password)
        response = await self.client.get("/admin/knowledge")
        self.assertEqual(response.status_code, 200, response.text[:300])
        body = response.text

        self.assertIn(self.brand_a_name, body, "自己的品牌沒出現——後面的 notIn 不算數")
        self.assertIn(f'value="{self.brand_a}"', body)
        self.assertNotIn(self.brand_b_name, body,
                         "隔壁品牌的顯示名稱出現在回答修訂頁")
        self.assertNotIn(self.brand_b_slug, body,
                         "隔壁品牌的代稱出現在回答修訂頁")
        self.assertNotIn(f'value="{self.brand_b}"', body)

    # ----------------------------------------------- 3. 提案落地
    async def test_3_supervisor_proposal_lands_as_pending(self):
        """壞掉時：畫面說送出了、資料庫沒列——店長以為改了，顧客仍看到舊答案。"""
        username, password = await self._make_supervisor_for_a()
        await self._login(username, password)
        before = await self._request_count(self.brand_a)

        response = await self._propose(
            self.brand_a,
            question="鞋墊要怎麼安裝？",
            answer="把鞋墊平整放入鞋內，再依 App 指示完成綁定即可。",
            reason="依產品說明書補上安裝步驟",
        )
        self.assertEqual(response.status_code, 303, response.text[:300])
        self.assertEqual(response.headers.get("location"), "/admin/knowledge")

        self.assertEqual(await self._request_count(self.brand_a), before + 1)
        row = await self._latest_request(self.brand_a)
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["tenant_id"], self.brand_a)
        self.assertEqual(row["proposer_username"], username)
        self.assertEqual(row["question"], "鞋墊要怎麼安裝？")
        self.assertIn("平整放入鞋內", row["proposed_answer"])

    # ----------------------------------------------- 4. 核准發布
    async def test_4_reviewer_can_approve_to_published(self):
        """壞掉時：提案永遠卡 pending，顧客永遠看不到已核准的新答案。"""
        username, password = await self._make_supervisor_for_a()
        await self._login(username, password)
        proposed = await self._propose(
            self.brand_a,
            question="保固怎麼計算？",
            answer="自購買日起一年內，非人為損壞可申請換新。",
            reason="依保固條款更新回答",
        )
        self.assertEqual(proposed.status_code, 303, proposed.text[:300])
        row = await self._latest_request(self.brand_a)
        self.assertEqual(row["status"], "pending")

        approved = await self.client.post(
            f"/admin/knowledge/{row['id']}/approve", data={"note": "內容正確，核准"})
        self.assertEqual(approved.status_code, 303, approved.text[:300])

        after = await self._latest_request(self.brand_a)
        self.assertEqual(after["status"], "published")
        self.assertEqual(after["reviewer_username"], username)
        self.assertIsNotNone(after["published_content"])
        self.assertIn("保固怎麼計算？", after["published_content"])

    # ----------------------------------------------- 5. 跨品牌寫入擋
    async def test_5_supervisor_cannot_propose_for_brand_b_and_nothing_is_written(self):
        """壞掉時：狀態碼 403 但列還是寫進去——隔壁品牌的知識庫被竄改。"""
        username, password = await self._make_supervisor_for_a()
        await self._login(username, password)
        before_b = await self._request_count(self.brand_b)
        before_all = await self._request_count()

        response = await self._propose(
            self.brand_b,
            question="偷改隔壁的答案？",
            answer="這段文字不該出現在任何品牌的知識庫裡。",
            reason="跨品牌寫入探測",
        )
        self.assertEqual(response.status_code, 403, response.text[:300])
        self.assertIn("ROLE_FORBIDDEN", response.text)

        self.assertEqual(await self._request_count(self.brand_b), before_b,
                         "對品牌乙的提案被回 403，但 knowledge_change_requests 還是多了一列")
        self.assertEqual(await self._request_count(), before_all,
                         "跨品牌提案被擋了，卻寫進了別的 tenant_id")

    # ----------------------------------------------- 6. agent 核准擋
    async def test_6_agent_can_propose_but_cannot_approve(self):
        """壞掉時：一般客服直接發布，繞過審核；或提案鈕也沒了，客服連建議都提不出。"""
        username, password = await self._make_agent_for_a()
        await self._login(username, password)

        listed = await self.client.get("/admin/knowledge")
        self.assertEqual(listed.status_code, 200, listed.text[:300])
        self.assertIn('action="/admin/knowledge/propose"', listed.text,
                      "agent 連提案表單都沒有——測到的就不是「能提不能核」")
        self.assertNotIn("/approve", listed.text,
                         "agent 畫面上還看得到核准鈕（按了會 403 的假出口）")

        proposed = await self._propose(
            self.brand_a,
            question="運費怎麼算？",
            answer="本島滿千免運，離島運費另計，下單前會再確認一次。",
            reason="客服依最新運費表提案",
        )
        self.assertEqual(proposed.status_code, 303, proposed.text[:300])
        row = await self._latest_request(self.brand_a)
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["proposer_username"], username)

        # 列表上仍不該出現核准表單（pending 也一樣）。
        after_list = await self.client.get("/admin/knowledge")
        self.assertNotIn(f'/admin/knowledge/{row["id"]}/approve', after_list.text)

        denied = await self.client.post(
            f"/admin/knowledge/{row['id']}/approve", data={"note": "客服想自己核"})
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(
            (await self._latest_request(self.brand_a))["status"], "pending",
            "agent 的核准被回 403，但狀態已經變成 published")

    # ----------------------------------------------- 7. 零授權空狀態
    async def test_7_account_with_no_brand_gets_empty_state_not_a_dead_form(self):
        """壞掉時：人以為頁面壞了，或填一張按了會 403 的表單——兩邊都是假出口。"""
        username, password = await self._make_nobody()
        await self._login(username, password)
        response = await self.client.get("/admin/knowledge")
        self.assertEqual(response.status_code, 200, response.text[:300])
        body = response.text

        self.assertIn("還沒有被授權任何品牌", body)
        self.assertIn("不是故障", body)
        blocks = self._empty_blocks(body)
        self.assertTrue(blocks, "抓不到空狀態區塊，下面的斷言會變成空話")
        self.assertTrue(any("不是故障" in block for block in blocks))

        self.assertNotIn('action="/admin/knowledge/propose"', body,
                         "零授權的人還看得到提案表單——送出也是 403")
        self.assertNotIn('name="tenant_id" required', body,
                         "零授權的人還拿到必填品牌下拉（一個選項都沒有）")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
