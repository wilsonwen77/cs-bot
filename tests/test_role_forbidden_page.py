# -*- coding: utf-8 -*-
"""被擋在門外的人，要知道伺服器眼中的自己是誰。

團隊 2026-09-10：「就算是總管理者權限，點進這兩頁（服務與品牌／品牌管理）
還是回傳 {"code":"ROLE_FORBIDDEN"}。」

查下來：
    - 真正 role == "admin" 的身分會通過 `admin_audit_trail` 那一層；
    - 正式站當時唯一有效的後台登入是 uttec.agent1（supervisor），
      wilson.admin 兩天內沒有任何有效 session；
    - 而舊的 403 只有一行 JSON，**在寫稽核之前就返回**——被擋的那一刻
      伺服器認為你是誰，事後沒有任何地方查得到。

所以這一份守的是「錯誤要自己說出答案」：
    admin              → 不被這一層擋（不是 403）
    非 admin＋瀏覽器   → 一頁人話：你是誰、這頁要什麼、登出重登的連結
    非 admin＋API      → 仍是 JSON、code 不變（呼叫端靠它判斷），多一段 detail
    每一次被擋         → 留一行 log，下次有證據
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

from app import admin, main  # noqa: E402
from app.admin_auth import Actor  # noqa: E402

ADMIN = Actor(4, "wilson.admin", "團隊 Wen", "admin", frozenset())
SUPERVISOR = Actor(9, "uttec.agent1", "uttec.agent1", "supervisor", frozenset({21}))
AGENT = Actor(6, "ut.agent", "UT 客服人員", "agent", frozenset({21}))
HTML_ACCEPT = {"accept": "text/html,application/xhtml+xml,*/*;q=0.8"}


def _get(actor, path, headers=None):
    async def go():
        # raise_app_exceptions=False：admin 會一路走進 handler，而測試裡沒有連線池，
        # handler 自己會壞成 500——那正是「這一層沒擋他」的證據。
        transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            with patch.object(admin, "actor_from_token", return_value=actor), \
                 patch.object(admin, "_authed", return_value=True):
                return await client.get(path, headers=headers or {},
                                        cookies={admin.COOKIE: "x"})
    return asyncio.run(go())


class AdminIsNotStoppedHere(unittest.TestCase):
    def test_admin_passes_both_pages(self):
        for path in ("/admin/services", "/admin/tenants"):
            r = _get(ADMIN, path, HTML_ACCEPT)
            self.assertNotEqual(r.status_code, 403, f"admin 在 {path} 被擋了")
            self.assertNotIn("ROLE_FORBIDDEN", r.text)
            self.assertNotIn("需要總管理者權限", r.text)


class BrowserGetsAPageThatNamesYou(unittest.TestCase):
    def test_supervisor_sees_who_the_server_thinks_they_are(self):
        r = _get(SUPERVISOR, "/admin/tenants", HTML_ACCEPT)
        self.assertEqual(r.status_code, 403)
        self.assertIn("text/html", r.headers["content-type"])
        self.assertIn("uttec.agent1", r.text)
        self.assertIn("supervisor", r.text)
        self.assertIn("需要總管理者權限", r.text)

    def test_page_offers_the_way_out(self):
        r = _get(SUPERVISOR, "/admin/services", HTML_ACCEPT)
        self.assertIn("href='/admin/logout'", r.text)
        self.assertIn("href='/admin/handoffs'", r.text)

    def test_agent_is_stopped_too(self):
        r = _get(AGENT, "/admin/tenants", HTML_ACCEPT)
        self.assertEqual(r.status_code, 403)
        self.assertIn("ut.agent", r.text)

    def test_display_name_is_escaped(self):
        sneaky = Actor(9, "x", "<script>alert(1)</script>", "supervisor", frozenset())
        r = _get(sneaky, "/admin/tenants", HTML_ACCEPT)
        self.assertNotIn("<script>alert(1)</script>", r.text)
        self.assertIn("&lt;script&gt;", r.text)


class ApiCallersKeepTheirCode(unittest.TestCase):
    def test_no_html_accept_still_gets_json(self):
        r = _get(SUPERVISOR, "/admin/tenants", {"accept": "application/json"})
        self.assertEqual(r.status_code, 403)
        body = r.json()
        self.assertEqual(body["code"], "ROLE_FORBIDDEN")
        self.assertIn("uttec.agent1", body["detail"])

    def test_post_never_gets_the_html_page(self):
        async def go():
            transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
                with patch.object(admin, "actor_from_token", return_value=SUPERVISOR), \
                     patch.object(admin, "_authed", return_value=True):
                    # 帶同站 Origin：這一條測的是角色閘門的回應形狀，不是外層的 CSRF 閘
                    # （C1 之後，帶 cookie 又沒有來源標頭的寫入在更外層就被擋成 CROSS_ORIGIN_WRITE）。
                    return await client.post("/admin/tenants", headers={**HTML_ACCEPT, "origin": "http://t"},
                                              cookies={admin.COOKIE: "x"})
        r = asyncio.run(go())
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["code"], "ROLE_FORBIDDEN")


class EveryRefusalLeavesATrace(unittest.TestCase):
    def test_refusal_is_logged_with_username_and_role(self):
        with self.assertLogs("app.main", level="WARNING") as logs:
            _get(SUPERVISOR, "/admin/services", HTML_ACCEPT)
        line = "\n".join(logs.output)
        self.assertIn("ROLE_FORBIDDEN", line)
        self.assertIn("uttec.agent1", line)
        self.assertIn("supervisor", line)
        self.assertIn("/admin/services", line)


class TheWayOutExists(unittest.TestCase):
    def test_logout_route_is_served(self):
        """頁面叫人去 /admin/logout，那條路由就得真的存在——不然又是一個假出口。"""
        paths = {getattr(r, "path", "") for r in admin.router.routes}
        self.assertIn("/admin/logout", paths)
        self.assertIn("/admin/handoffs", paths)


class HeaderSaysWhoYouAreAndLetsYouLeave(unittest.TestCase):
    """2026-09-10 團隊：「權限給錯了……沒有登出鈕。」

    每一頁的頁首都要寫著「你是誰」並給一顆登出——換帳號這條路不能藏在總覽最底下。
    """

    def _render(self, actor):
        token = admin.CURRENT_ACTOR.set(actor)
        try:
            return admin._page("t", "<p>b</p>").body.decode("utf-8")
        finally:
            admin.CURRENT_ACTOR.reset(token)

    def test_supervisor_sees_name_role_and_logout(self):
        page = self._render(SUPERVISOR)
        header = page[page.index("<header>"):page.index("</header>")]
        self.assertIn("uttec.agent1", header)
        self.assertIn("主管", header)
        self.assertIn('href="/admin/logout"', header)

    def test_admin_is_labelled_admin(self):
        header = self._render(ADMIN)
        header = header[header.index("<header>"):header.index("</header>")]
        self.assertIn("wilson.admin", header)
        self.assertIn("管理員", header)

    def test_logout_is_there_even_when_identity_is_unknown(self):
        page = self._render(None)
        header = page[page.index("<header>"):page.index("</header>")]
        self.assertIn('href="/admin/logout"', header)
        self.assertNotIn('id="whoami"', header)

    def test_identity_is_escaped(self):
        sneaky = Actor(9, "x", "<img src=x onerror=1>", "agent", frozenset())
        page = self._render(sneaky)
        self.assertNotIn("<img src=x onerror=1>", page)


class SidebarOnlyOffersWhatYouCanOpen(unittest.TestCase):
    ADMIN_ONLY = ("/admin/tenants", "/admin/services", "/admin/gaps", "/admin/accounts")

    def _nav(self, actor):
        token = admin.CURRENT_ACTOR.set(actor)
        try:
            return admin._nav_html()
        finally:
            admin.CURRENT_ACTOR.reset(token)

    def test_supervisor_sidebar_has_no_admin_only_pages(self):
        nav = self._nav(SUPERVISOR)
        for href in self.ADMIN_ONLY:
            self.assertNotIn(f'href="{href}"', nav, f"supervisor 側欄還列著 {href}")
        self.assertIn('href="/admin/handoffs"', nav)

    def test_admin_sidebar_keeps_them(self):
        nav = self._nav(ADMIN)
        for href in self.ADMIN_ONLY:
            self.assertIn(f'href="{href}"', nav)

    def test_every_page_the_middleware_blocks_is_marked_admin_only(self):
        """對帳：中介層那份 blocked 名單，跟 ADMIN_FEATURES 的角色標記要一致。

        舊的對帳只用 AST 讀 handler，閘門搬到中介層就看不到——服務與品牌、
        品牌管理、知識缺口三頁因此標成全角色，點下去必定 403。
        """
        blocked = admin.ADMIN_ONLY_PREFIXES
        self.assertIn("/admin/tenants", blocked, "名單量錯對象了")
        wrong = [href for _g, items in admin.ADMIN_FEATURES for _n, _d, href, roles in items
                 if href.startswith(blocked) and roles != frozenset({"admin"})]
        self.assertEqual(wrong, [], f"中介層會擋、表上卻開給非 admin：{wrong}")


class TheMiddlewareBlocksExactlyTheSharedList(unittest.TestCase):
    """中介層擋的，就是 ADMIN_ONLY_PREFIXES 列的——不是另一份手抄的名單。"""

    def test_every_listed_prefix_is_refused_to_a_supervisor(self):
        for prefix in admin.ADMIN_ONLY_PREFIXES:
            with self.subTest(prefix=prefix):
                r = _get(SUPERVISOR, prefix, {"accept": "application/json"})
                self.assertEqual(r.status_code, 403, f"{prefix} 在名單上卻沒被擋")

    def test_main_reads_the_shared_list(self):
        import ast
        tree = ast.parse((ROOT / "app" / "main.py").read_text(encoding="utf-8"))
        uses = [n for n in ast.walk(tree)
                if isinstance(n, ast.Attribute) and n.attr == "ADMIN_ONLY_PREFIXES"]
        self.assertTrue(uses, "main.py 沒有讀 admin.ADMIN_ONLY_PREFIXES——兩份名單又要分岔了")


class LinksYouCannotOpenAreNotButtons(unittest.TestCase):
    """空狀態、提示句叫人去「品牌管理」——對打不開的人，那只能是一段字。"""

    BODY = ("<p>先到 <a href='/admin/tenants'>品牌管理</a> 設定，"
            "或看 <a href=\"/admin/gaps?brand=x\">知識缺口</a>，"
            "再回 <a href='/admin/handoffs'>工單</a>。</p>")

    def test_supervisor_gets_text_not_links(self):
        out = admin._defang_for("supervisor", self.BODY)
        self.assertNotIn("href='/admin/tenants'", out)
        self.assertNotIn('href="/admin/gaps', out)
        self.assertIn("品牌管理", out, "字要留著——它說的事是真的")
        self.assertIn("href='/admin/handoffs'", out, "打得開的連結不能一起被拿掉")

    def test_admin_body_is_untouched(self):
        self.assertEqual(self.BODY, admin._defang_for("admin", self.BODY))

    def test_page_applies_it_for_the_current_viewer(self):
        token = admin.CURRENT_ACTOR.set(SUPERVISOR)
        try:
            page = admin._page("t", self.BODY).body.decode("utf-8")
        finally:
            admin.CURRENT_ACTOR.reset(token)
        # 2026-09-24 b987c77 起 <main> 帶了 class（<main class="admin-page">），
        # 用 "<main"（不含結尾 >）比對開頭標籤，對有無屬性都成立。
        main_part = page[page.index("<main"):page.index("</main>")]
        self.assertNotIn("href='/admin/tenants'", main_part)
        self.assertIn("href='/admin/handoffs'", main_part)

    def test_helper_gated_pages_are_covered_too(self):
        """閘門在 helper 裡的頁（匯入知識、自動學習、稽核查詢）也一樣。"""
        out = admin._defang_for("agent", "<a href='/admin/knowledge-import'>匯入</a>"
                                         "<a href='/admin/knowledge'>回答修訂</a>")
        self.assertNotIn("/admin/knowledge-import'", out)
        self.assertIn("href='/admin/knowledge'", out)


class SubPathsShareTheirPagesGate(unittest.TestCase):
    """Codex 異質審查 2026-09-10：只比完整路徑的話，`/admin/knowledge-import/template`
    會被當成打得開，但它跟 `/admin/knowledge-import` 是同一道 admin 閘門。"""

    def test_sub_path_of_an_admin_only_page_is_closed(self):
        self.assertFalse(admin._can_open("agent", "/admin/knowledge-import/template"))
        out = admin._defang_for("supervisor", "<a href='/admin/knowledge-import/template'>下載範本</a>")
        self.assertNotIn("href=", out)

    def test_similar_prefix_is_not_swallowed(self):
        """`/admin/knowledge` 是全角色；不能因為 `/admin/knowledge-import` 是 admin 就一起關掉。"""
        self.assertTrue(admin._can_open("agent", "/admin/knowledge"))
        self.assertTrue(admin._can_open("agent", "/admin/knowledge/propose"))


class HelperGatesExplainThemselvesToo(unittest.TestCase):
    """2026-09-11（C）：中介層以外的閘門（admin._forbidden，上百個呼叫處）也要說明你是誰。

    措辭刻意籠統：不說「需要 admin」（可能是品牌不對），也不說那筆資料屬於別的品牌。
    """

    def test_browser_gets_a_page(self):
        r = _get(AGENT, "/admin/knowledge-import", HTML_ACCEPT)
        self.assertEqual(403, r.status_code)
        self.assertIn("text/html", r.headers["content-type"])
        self.assertIn("你目前的權限不能使用這個功能", r.text)
        self.assertIn("ut.agent", r.text)
        self.assertIn("href='/admin/logout'", r.text)
        self.assertNotIn("需要總管理者權限", r.text, "helper 閘門不知道原因，不能說成需要 admin")

    def test_api_keeps_the_code_and_gains_a_detail(self):
        r = _get(AGENT, "/admin/knowledge-import", {"accept": "application/json"})
        self.assertEqual(403, r.status_code)
        body = r.json()
        self.assertEqual("ROLE_FORBIDDEN", body["code"])
        self.assertIn("ut.agent", body["detail"])

    def test_escaped(self):
        sneaky = Actor(9, "x", "<b>壞</b>", "agent", frozenset())
        r = _get(sneaky, "/admin/knowledge-import", HTML_ACCEPT)
        self.assertNotIn("<b>壞</b>", r.text)
        self.assertIn("&lt;b&gt;", r.text)

    def test_without_request_context_it_is_plain_json(self):
        """在中介層之外被呼叫（單元測試、背景工作）時，行為跟以前一樣。"""
        r = admin._forbidden()
        self.assertEqual(403, r.status_code)
        self.assertEqual(b'{"code":"ROLE_FORBIDDEN"}', r.body)


class AcceptHeaderIsParsedNotGrepped(unittest.TestCase):
    """Codex 異質審查 Minor：`text/html;q=0` 是明確不要 HTML。"""

    def test_cases(self):
        cases = {
            "text/html,application/xhtml+xml,*/*;q=0.8": True,
            "text/html": True,
            "TEXT/HTML;q=0.5": True,
            "application/json": False,
            "application/json,text/html;q=0": False,
            "application/json, text/html; q=0.0": False,
            "": False,
        }
        for accept, want in cases.items():
            with self.subTest(accept=accept):
                self.assertEqual(want, admin.wants_html(accept))

    def test_q_zero_gets_json_from_both_gates(self):
        accept = {"accept": "application/json,text/html;q=0"}
        for path in ("/admin/knowledge-import", "/admin/tenants"):
            with self.subTest(path=path):
                r = _get(AGENT, path, accept)
                self.assertEqual(403, r.status_code)
                self.assertEqual("ROLE_FORBIDDEN", r.json()["code"])


class IdentityDoesNotLeakBetweenRequests(unittest.TestCase):
    def test_context_is_cleared_after_the_request(self):
        """在**同一個 task** 裡直接呼叫 ASGI app：中介層沒清的話，身分會漏回呼叫端。

        （在 asyncio.run 外面檢查是空斷言——那個 context 本來就是乾淨的。）
        """
        async def go():
            scope = {"type": "http", "method": "GET", "path": "/admin/knowledge-import",
                     "raw_path": b"/admin/knowledge-import", "query_string": b"", "root_path": "",
                     "headers": [(b"accept", b"text/html"), (b"cookie", f"{admin.COOKIE}=x".encode())],
                     "client": ("127.0.0.1", 1), "server": ("t", 80), "scheme": "http",
                     "http_version": "1.1"}

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            status = {}

            async def send(msg):
                if msg["type"] == "http.response.start":
                    status["code"] = msg["status"]
            with patch.object(admin, "actor_from_token", return_value=SUPERVISOR), \
                 patch.object(admin, "_authed", return_value=True):
                await main.app(scope, receive, send)
            return status.get("code"), admin.CURRENT_ACTOR.get(), admin.CURRENT_REQUEST.get()
        code, actor_after, request_after = asyncio.run(go())
        self.assertEqual(403, code, "前提：這個請求真的經過中介層並被擋")
        self.assertIsNone(actor_after, "請求結束後，上一個人的身分還留在 context 裡")
        self.assertIsNone(request_after)

    def test_concurrent_requests_see_their_own_identity(self):
        """兩個人同時被擋，說明頁上的名字不能對調。"""
        actors = {"tok-a": AGENT, "tok-b": SUPERVISOR}

        async def go():
            transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
                with patch.object(admin, "actor_from_token", side_effect=lambda tok: actors.get(tok)), \
                     patch.object(admin, "_authed", return_value=True):
                    return await asyncio.gather(*[
                        client.get("/admin/knowledge-import", headers=HTML_ACCEPT,
                                   cookies={admin.COOKIE: tok})
                        for tok in ("tok-a", "tok-b", "tok-a", "tok-b")])
        results = asyncio.run(go())
        for tok, r in zip(("tok-a", "tok-b", "tok-a", "tok-b"), results):
            want = actors[tok].username
            other = actors["tok-b" if tok == "tok-a" else "tok-a"].username
            self.assertIn(want, r.text)
            self.assertNotIn(f"（{other}，", r.text)


class MyAccountIsForEveryone(unittest.TestCase):
    def test_route_exists_and_every_role_sees_it(self):
        paths = {getattr(r, "path", "") for r in admin.router.routes}
        self.assertIn("/admin/me", paths)
        for role in ("admin", "supervisor", "agent"):
            self.assertTrue(admin._can_open(role, "/admin/me"))

    def test_header_name_links_to_my_account(self):
        token = admin.CURRENT_ACTOR.set(SUPERVISOR)
        try:
            page = admin._page("t", "").body.decode("utf-8")
        finally:
            admin.CURRENT_ACTOR.reset(token)
        header = page[page.index("<header>"):page.index("</header>")]
        self.assertIn('href="/admin/me"', header)


class IdentityCrossesTheMiddleware(unittest.TestCase):
    """中介層放進去的身分，handler 裡的 _page() 真的讀得到——不是只在單元測試裡成立。"""

    def test_page_rendered_behind_the_middleware_names_the_viewer(self):
        from fastapi import FastAPI
        probe = FastAPI()
        probe.middleware("http")(main.admin_audit_trail)

        @probe.get("/admin/probe")
        async def _probe():
            return admin._page("probe", "<p>x</p>")

        async def go():
            transport = httpx.ASGITransport(app=probe)
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                with patch.object(admin, "actor_from_token", return_value=SUPERVISOR):
                    return await c.get("/admin/probe", cookies={admin.COOKIE: "x"})
        r = asyncio.run(go())
        self.assertEqual(r.status_code, 200)
        self.assertIn("uttec.agent1", r.text)
        self.assertNotIn('href="/admin/tenants"', r.text)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
