# -*- coding: utf-8 -*-
"""後台總覽的旅程心跳那一格：走**真的** GET /admin（真 PostgreSQL、真登入、真 cookie）。

## 為什麼一定要走真的 handler（M9）

健檢橫幅恆亮一條錯誤黃條十一天：`tests/test_health_banner.py` 一律自己傳 `root=`，
而正式站的讀取路徑（相對路徑疊在工作目錄上）從來沒有任何測試走過。總覽的測試
（tests/test_admin_overview_command_center.py）又完全不碰橫幅。
所以這一格的測試不能只測 `journey_runner.loop_status`：要讓總覽頁自己去讀
`request.app.state`，看它畫出來的是什麼。

## 這一檔驗的四件事

1. 正常時**也要有一行字**，而且不是 `notice warn`（M7、M11）——「全綠就不顯示」會讓
   迴圈死了跟一切正常再次同形。
2. 太久沒跑完一輪、或 task 已死，要變成 `notice warn`。
3. 旅程 task 是用**名字**找的，不是用 background_loops 的位置（M6）。
4. 畫面寫明限制：連線池耗盡時總覽本身打不開，這一格看不到（HB5）。
另外：只有 admin 看得到（它講的是行程級的背景引擎，跟健檢橫幅同一道牆）。

形狀照 tests/test_brand_admin_answer_editing_live.py：IsolatedSchemaTestCase ＋ httpx ASGI。
"""
from __future__ import annotations

import asyncio
import contextlib
import pathlib
import re
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest import mock

import httpx
from fastapi import FastAPI

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import admin as page, admin_auth, journey_runner  # noqa: E402


class FakeTenant:
    def __init__(self, id_, name, slug):
        self.id, self.name, self.slug = id_, name, slug


class FakeTenants:
    def __init__(self, tenants):
        self._tenants = list(tenants)

    def all(self):
        return self._tenants


BLOCK = re.compile(r"<div class='([^']*)' id='journey-heartbeat' data-state='([^']*)'>(.*?)</div>",
                   re.S)


