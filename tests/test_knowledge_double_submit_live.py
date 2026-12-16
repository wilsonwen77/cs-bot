# -*- coding: utf-8 -*-
"""回答修訂「核准發布」按兩次（真 PostgreSQL、真 HTTP、真登入）。

2026-09-11 團隊 回報：按「核准發布」看到一行 {"code":"REQUEST_NOT_PENDING"}。
查正式庫，#1729 在第一次按下的 20 秒內就發布成功——跳錯的是第二次送出，
而那行英文讓人以為沒發布。

守的是：
    第二次送出不會再發布一次（知識段落數不變）
    瀏覽器拿到的是中文說明＋這筆目前的狀態，不是 JSON
    API（不要 HTML 的呼叫端）照舊拿到 409 {"code": "REQUEST_NOT_PENDING"}
    knowledge_changes 丟得出來的每一個錯誤碼，都有給人看的那句話
"""
from __future__ import annotations

import ast
import pathlib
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

HTML = {"accept": "text/html,application/xhtml+xml"}
API = {"accept": "application/json"}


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


class KnowledgeDoubleSubmitLiveTests(IsolatedSchemaTestCase):
    WHAT = "回答修訂核准按兩次：不重複發布、瀏覽器看得懂"
    PREFIX = "kdouble"
    EXTRA_MIGRATIONS = (
        "007-admin-sessions.sql",
        "009-knowledge-change-workflow.sql",
        "014-admin-invite-first-login.sql",
    )

    async def asyncSetUp(self):
        await super().asyncSetUp()
        # kb_chunks 的 vector 型別在 public（理由見 test_brand_admin_answer_editing_live.py）。
        import asyncpg

        await self.pool.close()
        self.pool = await asyncpg.create_pool(
            self.dsn, min_size=1, max_size=self.POOL_MAX_SIZE,
            server_settings={"search_path": f'"{self.schema}", public'})
        stamp = uuid.uuid4().hex[:8]
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id", f"kd-{stamp}", "s")
            self.brand = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"kd{stamp}", f"品牌{stamp}", sid)
        self.username = f"root{stamp}"
        self.password = f"AdminPass-{stamp}-12"
        uid = await admin_auth.create_user(self.pool, self.username, "總管", "admin", self.password, [])
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE admin_users SET must_change_password=FALSE WHERE id=$1", uid)
        self._patches = [
            mock.patch.object(page.settings, "admin_token", f"live-token-{stamp}"),
            mock.patch("app.knowledge_changes.embed", new=AsyncMock(return_value=[0.0] * 1024)),
        ]
        for patch in self._patches:
            patch.start()
        app = FastAPI()
        app.include_router(page.router)
        app.state.pool = self.pool
        app.state.tenants = FakeTenants([FakeTenant(self.brand, f"品牌{stamp}", f"kd{stamp}")])
        app.state.retriever = FakeRetriever()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                        base_url="https://kdouble.test", follow_redirects=False)
        response = await self.client.post("/admin/login",
                                          data={"username": self.username, "password": self.password})
        self.assertEqual(response.status_code, 303, response.text[:300])
        response = await self.client.post("/admin/knowledge/propose", data={
            "tenant_id": str(self.brand), "question": "核心特色是什麼",
            "answer": "尋易定位鞋墊可以即時查看家人位置，電池一次充飽可用數天。",
            "reason": "官網產品頁", "target_chunk_id": ""})
        self.assertEqual(response.status_code, 303, response.text[:300])
        async with self.pool.acquire() as conn:
            self.request_id = await conn.fetchval(
                "SELECT id FROM knowledge_change_requests WHERE tenant_id=$1", self.brand)

    async def asyncTearDown(self):
        await self.client.aclose()
        for patch in self._patches:
            patch.stop()
        admin_auth._SESSIONS.clear()
        await super().asyncTearDown()

    async def _chunks(self) -> int:
        async with self.pool.acquire() as conn:
            return await conn.fetchval("SELECT count(*)::int FROM kb_chunks")

    async def _approve(self, headers):
        return await self.client.post(f"/admin/knowledge/{self.request_id}/approve",
                                      data={"note": ""}, headers=headers)

    async def test_first_click_publishes(self):
        before = await self._chunks()
        response = await self._approve(HTML)
        self.assertEqual(response.status_code, 303, response.text[:300])
        self.assertEqual(await self._chunks(), before + 1, "第一次核准就該發布一段")

    async def test_second_click_in_a_browser_explains_instead_of_json(self):
        await self._approve(HTML)
        after_first = await self._chunks()
        response = await self._approve(HTML)
        self.assertEqual(response.status_code, 409)
        self.assertIn("text/html", response.headers.get("content-type", ""))
        body = response.text
        self.assertIn("這筆申請已經處理過了", body)
        self.assertIn("已發布", body, "要讓人知道它其實已經發布了")
        self.assertIn(self.username, body, "處理人要看得到")
        self.assertIn(f"#{self.request_id}", body)
        self.assertNotIn('{"code"', body)
        self.assertEqual(await self._chunks(), after_first, "第二次送出不能再發布一次")

    async def test_api_callers_still_get_the_code(self):
        await self._approve(HTML)
        response = await self._approve(API)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"code": "REQUEST_NOT_PENDING"})

    async def test_reject_after_publish_also_explains(self):
        await self._approve(HTML)
        response = await self.client.post(f"/admin/knowledge/{self.request_id}/reject",
                                          data={"note": "晚了一步"}, headers=HTML)
        self.assertEqual(response.status_code, 409)
        self.assertIn("已發布", response.text)


class EveryCodeHasWordsTests(unittest.TestCase):
    def test_every_raised_code_has_a_sentence(self):
        """新增錯誤碼卻忘了寫給人看的話，瀏覽器會退回一句空泛的「沒有完成」。"""
        tree = ast.parse((ROOT / "app" / "knowledge_changes.py").read_text(encoding="utf-8"))
        raised = {node.args[0].value for node in ast.walk(tree)
                  if isinstance(node, ast.Call)
                  and getattr(node.func, "id", None) == "KnowledgeChangeError"
                  and node.args and isinstance(node.args[0], ast.Constant)}
        self.assertGreaterEqual(len(raised), 10, f"掃描器只找到 {raised}，量錯對象了")
        missing = sorted(raised - set(page._KNOWLEDGE_ERROR_TEXT))
        self.assertEqual(missing, [], f"這些錯誤碼沒有中文說明：{missing}")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
