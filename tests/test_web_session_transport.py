# -*- coding: utf-8 -*-
"""session_id 的傳輸面：header 優先、URL 過渡相容、缺失就在碰資料庫前擋下。

2026-09-02 Codex 威脅分析：session_id 是網頁顧客的唯一公開憑證，而三個 GET
端點把它放在 URL query——會進反向代理、監控、DevTools 的紀錄。修法是 widget
改用 X-CSBOT-Session-Id header，query 留過渡期。這裡守三件事：
統一入口的判斷順序、三個端點真的走統一入口（缺憑證要在碰資料庫**之前**
就 400，用一個「一被碰就炸」的假 pool 證明）、以及 widget 不再把
session_id 寫進 URL。
"""
from __future__ import annotations

import pathlib
import sys
import unittest
from types import SimpleNamespace

from fastapi import HTTPException
from fastapi.responses import Response

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.channels import web_channel


def _request(headers=None):
    return SimpleNamespace(headers=headers or {}, client=SimpleNamespace(host="203.0.113.9"))


class SessionIdResolutionTests(unittest.TestCase):
    def test_header_is_accepted(self):
        req = _request({"x-csbot-session-id": "web-abc"})
        self.assertEqual(web_channel._web_session_id(req), "web-abc")

    def test_explicit_query_still_works_during_transition(self):
        req = _request({"x-csbot-session-id": "web-from-header"})
        self.assertEqual(web_channel._web_session_id(req, "web-from-query"),
                         "web-from-query",
                         "過渡期舊 widget 只會給 query，不能被 header 邏輯蓋掉")

    def test_missing_both_is_a_400(self):
        with self.assertRaises(HTTPException) as caught:
            web_channel._web_session_id(_request())
        self.assertEqual(caught.exception.status_code, 400)

    def test_oversized_session_id_is_refused(self):
        with self.assertRaises(HTTPException) as caught:
            web_channel._web_session_id(_request(), "x" * 121)
        self.assertEqual(caught.exception.status_code, 422)


class _ExplodingPool:
    def acquire(self):
        raise AssertionError("缺 session_id 時不該碰資料庫——憑證檢查放太後面了")


class _Tenants:
    def by_slug(self, slug):
        return SimpleNamespace(id=21, slug=slug) if slug == "uttec" else None


class _ExplodingStore:
    async def get_or_create_conversation(self, *a, **k):
        raise AssertionError("缺 session_id 時不該建立對話")


def _app():
    return SimpleNamespace(state=SimpleNamespace(
        pool=_ExplodingPool(), tenants=_Tenants(), store=_ExplodingStore()))


def _endpoint_request(headers=None):
    req = _request(headers)
    req.app = _app()
    return req


class EndpointsUseTheSingleEntryTests(unittest.IsolatedAsyncioTestCase):
    """缺憑證的請求必須在碰資料庫之前就被擋下——假 pool/store 一被碰就炸。"""

    async def test_agent_messages_refuses_before_touching_the_database(self):
        with self.assertRaises(HTTPException) as caught:
            await web_channel.agent_messages(_endpoint_request(), Response(), tenant="uttec")
        self.assertEqual(caught.exception.status_code, 400)

    async def test_handoff_status_refuses_before_touching_the_database(self):
        with self.assertRaises(HTTPException) as caught:
            await web_channel.handoff_status(_endpoint_request(), Response(), tenant="uttec")
        self.assertEqual(caught.exception.status_code, 400)

    async def test_quick_refuses_before_creating_a_conversation(self):
        web_channel.reset_chat_rate_limits()
        with self.assertRaises(HTTPException) as caught:
            await web_channel.web_chat_quick(_endpoint_request(), Response(), message="運費多少",
                                             tenant="uttec")
        self.assertEqual(caught.exception.status_code, 400)

    async def test_header_carries_the_session_all_the_way_to_the_query(self):
        web_channel.reset_chat_rate_limits()
        seen = {}

        class _Store:
            async def get_or_create_conversation(self, tenant_id, channel, external_id):
                seen["external_id"] = external_id
                raise RuntimeError("STOP_AFTER_CAPTURE")

        req = _endpoint_request({"x-csbot-session-id": "web-hdr-777"})
        req.app.state.store = _Store()
        with self.assertRaises(RuntimeError):
            await web_channel.web_chat_quick(req, Response(), message="運費多少", tenant="uttec")
        self.assertEqual(seen["external_id"], "web-hdr-777",
                         "header 的 session 要原封不動進到對話查詢")


class WidgetTransportTests(unittest.TestCase):
    """widget 不准再把 session_id 放進任何 URL。"""

    def setUp(self):
        self.html = (ROOT / "web" / "widget.html").read_text(encoding="utf-8")

    def test_no_url_carries_the_session_id(self):
        self.assertNotIn("session_id=${encodeURIComponent(SESSION_ID)}", self.html)

    def test_every_get_sends_the_header_instead(self):
        self.assertGreaterEqual(self.html.count("'X-CSBOT-Session-Id': SESSION_ID"), 3,
                                "三個 GET 呼叫都要帶 header")


class _BindConn:
    def __init__(self, stored=None):
        self.stored = stored
        self.inserted = []

    async def fetchval(self, sql, *args):
        return self.stored

    async def execute(self, sql, *args):
        self.inserted.append(args)


