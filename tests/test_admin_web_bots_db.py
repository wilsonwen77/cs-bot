# -*- coding: utf-8 -*-
"""官網機器人設定頁（/admin/web-bots），交給真正的 PostgreSQL。

團隊 2026-09-10 想在後台改官網機器人的問候語，那一頁根本沒有欄位；2026-09-11「上面全要修」。

這一頁會寫**每一位官網訪客看到的第一句話**，所以守的是：
    權限      總管理者全部、主管只有被授權的品牌、客服進不來；別的品牌與不存在回同一種拒絕
    範圍      只改 bots.web 的 name／greeting；bots.line（團隊：保留就好）與其他設定一個字都不動
    稽核      與寫入同一個交易；稽核寫不進去就整筆不存
    並發      兩個分頁同時改，後送出的被擋下，不蓋掉前一個
    生效      存完品牌快取重載，下一位訪客就看到新說法（不用等重啟）
"""
from __future__ import annotations

import json
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import db_isolated_schema  # noqa: E402

from app import admin_web_bots  # noqa: E402
from app.admin_auth import Actor  # noqa: E402
from app.tenants import TenantRegistry  # noqa: E402

LINE_BOT = {"name": "尋易 LINE 小幫手", "greeting": "LINE 那支的開場，不能被動到"}
WEB_BOT = {"name": {"zh-TW": "有創客服小幫手"}, "greeting": {"zh-TW": "想要進一步了解我們嗎？"},
           "options": ["保留這個鍵"]}


