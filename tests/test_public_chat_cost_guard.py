"""公開聊天的成本閘與後台標頭繞過修補。

2026-09-01 安全稽核兩個高危：
H1 公開聊天端點零速率限制、訊息長度無上限——不需帳號就能從網路灌爆，
   每則訊息觸發 embedding→rerank→LLM，直接燒 API 帳單。
H2 /admin/reindex 同時收 cookie 與 X-Admin-Token，但稽核中介層只讀 cookie，
   把 token 從 cookie 搬到標頭就能讓角色檢查整段跳過。
"""
from __future__ import annotations

import pathlib
import sys
import unittest
from types import SimpleNamespace

import pydantic

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.channels import web_channel


def _request(ip="203.0.113.7", forwarded=None):
    headers = {"x-forwarded-for": forwarded} if forwarded else {}
    return SimpleNamespace(headers=headers, client=SimpleNamespace(host=ip))


class ChatCostGuardTests(unittest.TestCase):
    def setUp(self):
        web_channel._chat_hits.clear()

    def test_long_messages_are_rejected_before_they_cost_anything(self):
        with self.assertRaises(pydantic.ValidationError):
            web_channel.ChatRequest(session_id="s", message="哈" * 2001)

    def test_normal_length_messages_still_pass(self):
        req = web_channel.ChatRequest(session_id="s", message="想問定位鞋墊")
        self.assertEqual(req.tenant, "default")

    def test_a_burst_from_one_source_is_throttled(self):
        request = _request()
        allowed = sum(0 if web_channel._chat_rate_limited(request) else 1 for _ in range(30))
        self.assertEqual(allowed, web_channel._CHAT_MAX_PER_WINDOW)
        self.assertTrue(web_channel._chat_rate_limited(request), "超過上限後必須持續擋住")

    def test_throttling_is_per_source_not_global(self):
        # 一個人灌爆不能害到其他顧客。
        noisy = _request(ip="198.51.100.9")
        for _ in range(web_channel._CHAT_MAX_PER_WINDOW + 5):
            web_channel._chat_rate_limited(noisy)
        quiet = _request(ip="203.0.113.200")
        self.assertFalse(web_channel._chat_rate_limited(quiet))

    def test_forwarded_header_is_used_behind_the_tunnel(self):
        # cloudflared 在前面時 client.host 都是 127.0.0.1，
        # 只看它會把所有顧客算成同一個人、互相拖累。
        first = _request(ip="127.0.0.1", forwarded="203.0.113.1, 10.0.0.1")
        second = _request(ip="127.0.0.1", forwarded="203.0.113.2, 10.0.0.1")
        for _ in range(web_channel._CHAT_MAX_PER_WINDOW):
            web_channel._chat_rate_limited(first)
        self.assertTrue(web_channel._chat_rate_limited(first))
        self.assertFalse(web_channel._chat_rate_limited(second))

    def test_rate_limit_message_is_written_for_customers_not_machines(self):
        text = web_channel.CHAT_RATE_LIMIT_TEXT
        self.assertNotIn("429", text)
        self.assertNotIn("rate", text.lower())
        self.assertIn("您", text)


class AdminHeaderBypassTests(unittest.TestCase):
    def test_audit_middleware_reads_the_header_token_too(self):
        # 只讀 cookie 的話，把 token 搬到標頭就能讓 actor 變 None、跳過角色檢查。
        source = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
        self.assertIn('request.headers.get("x-admin-token")', source)
        cookie_line = next(line for line in source.splitlines()
                           if "cookie_token = " in line)
        self.assertIn("x-admin-token", cookie_line,
                      "角色檢查必須以 cookie 或標頭其中之一為準，否則標頭可繞過")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
