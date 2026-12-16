# -*- coding: utf-8 -*-
"""全站 CSRF 閘（C1，2026-09-13）：/admin 底下所有會改狀態的請求，來源必須是本站。

之前 79 條後台 POST 路由只有 2 條查 Origin，其餘靠 cookie SameSite=Strict。
這裡真的把請求送進 ASGI app（不是檢查字串），三種路由各試：跨站 Origin、Origin=null、
Referer 跨站 → 403 CROSS_ORIGIN_WRITE；同站 Origin、兩者都沒帶 → 不是 403（handler 之後怎麼壞是它的事）；
GET 與 /api 不歸這一層管。
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from app import admin, admin_web_bots, main  # noqa: E402
from app.admin_auth import Actor  # noqa: E402

ADMIN = Actor(4, "staff.admin", "Demo User", "admin", frozenset())
ROUTES = ("/admin/login", "/admin/handoffs/1/claim", "/admin/knowledge/1/approve", "/admin/tenants/21/settings")


class _FakeTenants:
    """沒有 lifespan 就沒有 app.state.tenants；/admin/preview 在 Origin 檢查之前會先查品牌，
    缺這個會 500 在前面、Origin 那一行根本沒跑到（本檔第一版就這樣被騙過）。"""
    def by_id(self, tenant_id):
        from types import SimpleNamespace
        return SimpleNamespace(id=int(tenant_id), slug="uttec", name="UT", allowed_origins=())   # dynamic_cors 會讀 allowed_origins

    def all(self):
        return [self.by_id(21)]


def _send(method, path, headers=None, *, cookie=True, public_base_url="", data=None):
    async def go():
        transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            # admin_web_bots 用名字匯入 actor_from_token／_authed，要各 patch 一份才打得到
            with patch.object(admin, "actor_from_token", return_value=ADMIN), \
                 patch.object(admin, "_authed", return_value=True), \
                 patch.object(admin_web_bots, "actor_from_token", return_value=ADMIN), \
                 patch.object(admin_web_bots, "_authed", return_value=True), \
                 patch.object(admin, "_public_base_url", return_value=public_base_url), \
                 patch.object(main.app.state, "tenants", _FakeTenants(), create=True):
                return await client.request(method, path, headers=headers or {},
                                            cookies={admin.COOKIE: "x"} if cookie else {},
                                            data=(data or {"x": "1"}) if method != "GET" else None)
    return asyncio.run(go())


class CrossOriginWritesAreRefused(unittest.TestCase):
    def test_a_foreign_origin_is_refused_before_any_handler_runs(self):
        for path in ROUTES:
            r = _send("POST", path, {"origin": "https://evil.example"})
            self.assertEqual(403, r.status_code, f"{path} 沒擋跨站 Origin")
            self.assertEqual("CROSS_ORIGIN_WRITE", r.json()["code"])
            self.assertEqual("ORIGIN_MISMATCH", r.json()["reason"])

    def test_origin_null_counts_as_foreign(self):
        r = _send("POST", "/admin/handoffs/1/claim", {"origin": "null"})
        self.assertEqual((403, "ORIGIN_NULL"), (r.status_code, r.json()["reason"]))

    def test_a_foreign_referer_without_origin_is_refused(self):
        r = _send("POST", "/admin/handoffs/1/claim", {"referer": "https://evil.example/page"})
        self.assertEqual((403, "REFERER_MISMATCH"), (r.status_code, r.json()["reason"]))

    def test_same_scheme_but_other_port_or_host_is_foreign(self):
        for origin in ("http://t:8080", "http://tt", "https://t"):
            r = _send("POST", "/admin/handoffs/1/claim", {"origin": origin})
            self.assertEqual(403, r.status_code, f"{origin} 應視為跨站")

    def test_a_cookie_session_with_no_verifiable_source_is_refused(self):
        """Codex：帶著後台 cookie 卻 Origin／Referer 都沒有——可能是被剝掉標頭的舊 UA／擴充／代理，fail-closed。"""
        for path in ROUTES:
            r = _send("POST", path)   # cookie=True、沒有任何來源標頭
            self.assertEqual((403, "NO_ORIGIN_WITH_COOKIE"), (r.status_code, r.json().get("reason")), path)

    def test_an_empty_referer_counts_as_present_and_wrong(self):
        r = _send("POST", "/admin/handoffs/1/claim", {"referer": ""})
        self.assertEqual((403, "REFERER_MISMATCH"), (r.status_code, r.json()["reason"]))

    def test_put_patch_delete_are_covered_too(self):
        for method in ("PUT", "PATCH", "DELETE"):
            r = _send(method, "/admin/tenants/21", {"origin": "https://evil.example"})
            self.assertEqual(403, r.status_code, f"{method} 沒被擋")
            self.assertEqual("CROSS_ORIGIN_WRITE", r.json()["code"])


class LegitimateTrafficIsNotStoppedHere(unittest.TestCase):
    def test_same_origin_passes_this_layer(self):
        for path in ROUTES:
            r = _send("POST", path, {"origin": "http://t"})
            self.assertNotEqual(403, r.status_code, f"{path} 同站被擋")
            self.assertNotIn("CROSS_ORIGIN_WRITE", r.text)

    def test_no_cookie_and_no_headers_passes_this_layer(self):
        # curl、排程（X-Admin-Token，不帶 cookie）：沒有瀏覽器自動附 cookie 就沒有 CSRF 可言
        for path in ROUTES:
            r = _send("POST", path, cookie=False)
            self.assertNotIn("CROSS_ORIGIN_WRITE", r.text, f"{path} 無 cookie 無 Origin 被擋")

    def test_the_configured_public_origin_is_accepted_when_the_host_is_rewritten(self):
        """Codex：隧道可能把 Host 改寫成內部主機名，瀏覽器送的 Origin 是公開網址——兩者都算本站。"""
        r = _send("POST", "/admin/handoffs/1/claim", {"origin": "https://ut.example"},
                  public_base_url="https://ut.example/")
        self.assertNotIn("CROSS_ORIGIN_WRITE", r.text, "設定的公開網址沒被接受")
        r = _send("POST", "/admin/handoffs/1/claim", {"origin": "https://ut.example"})
        self.assertEqual(403, r.status_code, "沒設公開網址時，別的來源不能因此放行")

    def test_only_the_admin_namespace_is_covered(self):
        r = _send("POST", "/administrator", {"origin": "https://evil.example"})
        self.assertNotIn("CROSS_ORIGIN_WRITE", r.text, "/administrator 不是 /admin 命名空間")

    def test_same_origin_referer_passes(self):
        r = _send("POST", "/admin/handoffs/1/claim", {"referer": "http://t/admin/handoffs"})
        self.assertNotIn("CROSS_ORIGIN_WRITE", r.text)

    def test_reads_and_public_api_are_not_this_layers_business(self):
        r = _send("GET", "/admin/handoffs", {"origin": "https://evil.example"})
        self.assertNotIn("CROSS_ORIGIN_WRITE", r.text)
        r = _send("POST", "/api/chat", {"origin": "https://evil.example"})
        self.assertNotIn("CROSS_ORIGIN_WRITE", r.text, "顧客端 API 由 CORS 白名單管，不歸這一層")


class LogoutIsAStateChangingGet(unittest.TestCase):
    """Codex C1 r4 Minor：/admin/logout 是會撤 session、標離線、刪 cookie 的 GET，不在 POST 閘內。
    嵌在別站的 <img>／<a> 帶的是那個站的來源：來源存在且跨站 → 不登出、導回；沒帶（書籤）→ 照舊登出。"""

    def _logout(self, headers, method="GET"):
        calls = []

        class FakeStore:
            async def mark_agent_offline(self, session):
                calls.append(("offline", session))

        async def fake_revoke(pool, token):
            calls.append(("revoke", token))

        with patch.object(main.app.state, "store", FakeStore(), create=True), \
             patch.object(main.app.state, "pool", None, create=True), \
             patch.object(admin.admin_auth, "revoke_session", fake_revoke):
            r = _send(method, "/admin/logout", headers)
        return r, calls

    def test_a_cross_site_link_does_not_log_you_out(self):
        for headers in ({"referer": "https://evil.example/page"}, {"origin": "https://evil.example"}, {"origin": "null"}):
            r, calls = self._logout(headers)
            self.assertEqual(303, r.status_code, headers)
            self.assertEqual([], calls, f"跨站來源登出了：{headers}")
            self.assertNotIn(f"{admin.COOKIE}=;", r.headers.get("set-cookie", ""), "cookie 不該被刪")

    def test_same_site_and_bookmark_logouts_still_work(self):
        for headers in ({"referer": "http://t/admin"}, {}):
            r, calls = self._logout(headers)
            self.assertEqual(303, r.status_code)
            self.assertIn(("revoke", "x"), calls, f"同站／書籤登出沒有撤 session：{headers}")

    def test_post_logout_is_covered_by_the_outer_gate(self):
        r, calls = self._logout({"origin": "https://evil.example"}, method="POST")
        self.assertEqual((403, "CROSS_ORIGIN_WRITE"), (r.status_code, r.json()["code"]))
        self.assertEqual([], calls)


class TheThreeStrictChecksShareTheTrustedOrigins(unittest.TestCase):
    """Codex C1 r2 Major：舊的三處嚴格 Origin 檢查（試問客服、自動學習、官網機器人設定）也要吃 PUBLIC_BASE_URL，
    不然隧道改寫 Host 時外層放行、內層仍回 ADMIN_ORIGIN_FORBIDDEN。它們仍維持「沒帶 Origin 不收」。"""
    # 表單欄位要齊：FastAPI 的 422 在路由本體之前，缺欄位會讓 Origin 檢查根本沒跑到。
    STRICT = (("/admin/preview", {"tenant_id": "21", "question": "你好"}),
              ("/admin/adaptive-learning/1/approve", {}),
              ("/admin/web-bots/21/save", {}))

    def test_public_origin_passes_the_strict_checks_too(self):
        for path, data in self.STRICT:
            r = _send("POST", path, {"origin": "https://ut.example"}, public_base_url="https://ut.example", data=data)
            self.assertNotEqual(403, r.status_code, f"{path} 沒吃設定的公開網址：{r.text[:160]}")
            self.assertNotIn("ADMIN_ORIGIN_FORBIDDEN", r.text)
            self.assertNotIn("CROSS_ORIGIN_WRITE", r.text)

    def test_the_strict_checks_still_require_an_origin(self):
        for path, data in self.STRICT:
            r = _send("POST", path, {"referer": "http://t/admin"}, data=data)   # 外層放行（同站 Referer），內層仍要 Origin
            self.assertIn("ADMIN_ORIGIN_FORBIDDEN", r.text, f"{path} 沒帶 Origin 竟然放行：{r.text[:160]}")

    def test_a_foreign_origin_is_still_refused_at_the_strict_checks_when_the_outer_layer_is_bypassed(self):
        from types import SimpleNamespace
        req = SimpleNamespace(headers={"origin": "https://evil.example"},
                              url=SimpleNamespace(scheme="https", netloc="ut.example"))
        with patch.object(admin, "_public_base_url", return_value="https://ut.example"):
            self.assertFalse(admin.same_origin(req))
            self.assertTrue(admin.same_origin(SimpleNamespace(headers={"origin": "https://ut.example"},
                                                             url=SimpleNamespace(scheme="https", netloc="internal:8000"))))


class PublicBaseUrlIsValidatedAtStartup(unittest.TestCase):
    """Codex C1 r2 Major：PUBLIC_BASE_URL=http://（非 loopback）會讓 cookie 不帶 Secure、跨站閘多信一個明文來源——啟動就擋。"""

    def test_https_and_loopback_http_are_fine_and_unset_is_fine(self):
        from app.config import public_base_url_problem
        for url in ("https://ut.example", "https://ut.example:8443", "http://localhost:8000", "http://127.0.0.1:8000",
                    "http://[::1]:8000", ""):   # IPv6 loopback：urlsplit().hostname 是 "::1"，不是 "[::1]"（Codex r3）
            self.assertIsNone(public_base_url_problem(url), url)

    def test_plain_http_on_a_real_host_is_refused(self):
        from app.config import public_base_url_problem
        for url in ("http://ut.example", "http://ut.example:8000", "ftp://ut.example", "ut.example"):
            self.assertIsNotNone(public_base_url_problem(url), f"{url} 應被擋")

    def test_cookie_secure_is_fail_closed(self):
        from app.config import cookie_secure_for
        self.assertTrue(cookie_secure_for("https://ut.example"))
        self.assertTrue(cookie_secure_for(""), "沒設也要 Secure（正式為預設）")
        self.assertTrue(cookie_secure_for("http://ut.example"), "非 loopback 的 http 不能因此拿掉 Secure（啟動本來就該擋）")
        self.assertFalse(cookie_secure_for("http://127.0.0.1:8000"))
        self.assertFalse(cookie_secure_for("http://[::1]:8000"), "IPv6 loopback 也是本機開發")

    def test_lifespan_refuses_to_start_on_a_bad_public_url(self):
        with patch.object(main.settings, "public_base_url", "http://ut.example"):
            with self.assertRaises(RuntimeError) as caught:
                asyncio.run(main.lifespan(main.app).__aenter__())
        self.assertIn("PUBLIC_BASE_URL", str(caught.exception))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