class WebBotSettingsOnRealPostgres(db_isolated_schema.IsolatedSchemaTestCase):
    WHAT = "官網機器人設定頁（權限、只改 bots.web、稽核同交易），"
    PREFIX = "qf_web_bots"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.pool.acquire() as conn:
            service_id = await conn.fetchval(
                "INSERT INTO services (slug, name) VALUES ('ut', '尋易') RETURNING id")
            self.ut = await conn.fetchval(
                "INSERT INTO tenants (service_id, slug, name, settings) VALUES ($1, 'uttec', 'UTTEC 有創科技', $2::jsonb) RETURNING id",
                service_id, json.dumps({"bots": {"line": LINE_BOT, "web": WEB_BOT},
                                        "notify_email": "cs@example.com"}, ensure_ascii=False))
            self.other = await conn.fetchval(
                "INSERT INTO tenants (service_id, slug, name) VALUES ($1, 'other', '別家品牌') RETURNING id",
                service_id)
            self.admin_id = await conn.fetchval(
                "INSERT INTO admin_users (username, display_name, role, password_hash) VALUES ('boss', '總管', 'admin', 'x') RETURNING id")
            self.sup_id = await conn.fetchval(
                "INSERT INTO admin_users (username, display_name, role, password_hash) VALUES ('sup', '主管', 'supervisor', 'x') RETURNING id")
        self.registry = TenantRegistry(self.pool)
        await self.registry.load()
        self.admin = Actor(self.admin_id, "boss", "總管", "admin", frozenset())
        self.sup = Actor(self.sup_id, "sup", "主管", "supervisor", frozenset({self.ut}))
        self.outsider = Actor(self.sup_id, "sup2", "別家主管", "supervisor", frozenset({self.other}))
        self.agent = Actor(99, "ag", "客服", "agent", frozenset({self.ut}))

    def _request(self, path="/admin/web-bots", origin="https://ut.example"):
        headers = {"origin": origin} if origin is not None else {}
        return SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(pool=self.pool, tenants=self.registry)),
            url=SimpleNamespace(path=path, scheme="https", netloc="ut.example"),
            headers=headers, client=SimpleNamespace(host="203.0.113.9"),
            base_url="https://ut.example/", cookies={})

    async def _settings(self, tid):
        async with self.pool.acquire() as conn:
            raw = await conn.fetchval("SELECT settings FROM tenants WHERE id=$1", tid)
        return json.loads(raw) if isinstance(raw, str) else dict(raw or {})

    async def _audits(self):
        async with self.pool.acquire() as conn:
            return await conn.fetch("SELECT username, action, path FROM admin_audit_logs ORDER BY id")

    async def _page(self, actor):
        with patch.object(admin_web_bots, "actor_from_token", return_value=actor), \
             patch.object(admin_web_bots, "_authed", return_value=True):
            return await admin_web_bots.web_bots_page(self._request(), saved=0, csbot_admin="x")

    async def _save(self, actor, tid, version=None, origin="https://ut.example", **fields):
        if version is None:
            version = admin_web_bots._version(admin_web_bots._web_persona(await self._settings(tid)))
        form = {"name_zh_TW": "", "name_en": "", "name_ja": "",
                "greeting_zh_TW": "", "greeting_en": "", "greeting_ja": ""}
        form.update(fields)
        with patch.object(admin_web_bots, "actor_from_token", return_value=actor), \
             patch.object(admin_web_bots, "_authed", return_value=True):
            return await admin_web_bots.save_web_bot(
                self._request(f"/admin/web-bots/{tid}/save", origin=origin), tid, version=version,
                csbot_admin="x", **form)

    # ── 權限 ──────────────────────────────────────────────────────────
    async def test_supervisor_sees_only_granted_brand(self):
        body = (await self._page(self.sup)).body.decode("utf-8")
        self.assertIn("UTTEC 有創科技", body)
        self.assertNotIn("別家品牌", body)

    async def test_admin_sees_every_brand(self):
        body = (await self._page(self.admin)).body.decode("utf-8")
        self.assertIn("UTTEC 有創科技", body)
        self.assertIn("別家品牌", body)

    async def test_agent_is_refused(self):
        self.assertEqual(403, (await self._page(self.agent)).status_code)
        r = await self._save(self.agent, self.ut, greeting_en="hi")
        self.assertEqual(403, r.status_code)

    async def test_other_brand_and_missing_brand_get_the_same_refusal(self):
        before = await self._settings(self.ut)
        r1 = await self._save(self.outsider, self.ut, version="x", greeting_en="hijack")
        r2 = await self._save(self.outsider, 999999, version="x", greeting_en="hijack")
        self.assertEqual((403, 403), (r1.status_code, r2.status_code))
        self.assertEqual(r1.body, r2.body, "別的品牌與不存在分得出來＝可以用流水號掃品牌")
        self.assertEqual(before, await self._settings(self.ut))
        self.assertEqual([], list(await self._audits()))

    # ── 範圍與生效 ────────────────────────────────────────────────────
    async def test_save_changes_only_the_web_bot(self):
        r = await self._save(self.sup, self.ut, name_zh_TW="有創客服小幫手",
                             greeting_zh_TW="想了解我們嗎？\nWould you like to know more?",
                             greeting_en="Would you like to know more?\n想了解我們嗎？")
        self.assertEqual(303, r.status_code)
        after = await self._settings(self.ut)
        self.assertEqual(LINE_BOT, after["bots"]["line"], "LINE 那支的設定被動到了")
        self.assertEqual("cs@example.com", after["notify_email"])
        self.assertEqual(["保留這個鍵"], after["bots"]["web"]["options"], "bots.web 其他鍵被洗掉了")
        self.assertEqual("想了解我們嗎？\nWould you like to know more?", after["bots"]["web"]["greeting"]["zh-TW"])
        self.assertNotIn("ja", after["bots"]["web"]["greeting"], "留空的語言應該退回預設，不存空字串")

    async def test_registry_is_reloaded_so_visitors_see_it_now(self):
        await self._save(self.sup, self.ut, greeting_en="Hello from the new greeting")
        tenant = self.registry.by_id(self.ut)
        self.assertEqual("Hello from the new greeting", tenant.bot_greeting("web", "en"))

    async def test_input_is_cleaned(self):
        await self._save(self.sup, self.ut, name_en="  Support \n  Bot  ",
                         greeting_en="line one  \r\nline two\x07")
        web = (await self._settings(self.ut))["bots"]["web"]
        self.assertEqual("Support Bot", web["name"]["en"], "自稱不該有換行與多餘空白")
        self.assertEqual("line one\nline two", web["greeting"]["en"], "歡迎詞保留換行、去掉控制字元")

    async def test_too_long_is_rejected_not_truncated(self):
        before = await self._settings(self.ut)
        r = await self._save(self.sup, self.ut, greeting_en="x" * (admin_web_bots.MAX_GREETING + 1))
        self.assertEqual(422, r.status_code)
        self.assertEqual(before, await self._settings(self.ut))

    # ── 稽核與並發 ────────────────────────────────────────────────────
    async def test_audit_row_is_written(self):
        await self._save(self.sup, self.ut, greeting_en="audited")
        rows = [dict(r) for r in await self._audits()]
        self.assertEqual([{"username": "sup", "action": "WEB_BOT_UPDATE",
                           "path": f"/admin/web-bots/{self.ut}/save"}], rows)

    async def test_audit_failure_rolls_the_change_back(self):
        before = await self._settings(self.ut)
        broken = admin_web_bots._AUDIT_SQL.replace("admin_audit_logs", "no_such_audit_table")
        with patch.object(admin_web_bots, "_AUDIT_SQL", broken):
            with self.assertRaises(Exception):
                await self._save(self.sup, self.ut, greeting_en="should not stick")
        self.assertEqual(before, await self._settings(self.ut), "稽核失敗了設定卻存進去")

    async def test_stale_version_is_refused(self):
        stale = admin_web_bots._version(admin_web_bots._web_persona(await self._settings(self.ut)))
        await self._save(self.admin, self.ut, greeting_en="first tab")
        r = await self._save(self.sup, self.ut, version=stale, greeting_en="second tab")
        self.assertEqual(409, r.status_code)
        web = (await self._settings(self.ut))["bots"]["web"]
        self.assertEqual("first tab", web["greeting"]["en"], "後送出的分頁蓋掉了前一個")

    # ── Codex 第四輪：CSRF、重載失敗、快取並發 ────────────────────────
    async def test_cross_origin_post_is_refused(self):
        """SameSite=Strict 擋不住同站不同源；沒帶、帶 null、帶別的網域一律不收。"""
        before = await self._settings(self.ut)
        for origin in (None, "null", "https://evil.example", "http://ut.example"):
            with self.subTest(origin=origin):
                r = await self._save(self.sup, self.ut, origin=origin, greeting_en="csrf")
                self.assertEqual(403, r.status_code)
        self.assertEqual(before, await self._settings(self.ut))
        self.assertEqual([], list(await self._audits()))

    async def test_reload_failure_after_commit_is_reported_not_hidden(self):
        """已提交就是已提交：快取重載失敗時照樣導回、說清楚，不讓人以為沒存再撞 409。"""
        async def boom():
            raise RuntimeError("registry down")
        with patch.object(self.registry, "load", boom):
            r = await self._save(self.sup, self.ut, greeting_en="committed anyway")
        self.assertEqual(303, r.status_code)
        self.assertIn("stale=1", r.headers["location"])
        self.assertEqual("committed anyway", (await self._settings(self.ut))["bots"]["web"]["greeting"]["en"])
        self.assertEqual(1, len(await self._audits()))

    async def test_opening_the_stale_page_retries_the_reload(self):
        """Codex r5 Minor：原本說「稍後會自動生效」，但沒有任何東西會重試。導回來的那一下就再試一次。"""
        async def boom():
            raise RuntimeError("registry down")
        with patch.object(self.registry, "load", boom):
            await self._save(self.sup, self.ut, greeting_en="retried greeting")
        self.assertNotEqual("retried greeting", self.registry.by_id(self.ut).bot_greeting("web", "en"),
                            "前提：重載失敗時快取是舊的")
        with patch.object(admin_web_bots, "actor_from_token", return_value=self.sup), \
             patch.object(admin_web_bots, "_authed", return_value=True):
            page = await admin_web_bots.web_bots_page(self._request(), saved=self.ut, stale=1, csbot_admin="x")
        self.assertEqual("retried greeting", self.registry.by_id(self.ut).bot_greeting("web", "en"))
        self.assertIn("已儲存，下一位訪客就會看到新的說法", page.body.decode("utf-8"))
        with patch.object(self.registry, "load", boom), \
             patch.object(admin_web_bots, "actor_from_token", return_value=self.sup), \
             patch.object(admin_web_bots, "_authed", return_value=True):
            still = await admin_web_bots.web_bots_page(self._request(), saved=self.ut, stale=1, csbot_admin="x")
        self.assertIn("還在用舊的說法", still.body.decode("utf-8"), "再失敗要照實說")

    async def test_form_reads_the_database_not_the_stale_cache(self):
        """快取是舊的（重載失敗）時，重新整理拿到的表單與版本仍是資料庫最新的，可以接著改。"""
        async def boom():
            raise RuntimeError("registry down")
        with patch.object(self.registry, "load", boom):
            await self._save(self.sup, self.ut, greeting_en="newest in db")
        body = (await self._page(self.sup)).body.decode("utf-8")
        self.assertIn("newest in db", body, "表單用的是舊快取")
        r = await self._save(self.sup, self.ut, greeting_en="and again")  # 版本取自資料庫
        self.assertEqual(303, r.status_code, "快取舊了之後就再也存不進去（409 迴圈）")

    async def test_conflict_page_shows_the_latest_content(self):
        stale = admin_web_bots._version(admin_web_bots._web_persona(await self._settings(self.ut)))

        async def boom():
            raise RuntimeError("registry down")
        # 讓快取停在舊內容：衝突頁若讀快取，就看不到「first tab」。
        with patch.object(self.registry, "load", boom):
            await self._save(self.admin, self.ut, greeting_en="first tab")
        r = await self._save(self.sup, self.ut, version=stale, greeting_en="second tab")
        self.assertEqual(409, r.status_code)
        self.assertIn("first tab", r.body.decode("utf-8"), "衝突頁要換成最新內容，才能看過再改")

    async def test_registry_reloads_do_not_interleave(self):
        """兩次重載同時被觸發時要排隊：先讀到舊快照的那次不能比較晚寫回、蓋掉新的。"""
        import asyncio
        running = {"now": 0, "max": 0}
        real = self.registry._load_unlocked

        async def slow():
            running["now"] += 1
            running["max"] = max(running["max"], running["now"])
            await asyncio.sleep(0.05)
            await real()
            running["now"] -= 1
        with patch.object(self.registry, "_load_unlocked", slow):
            await asyncio.gather(self.registry.load(), self.registry.load(), self.registry.load())
        self.assertEqual(1, running["max"], "重載同時跑了不只一個")

    # ── 畫面 ──────────────────────────────────────────────────────────
    async def test_embed_snippet_builder_is_on_the_page(self):
        body = (await self._page(self.sup)).body.decode("utf-8")
        self.assertIn('data-slug="uttec"', body)
        self.assertIn("每 10～30 秒隨機小晃一下", body)
        build = admin_web_bots._embed_build()
        self.assertTrue(build, "讀不到 web/embed.js 的 BUILD")
        self.assertIn(f'data-build="{build}"', body)

    async def test_values_are_escaped(self):
        await self._save(self.sup, self.ut, name_en="<script>alert(1)</script>")
        body = (await self._page(self.sup)).body.decode("utf-8")
        self.assertNotIn("<script>alert(1)</script>", body)


class NoFlagEmojiTests(unittest.TestCase):
    """國旗取消（團隊 2026-09-12）：09-11 加過國旗，Windows 瀏覽器畫成 TW／US 字母。
    語言標籤與固定語言下拉都不准再有 regional-indicator 字元。"""
    FLAG = __import__("re").compile(r"[\U0001F1E6-\U0001F1FF]")

    def test_language_labels_have_no_flags(self):
        for code, label in admin_web_bots.LANGS:
            self.assertIsNone(self.FLAG.search(label), f"{code} 的標籤還有國旗：{label!r}")
        self.assertEqual(["繁體中文", "English", "日本語"], [label for _c, label in admin_web_bots.LANGS])

    def test_the_page_source_has_no_flags(self):
        src = pathlib.Path(admin_web_bots.__file__).read_text(encoding="utf-8")
        self.assertIsNone(self.FLAG.search(src), "admin_web_bots.py 裡還有國旗 emoji")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