class JourneyHeartbeatOverviewLiveTests(IsolatedSchemaTestCase):
    WHAT = "後台總覽的旅程心跳那一格（真 handler）"
    PREFIX = "hbview"
    # 總覽頁本身要查的表不在核心遷移裡；這四支是實跑一支一支補出來的（缺哪張表就紅在哪）：
    #   005 agent_presence（在線客服數）、007 admin_sessions（真登入會寫）、
    #   009 knowledge_change_requests（待審修訂數）、014 must_change_password（create_user 會讀寫）。
    EXTRA_MIGRATIONS = (
        "005-agent-presence.sql",
        "007-admin-sessions.sql",
        "009-knowledge-change-workflow.sql",
        "014-admin-invite-first-login.sql",
    )

    async def asyncSetUp(self):
        await super().asyncSetUp()
        stamp = uuid.uuid4().hex[:8]
        self.stamp = stamp
        async with self.pool.acquire() as conn:
            sid = await conn.fetchval(
                "INSERT INTO services(slug,name) VALUES($1,$2) RETURNING id",
                f"hbv-{stamp}", f"心跳總覽測試服務 {stamp}")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants(slug,name,service_id) VALUES($1,$2,$3) RETURNING id",
                f"hbv{stamp}", f"心跳品牌{stamp}", sid)

        self.admin_username = f"hbroot{stamp}"
        self.admin_password = f"AdminPass-{stamp}-12"
        admin_id = await admin_auth.create_user(
            self.pool, self.admin_username, "系統管理員", "admin", self.admin_password, [])
        self.sup_username = f"hbsup{stamp}"
        self.sup_password = f"SupPass-{stamp}-12"
        sup_id = await admin_auth.create_user(
            self.pool, self.sup_username, "品牌主管", "supervisor", self.sup_password,
            [self.tenant_id])
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE admin_users SET must_change_password=FALSE WHERE id = ANY($1::int[])",
                [admin_id, sup_id])

        self._patches = [mock.patch.object(page.settings, "admin_token", f"live-token-{stamp}")]
        for patcher in self._patches:
            patcher.start()

        app = FastAPI()
        app.include_router(page.router)
        app.state.pool = self.pool
        app.state.tenants = FakeTenants([FakeTenant(self.tenant_id, f"心跳品牌{stamp}", f"hbv{stamp}")])
        self.app = app
        # https：admin 的登入 cookie 依 PUBLIC_BASE_URL 決定要不要 Secure（見同形的 live 測試）。
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                        base_url="https://hbview.test", follow_redirects=False)
        self._tasks: list[asyncio.Task] = []

    async def asyncTearDown(self):
        for task in self._tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await self.client.aclose()
        for patcher in self._patches:
            patcher.stop()
        admin_auth._SESSIONS.clear()
        await super().asyncTearDown()

    # ------------------------------------------------------------ 幫手
    async def _login(self, username, password):
        self.client.cookies.clear()
        response = await self.client.post("/admin/login",
                                          data={"username": username, "password": password})
        self.assertEqual(response.status_code, 303, response.text[:300])

    def _alive_task(self):
        task = asyncio.create_task(asyncio.Event().wait())
        self._tasks.append(task)
        return task

    async def _dead_task(self):
        task = asyncio.create_task(asyncio.Event().wait())
        await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return task

    def _heartbeat(self, *, ok_minutes_ago: float):
        now = datetime.now(timezone.utc)
        ok = now - timedelta(minutes=ok_minutes_ago)
        return journey_runner.Heartbeat(
            interval_seconds=300, loop_started_at=ok - timedelta(hours=1),
            last_pass_started_at=ok - timedelta(seconds=3), last_pass_ok_at=ok,
            last_summary={"tenants": 4, "enrolled": 0, "planned": 0, "sent": 0, "applied": False})

    async def _overview_block(self, *, as_admin=True):
        if as_admin:
            await self._login(self.admin_username, self.admin_password)
        else:
            await self._login(self.sup_username, self.sup_password)
        response = await self.client.get("/admin")
        self.assertEqual(response.status_code, 200, response.text[:300])
        return response.text, BLOCK.search(response.text)

    # ------------------------------------------------------------ 測試
    async def test_a_healthy_loop_with_nobody_eligible_still_shows_a_line(self):
        """M7／M11／M15：正常時也要有字、而且不是警示色；0 人不是故障。"""
        self.app.state.journey_heartbeat = self._heartbeat(ok_minutes_ago=2)
        self.app.state.journey_task = self._alive_task()
        _page_html, block = await self._overview_block()
        self.assertIsNotNone(block, "總覽頁沒有旅程心跳那一格：正常時消失，死掉時就跟正常一樣")
        css, state, body = block.groups()
        self.assertEqual(state, "ok")
        self.assertNotIn("warn", css, "正常狀態用了警示色：值班的人會學會無視它")
        self.assertIn("旅程排程正常", body)
        self.assertIn("排入 0 人", body)

    async def test_the_page_states_its_own_blind_spot(self):
        """HB5：連線池耗盡時總覽本身打不開——這一格在最需要它的時候看不到，要寫出來。"""
        self.app.state.journey_heartbeat = self._heartbeat(ok_minutes_ago=2)
        self.app.state.journey_task = self._alive_task()
        _page_html, block = await self._overview_block()
        body = block.group(3)
        self.assertIn("連線池耗盡", body)
        self.assertIn("不代表旅程排程正常", body)

    async def test_a_loop_that_stopped_finishing_passes_turns_the_block_to_a_warning(self):
        self.app.state.journey_heartbeat = self._heartbeat(ok_minutes_ago=20)
        self.app.state.journey_task = self._alive_task()
        _page_html, block = await self._overview_block()
        css, state, body = block.groups()
        self.assertEqual(state, "stale")
        self.assertIn("warn", css)
        self.assertIn("太久沒有跑完一輪", body)

    async def test_the_journey_task_is_found_by_name_not_by_position(self):
        """M6：串列最後放一個永遠活著的別人的 task，旅程自己的 task 已經死了。

        用 background_loops[-1] 找的話會看到那個活著的，畫面說正常；用名字找才看得到死了。
        """
        self.app.state.journey_heartbeat = self._heartbeat(ok_minutes_ago=2)
        self.app.state.journey_task = await self._dead_task()
        self.app.state.background_loops = [self._alive_task(), self.app.state.journey_task,
                                           self._alive_task()]
        _page_html, block = await self._overview_block()
        css, state, body = block.groups()
        self.assertEqual(state, "dead")
        self.assertIn("warn", css)
        self.assertIn("已經停止", body)

    async def test_every_state_gets_the_colour_it_deserves(self):
        """Grok r1 Minor 2：只測 ok／stale／dead／missing 的話，把 stuck 或 failing 畫成綠色，
        這一檔照樣全綠。四種狀態各打一次真的總覽頁，看它掛的是哪個樣式。"""
        now = datetime.now(timezone.utc)
        cases = {
            "stuck": journey_runner.Heartbeat(
                interval_seconds=300, last_pass_ok_at=now - timedelta(minutes=40),
                last_pass_started_at=now - timedelta(minutes=35)),
            "failing": journey_runner.Heartbeat(
                interval_seconds=300, last_pass_ok_at=now - timedelta(minutes=5),
                last_pass_started_at=now - timedelta(minutes=2),
                last_error="RuntimeError", last_error_at=now - timedelta(minutes=2) + timedelta(seconds=1)),
            "running": journey_runner.Heartbeat(
                interval_seconds=300, last_pass_ok_at=now - timedelta(minutes=5),
                last_pass_started_at=now - timedelta(seconds=30)),
            "starting": journey_runner.Heartbeat(
                interval_seconds=300, last_pass_started_at=now - timedelta(seconds=30)),
        }
        want_warn = {"stuck": True, "failing": True, "running": False, "starting": False}
        await self._login(self.admin_username, self.admin_password)
        self.app.state.journey_task = self._alive_task()
        for state, heartbeat in cases.items():
            with self.subTest(state=state):
                self.app.state.journey_heartbeat = heartbeat
                response = await self.client.get("/admin")
                block = BLOCK.search(response.text)
                self.assertIsNotNone(block)
                self.assertEqual(block.group(2), state)
                self.assertEqual("warn" in block.group(1), want_warn[state],
                                 f"{state} 掛的樣式是 {block.group(1)!r}")

    async def test_no_loop_at_all_is_not_shown_as_healthy(self):
        _page_html, block = await self._overview_block()
        self.assertIsNotNone(block)
        self.assertEqual(block.group(2), "missing")
        self.assertIn("warn", block.group(1))

    async def test_only_the_admin_sees_the_block(self):
        """品牌主管看不到行程級的背景引擎狀態（跟健檢橫幅同一道牆）。"""
        self.app.state.journey_heartbeat = self._heartbeat(ok_minutes_ago=2)
        self.app.state.journey_task = self._alive_task()
        page_html, block = await self._overview_block(as_admin=False)
        self.assertIsNone(block, "品牌主管看到了旅程排程的心跳")
        self.assertNotIn("journey-heartbeat", page_html)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
