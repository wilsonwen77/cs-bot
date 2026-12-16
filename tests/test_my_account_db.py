# -*- coding: utf-8 -*-
"""「我的帳號」頁，交給真正的 PostgreSQL 跑一次。

團隊 2026-09-10：「要有登入人員身份、設定、工作記錄、目前工作進度。」

這一頁全是「只算我的」——所以最容易錯的是**算到別人的**：
    - 別的品牌裡、剛好掛我名字的工單（我服務不到的品牌不能出現）
    - 別人的工單動作、別人的後台操作
    - 每 30 秒一筆的在線心跳（不排除的話，30 筆最近操作全是它）
    - 邀請連結的權杖（路徑本身就是鑰匙，不可以印在畫面上）

假連線對 SQL 合不合法、條件有沒有真的作用都沒有意見，所以用真的資料庫。
"""
from __future__ import annotations

import pathlib
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import db_isolated_schema  # noqa: E402

from app import admin  # noqa: E402
from app.admin_auth import Actor  # noqa: E402

NOW = datetime.now(timezone.utc)
SESSION = "11111111-1111-1111-1111-111111111111"


class MyAccountOnRealPostgresTests(db_isolated_schema.IsolatedSchemaTestCase):
    WHAT = "我的帳號頁（只算我的、只算我服務得到的品牌），"
    PREFIX = "qf_my_account"
    EXTRA_MIGRATIONS = ("005-agent-presence.sql", "041-handoff-actor-ids.sql",)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.pool.acquire() as conn:
            service_id = await conn.fetchval(
                "INSERT INTO services (slug, name) VALUES ('ut', '尋易') RETURNING id")
            self.mine = await conn.fetchval(
                "INSERT INTO tenants (service_id, slug, name) VALUES ($1, 'uttec', '有創科技') RETURNING id",
                service_id)
            self.other = await conn.fetchval(
                "INSERT INTO tenants (service_id, slug, name) VALUES ($1, 'other', '別家品牌') RETURNING id",
                service_id)
            self.me_id = await conn.fetchval(
                "INSERT INTO admin_users (username, display_name, role, password_hash)"
                " VALUES ('may', '小美', 'supervisor', 'x') RETURNING id")
            self.peer_id = await conn.fetchval(
                "INSERT INTO admin_users (username, display_name, role, password_hash)"
                " VALUES ('chiang', '阿強', 'agent', 'x') RETURNING id")

            async def ticket(tenant, who, resolved=False, ext="u"):
                conv = await conn.fetchval(
                    "INSERT INTO conversations (tenant_id, channel, external_user_id)"
                    " VALUES ($1, 'line', $2) RETURNING id", tenant, f"{ext}-{tenant}-{who}-{resolved}")
                return await conn.fetchval(
                    "INSERT INTO handoffs (conversation_id, reason, transcript, lang, created_at,"
                    " resolved_at, assigned_session_id, assigned_agent_name)"
                    " VALUES ($1, 'user_request', '顧客：你好\n', 'zh-TW', $2, $3, $4, $5) RETURNING id",
                    conv, NOW - timedelta(hours=3), NOW if resolved else None,
                    SESSION if who else None, who)

            self.h_mine_open = await ticket(self.mine, "小美")
            self.h_waiting = await ticket(self.mine, None)
            self.h_mine_done = await ticket(self.mine, "小美", resolved=True)
            self.h_other_brand = await ticket(self.other, "小美")      # 名字一樣，但我服務不到
            self.h_other_waiting = await ticket(self.other, None)

            async def event(h, actor, kind, at=NOW):
                await conn.execute(
                    "INSERT INTO handoff_events (handoff_id, actor, kind, at) VALUES ($1, $2, $3, $4)",
                    h, actor, kind, at)

            await event(self.h_mine_open, "小美", "claim")
            await event(self.h_mine_open, "小美", "reply")
            await event(self.h_mine_done, "小美", "resolve")
            await event(self.h_mine_done, "小美", "note", NOW - timedelta(days=2))
            await event(self.h_other_brand, "小美", "claim")          # 別的品牌
            await event(self.h_waiting, "阿強", "reply")              # 別人

            async def audit(uid, username, path, code=200):
                await conn.execute(
                    "INSERT INTO admin_audit_logs (user_id, username, role, action, path, status_code)"
                    " VALUES ($1, $2, 'supervisor', 'POST', $3, $4)", uid, username, path, code)

            await audit(self.me_id, "may", f"/admin/handoffs/{self.h_mine_open}/reply")
            await audit(self.me_id, "may", "/admin/knowledge/propose", 422)
            for _ in range(3):
                await audit(self.me_id, "may", "/admin/presence/heartbeat")
            await audit(self.me_id, "may", "/admin/invite/SECRET-TOKEN-abc123")
            await audit(self.peer_id, "chiang", "/admin/members/tags/peer-only")
            await conn.execute("UPDATE admin_users SET last_login_at=$2 WHERE id=$1",
                               self.me_id, NOW - timedelta(minutes=5))

    async def _presence(self, tenant, status, seconds_ago):
        # 用資料庫的 NOW()，不用檔頭的 NOW：後者是這個檔被載入那一刻。
        # 全套測試跑 12 分鐘時，「5 秒前」其實是好幾分鐘前——心跳早就過期，
        # 單獨跑綠、全套跑紅（2026-09-10 pre-commit 實犯）。
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO agent_presence (session_id, tenant_id, display_name, status, last_seen_at)"
                " VALUES (gen_random_uuid(), $1, '小美', $2, NOW() - make_interval(secs => $3))",
                tenant, status, float(seconds_ago))

    async def _render(self, actor):
        tenants = [SimpleNamespace(id=self.mine, name="有創科技"),
                   SimpleNamespace(id=self.other, name="別家品牌")]
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(
                pool=self.pool, tenants=SimpleNamespace(all=lambda: tenants))),
            cookies={})
        with patch.object(admin, "actor_from_token", return_value=actor):
            response = await admin.my_account(request, csbot_admin="x")
        self.assertEqual(200, response.status_code)
        page = response.body.decode("utf-8")
        # 只看主內容：頁首的 JavaScript 本來就寫著心跳網址，量整頁會量錯對象。
        # 2026-09-24 b987c77 起 <main> 帶了 class 屬性（<main class="admin-page">），
        # 用 "<main"（不含結尾 >）比對開頭標籤，對有無屬性都成立。
        return page[page.index("<main"):page.index("</main>")]

    def _me(self):
        return Actor(self.me_id, "may", "小美", "supervisor", frozenset({self.mine}))

    @staticmethod
    def _stat(page, label):
        m = re.search(r"<b>(\d+)</b><span>" + re.escape(label) + "</span>", page)
        assert m, f"找不到「{label}」這一格"
        return int(m.group(1))

    async def test_progress_counts_only_my_brand(self):
        page = await self._render(self._me())
        self.assertEqual(1, self._stat(page, "我手上未結案"),
                         "別的品牌裡掛我名字的工單不能算進來")
        self.assertEqual(1, self._stat(page, "等待接手（我的品牌）"))
        self.assertEqual(1, self._stat(page, "今天接手"))
        self.assertEqual(1, self._stat(page, "今天回覆"), "阿強的回覆不能算成我的")
        self.assertEqual(1, self._stat(page, "今天結案"))

    async def test_work_log_is_mine_and_in_my_brands(self):
        page = await self._render(self._me())
        self.assertIn(f"工單 #{self.h_mine_open}", page)
        self.assertIn(f"工單 #{self.h_mine_done}", page)
        self.assertNotIn(f"工單 #{self.h_other_brand}", page)
        self.assertNotIn(f"工單 #{self.h_waiting}", page, "阿強處理的工單出現在我的記錄裡")
        self.assertNotIn("別家品牌", page)

    async def test_operations_skip_heartbeats_and_hide_tokens(self):
        page = await self._render(self._me())
        self.assertIn(f"/admin/handoffs/{self.h_mine_open}/reply", page)
        self.assertIn("失敗（422）", page)
        self.assertNotIn("/admin/presence/heartbeat", page)
        self.assertNotIn("SECRET-TOKEN-abc123", page)
        self.assertIn("/admin/invite/…", page)
        self.assertNotIn("peer-only", page, "別人的後台操作出現在我的記錄裡")

    async def test_identity_and_settings(self):
        page = await self._render(self._me())
        self.assertIn("小美", page)
        self.assertIn("主管", page)
        self.assertIn("可服務的品牌</th><td>有創科技</td>", page)
        self.assertIn("href='/admin/change-password'", page)
        self.assertIn("href='/admin/logout'", page)

    async def test_basic_profile_card(self):
        """客服基本資料：姓名、帳號、角色與它能做什麼、品牌、狀態、建立與上次登入。"""
        page = await self._render(self._me())
        self.assertIn("客服基本資料", page)
        for label in ("姓名／顯示名稱", "登入帳號", "角色", "可服務的品牌",
                      "帳號狀態", "建立日期", "上次登入", "目前客服狀態"):
            self.assertIn(label, page)
        self.assertIn("啟用中", page)
        self.assertIn("不能進品牌設定與帳號管理", page, "主管要看得出自己不是總管理者")
        self.assertNotIn("上次登入</th><td>沒有紀錄", page)

    async def test_presence_is_now_not_ever(self):
        await self._presence(self.mine, "busy", 5)
        page = await self._render(self._me())
        self.assertIn("忙碌（有創科技", page)

    async def test_stale_presence_reads_offline(self):
        """關掉分頁的人留下的舊心跳不算——不然他永遠顯示在線。"""
        await self._presence(self.mine, "online", 3600)
        page = await self._render(self._me())
        self.assertIn("目前客服狀態</th><td>離線", page)

    async def test_presence_in_a_brand_i_cannot_serve_is_not_mine(self):
        await self._presence(self.other, "online", 5)
        page = await self._render(self._me())
        self.assertIn("目前客服狀態</th><td>離線", page)
        self.assertNotIn("別家品牌", page)

    async def test_no_namesake_no_warning(self):
        page = await self._render(self._me())
        self.assertNotIn("可能混了他們的", page)

    async def test_namesake_is_warned(self):
        """事件表只記名字：同名的人數字會混。至少要說出來（Codex 異質審查 2026-09-10）。"""
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO admin_users (username, display_name, role, password_hash)"
                " VALUES ('may2', '小美', 'agent', 'x')")
        page = await self._render(self._me())
        self.assertIn("另有 1 個帳號也叫「小美」", page)

    async def test_disabled_namesake_is_not_counted(self):
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO admin_users (username, display_name, role, password_hash, is_active)"
                " VALUES ('may-old', '小美', 'agent', 'x', FALSE)")
        page = await self._render(self._me())
        self.assertNotIn("可能混了他們的", page)

    async def test_admin_sees_every_brand(self):
        admin_actor = Actor(self.me_id, "may", "小美", "admin", frozenset())
        page = await self._render(admin_actor)
        self.assertIn("全部品牌（總管理者）", page)
        self.assertEqual(2, self._stat(page, "我手上未結案"), "admin 服務得到每一個品牌")

    async def test_someone_who_did_nothing_gets_humane_empty_states(self):
        nobody = Actor(None, "emergency", "緊急管理員", "agent", frozenset({self.mine}), bootstrap=True)
        page = await self._render(nobody)
        self.assertIn("還沒有你處理過的工單", page)
        self.assertIn("還沒有後台操作紀錄", page)
        self.assertNotIn("/admin/change-password", page, "緊急管理員沒有密碼可改")
        self.assertIn("系統救援權杖", page, "沒有帳號列時要說出原因，不是留白")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
