"""兩個 fail-open：降級時過度自信、限流可用標頭繞過。

2026-09-02 Codex 對整套系統做風險分析時抓到，我逐項重現確認後修好。

## 一、重排序掛掉時，系統反而變得最有把握

`rerank()` 與 `rerank_metered()` 在服務失敗時退回 RRF 名次的遞減分數，
原本第一名給 **1.0**。而門檻是：

    min_relevance_score  = 0.5   低於這個就轉真人
    high_confidence_score = 0.75  高於這個就用便宜模型

於是重排序一掛掉：1.0 > 0.5 永遠不轉真人，1.0 > 0.75 還改用便宜模型。
**我們最沒把握的時候，系統表現得最有把握**——而那段程式碼自己的註解
寫的是「寧可偏保守多轉真人」。註解與行為相反，是最難發現的那種錯。

## 二、限流可以用一個 header 繞過

`_client_ip()` 原本無條件取 `x-forwarded-for` 的第一段，而第一段正是
客戶端可以自由填寫的位置——每次換一個值就換到一個新的限流桶。
這個服務綁在 127.0.0.1、前面是 cloudflared，所以「來自 loopback」
才是可信代理的判準。
"""
from __future__ import annotations

import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.channels.web_channel import _client_ip  # noqa: E402
from app.config import settings  # noqa: E402
from app.retrieval import _degraded_score_ceiling  # noqa: E402

RETRIEVAL_SOURCE = (ROOT / "app" / "retrieval.py").read_text(encoding="utf-8")


def fake_request(peer: str, forwarded: str = ""):
    headers = {"x-forwarded-for": forwarded} if forwarded else {}
    return SimpleNamespace(
        client=SimpleNamespace(host=peer),
        headers=SimpleNamespace(get=lambda k, d="": headers.get(k, d)))


class DegradedScoreTests(unittest.TestCase):
    def test_the_ceiling_sits_between_the_two_thresholds(self):
        ceiling = _degraded_score_ceiling()
        self.assertGreater(ceiling, settings.min_relevance_score,
                           "低於轉真人門檻的話，重排序一掛掉整套機器人就停擺")
        self.assertLess(ceiling, settings.high_confidence_score,
                        "高於高信心門檻的話，最不該省的時候反而用便宜模型")

    def test_it_follows_the_thresholds_rather_than_hardcoding(self):
        with patch.object(settings, "min_relevance_score", 0.2), \
             patch.object(settings, "high_confidence_score", 0.8):
            self.assertAlmostEqual(_degraded_score_ceiling(), 0.5)

    def test_nonsense_thresholds_fall_back_to_something_conservative(self):
        """有人把兩個門檻設反時，不該算出一個比兩者都高的數字。"""
        with patch.object(settings, "min_relevance_score", 0.9), \
             patch.object(settings, "high_confidence_score", 0.3):
            ceiling = _degraded_score_ceiling()
            self.assertLessEqual(ceiling, 0.3)

    def test_a_failing_reranker_never_returns_a_confident_score(self):
        """行為驗證：讓重排序真的失敗，看它回傳什麼。

        原本第一版斷言寫成 `assertNotIn("1.0 - i / max(n, 1)")`，但新程式是
        `ceiling * (1.0 - i / max(n, 1))`——子字串還在，斷言就紅了。
        那是比對字串的典型毛病：測到寫法而不是行為。改成實際跑一次。
        """
        import asyncio
        from unittest.mock import patch as _patch
        from app import retrieval

        docs = ["甲", "乙", "丙", "丁"]

        class Boom:
            async def post(self, *_a, **_k):
                raise RuntimeError("reranker down")

        with _patch.object(retrieval.http_client, "get_client", lambda: Boom()):
            scores = asyncio.run(retrieval.rerank("查詢", docs))

        self.assertEqual(len(scores), len(docs))
        self.assertLess(max(scores), settings.high_confidence_score,
                        "重排序掛掉時不該給出高信心分數")
        self.assertGreater(max(scores), settings.min_relevance_score,
                           "也不該低到讓整套客服停擺")
        self.assertEqual(scores, sorted(scores, reverse=True),
                         "仍要保留 RRF 名次的遞減順序")

    def test_the_metered_path_degrades_the_same_way(self):
        """rerank_metered 才是正式路徑走的那支，不能漏。"""
        import asyncio
        from unittest.mock import AsyncMock, patch as _patch
        from uuid import uuid4
        from app import retrieval
        from app.usage_ledger import UsageContext

        docs = ["甲", "乙", "丙"]
        usage = UsageContext(object(), 1, uuid4(), subject_kind="admin_preview",
                             subject_id=str(uuid4()))

        class Boom:
            async def post(self, *_a, **_k):
                raise RuntimeError("reranker down")

        with _patch.object(retrieval.http_client, "get_client", lambda: Boom()), \
             _patch.object(retrieval, "begin", AsyncMock(return_value=uuid4())), \
             _patch.object(retrieval, "mark_dispatched", AsyncMock(return_value=True)), \
             _patch.object(retrieval, "fail", AsyncMock(return_value=True)):
            scores = asyncio.run(retrieval.rerank_metered("查詢", docs, usage))

        self.assertLess(max(scores), settings.high_confidence_score)
        self.assertGreater(max(scores), settings.min_relevance_score)

    def test_the_contradiction_is_written_down(self):
        # 註解與行為相反是最難發現的錯，把它記下來。
        self.assertIn("我們最沒把握的時候，系統表現得最有把握", RETRIEVAL_SOURCE)


class RateLimitKeyTests(unittest.TestCase):
    def test_a_direct_caller_cannot_forge_its_identity(self):
        """直連進來的人送什麼 header 都不算數。"""
        for forged in ("1.2.3.4", "9.9.9.9, 1.1.1.1", "  8.8.8.8  "):
            with self.subTest(header=forged):
                key = _client_ip(fake_request("203.0.113.7", forged))
                self.assertEqual(key, "203.0.113.7",
                                 "外部來源的 x-forwarded-for 不可信")

    def test_forging_the_header_no_longer_creates_a_fresh_bucket(self):
        """繞過的手法就是每次換一個 header 值換一個限流桶。"""
        keys = {_client_ip(fake_request("203.0.113.7", f"10.0.0.{i}"))
                for i in range(20)}
        self.assertEqual(len(keys), 1, "二十個偽造值仍應落在同一個限流桶")

    def test_our_own_proxy_is_still_trusted(self):
        """cloudflared 從 loopback 連進來，它帶的來源要採信，否則所有顧客共用一個桶。"""
        for proxy in ("127.0.0.1", "::1", "localhost"):
            with self.subTest(proxy=proxy):
                self.assertEqual(
                    _client_ip(fake_request(proxy, "198.51.100.4, 172.16.0.1")),
                    "198.51.100.4")

    def test_real_visitors_through_the_proxy_get_separate_buckets(self):
        keys = {_client_ip(fake_request("127.0.0.1", f"198.51.100.{i}"))
                for i in range(5)}
        self.assertEqual(len(keys), 5)

    def test_a_missing_client_does_not_crash(self):
        self.assertEqual(_client_ip(SimpleNamespace()), "unknown")

    def test_an_empty_forwarded_header_falls_back_to_the_peer(self):
        self.assertEqual(_client_ip(fake_request("127.0.0.1", "")), "127.0.0.1")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