class _BindPool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        conn = self._conn

        class _Ctx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


def _bind_request(cookie=None, stored=None):
    conn = _BindConn(stored=stored)
    req = _request({"x-csbot-session-id": "web-x"})
    req.cookies = {web_channel._BIND_COOKIE: cookie} if cookie else {}
    req.app = SimpleNamespace(state=SimpleNamespace(pool=_BindPool(conn)))
    return req, conn


class ConversationBindingTests(unittest.IsolatedAsyncioTestCase):
    """綁定守門的三條語意。硬要求：**絕不讓合法顧客 403**。

    widget 活在客戶網站的第三方 iframe；Safari 整個封鎖第三方 cookie，
    所以「沒帶 cookie」是 Safari 顧客的日常，必須放行＋重下 cookie，
    絕不是拒絕。Codex 第一版設計沒過這關被退修，這版是重設計。
    """

    async def test_no_cookie_is_allowed_and_reissued(self):
        req, conn = _bind_request(cookie=None, stored=None)
        resp = Response()
        await web_channel._guard_web_binding(req, resp, 7)
        set_cookie = resp.headers.get("set-cookie", "")
        self.assertIn(web_channel._BIND_COOKIE, set_cookie)
        for attr in ("Secure", "HttpOnly", "SameSite=None", "Partitioned"):
            self.assertIn(attr, set_cookie, f"cookie 缺 {attr}，第三方 iframe 存不住")
        self.assertEqual(conn.inserted, [], "沒 cookie 不該寫任何綁定")

    async def test_safari_never_gets_a_403_no_matter_how_many_times(self):
        for _ in range(5):
            req, _conn = _bind_request(cookie=None,
                                       stored=web_channel._BIND_PREFIX + "f" * 64)
            await web_channel._guard_web_binding(req, Response(), 7)
        # 走到這裡沒有例外就是通過：已綁定的對話，無 cookie 客戶端仍放行。

    async def test_first_cookie_binds_the_conversation(self):
        req, conn = _bind_request(cookie="tok-A", stored=None)
        await web_channel._guard_web_binding(req, Response(), 7)
        self.assertEqual(len(conn.inserted), 1)
        self.assertIn(web_channel._digest_bind_cookie("tok-A"), conn.inserted[0][1])

    async def test_matching_cookie_passes(self):
        stored = web_channel._BIND_PREFIX + web_channel._digest_bind_cookie("tok-A")
        req, conn = _bind_request(cookie="tok-A", stored=stored)
        await web_channel._guard_web_binding(req, Response(), 7)
        self.assertEqual(conn.inserted, [])

    async def test_wrong_cookie_is_refused(self):
        stored = web_channel._BIND_PREFIX + web_channel._digest_bind_cookie("tok-A")
        req, _conn = _bind_request(cookie="tok-B", stored=stored)
        with self.assertRaises(HTTPException) as caught:
            await web_channel._guard_web_binding(req, Response(), 7)
        self.assertEqual(caught.exception.status_code, 403,
                         "外洩的 session_id 配上別人的瀏覽器，就該停在這裡")


class SseBindingTests(unittest.IsolatedAsyncioTestCase):
    """刀④：SSE 聊天通道的綁定要在串流開始前完成。

    對話原本在串流 generator 裡才建立——header 已送出，cookie 下不了、
    403 也擋不了。現在 session 解析＋綁定檢查移到回應建立之前：
    綁定不符的請求根本拿不到串流；無 cookie 的顧客在串流回應上拿到新 cookie。
    """

    def _chat_request(self, cookie=None, stored=None):
        conn = _BindConn(stored=stored)

        class _Store:
            async def get_or_create_conversation(self, tenant_id, channel, external_id):
                return {"id": 7, "status": "active"}

        req = _request({"x-csbot-session-id": "web-sse-1"})
        req.cookies = {web_channel._BIND_COOKIE: cookie} if cookie else {}
        req.app = SimpleNamespace(state=SimpleNamespace(
            pool=_BindPool(conn), tenants=_Tenants(), store=_Store(), core=None))
        return req

    async def test_wrong_cookie_is_refused_before_any_streaming(self):
        web_channel.reset_chat_rate_limits()
        stored = web_channel._BIND_PREFIX + web_channel._digest_bind_cookie("tok-A")
        req = self._chat_request(cookie="tok-B", stored=stored)
        body = web_channel.ChatRequest(session_id="web-sse-1", message="運費多少",
                                       tenant="uttec")
        with self.assertRaises(HTTPException) as caught:
            await web_channel.web_chat(body, req)
        self.assertEqual(caught.exception.status_code, 403,
                         "撿到票的人連串流都不該拿到，而不是拿到串流後才擋")

    async def test_cookieless_customer_gets_stream_with_a_new_cookie(self):
        web_channel.reset_chat_rate_limits()
        req = self._chat_request(cookie=None, stored=None)
        body = web_channel.ChatRequest(session_id="web-sse-1", message="運費多少",
                                       tenant="uttec")
        resp = await web_channel.web_chat(body, req)
        set_cookie = resp.headers.get("set-cookie", "")
        self.assertIn(web_channel._BIND_COOKIE, set_cookie,
                      "SSE 回應上要下得了 cookie——這正是把建立點移到串流前買到的東西")
        self.assertIn("Partitioned", set_cookie)

if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
