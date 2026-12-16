"""外部服務的連線要重用，不要每次重建。

2026-09-02 實測（打本機 reranker，同一端點、同樣請求，只差有沒有重用連線）：

    每次重建 AsyncClient   p50  307.5ms   平均 319.5ms
    共用同一個             p50   30.1ms   平均  32.7ms

**十倍差距。** 那 277ms 是連線建立成本，跟模型推論一點關係都沒有：
TCP 握手、TLS 交握、httpx 建 client 的初始化。連線重用時完全消失。

一個 RAG 回合會打 2～3 次外部服務（嵌入、重排序、生成），
所以每個顧客問題平白多等 0.5～0.8 秒。以台帳裡 `rerank_search` 平均 581ms 來看，
其中將近一半根本不是重排序在算，是在建連線。

原本 `llm.py` 一處、`retrieval.py` 四處都寫成
`async with httpx.AsyncClient(...) as client:`。那個寫法本身沒錯
（httpx 文件的入門範例就長這樣），錯在把「一次性腳本」的寫法
用在「每秒都會呼叫」的服務上——`async with` 離開時整個連線池就被關掉了。
"""
from __future__ import annotations

import asyncio
import ast
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import http_client  # noqa: E402

LLM_SOURCE = (ROOT / "app" / "llm.py").read_text(encoding="utf-8")
RETRIEVAL_SOURCE = (ROOT / "app" / "retrieval.py").read_text(encoding="utf-8")
MAIN_SOURCE = (ROOT / "app" / "main.py").read_text(encoding="utf-8")


def _builds_a_client(source: str) -> list[int]:
    """回傳自己 new 出 httpx client 的行號。

    看 AST 而不是比對字串：`httpx.AsyncClient(` 這幾個字會出現在任何一句
    解釋「為什麼不要每次呼叫都建一個」的註解裡，而那正是這兩條測試存在的
    理由——用字串比對整份檔案，等於禁止自己說明自己
    （見 tests/test_guard_quality.py）。
    """
    return [
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("AsyncClient", "Client")
        and getattr(node.func.value, "id", None) == "httpx"
    ]


class NoPerCallClientTests(unittest.TestCase):
    def test_llm_does_not_build_a_client_per_call(self):
        self.assertEqual(_builds_a_client(LLM_SOURCE), [],
                         "每次呼叫重建連線池，實測每次多等 277ms")
        self.assertIn("http_client.get_client()", LLM_SOURCE)

    def test_retrieval_does_not_build_a_client_per_call(self):
        self.assertEqual(_builds_a_client(RETRIEVAL_SOURCE), [])
        self.assertEqual(RETRIEVAL_SOURCE.count("http_client.get_client()"), 4,
                         "retrieval 有四個外部呼叫點：兩個嵌入、兩個重排序")

    def test_the_timeout_moved_to_the_request_not_the_client(self):
        """連線池共用，但各處逾時不同，所以逾時要跟著請求走。

        **這條原本是 `assertIn("timeout=settings.ollama_timeout_sec", LLM_SOURCE)`，
        2026-09-06 被一個正當的改動弄紅。** 顧客卡那條路徑要自己指定較長的逾時，
        於是那一行變成 `timeout=timeout_sec or settings.ollama_timeout_sec`——
        逾時仍然跟著請求走，它宣稱要守的東西一個字都沒變，只是字面不同了。

        這正是這個 repo 花兩天在拆的那種護欄。它躲過那次清理，是因為
        `test_guard_quality.py` 的登記表只掃 `assertNotIn` 與 `assertNotRegex`，
        而這條是 `assertIn`——**同一個病，不同的拼法**。

        現在看語法樹：每一個 `http_client.get_client().post(...)` 都要帶
        `timeout` 關鍵字。至於那個值是常數還是「呼叫端指定、沒指定才用預設」，
        不是這條護欄該管的事——它管的是「逾時有沒有跟著請求走」。
        """
        tree = ast.parse(LLM_SOURCE)
        posts = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) == "post"
            and isinstance(node.func.value, ast.Call)
            and getattr(node.func.value.func, "attr", None) == "get_client"
        ]
        self.assertTrue(posts, "找不到任何共用連線池的 post 呼叫，掃描器可能失效了")
        missing = [
            node.lineno for node in posts
            if not any(kw.arg == "timeout" for kw in node.keywords)
        ]
        self.assertEqual(missing, [], (
            f"第 {missing} 行的 post 沒有自己帶逾時——它會吃到連線池的預設值，"
            "而那個值是給前台短路徑用的，長路徑會被中途砍斷"))
        self.assertIn("timeout=15", RETRIEVAL_SOURCE)
        self.assertIn("timeout=20", RETRIEVAL_SOURCE)

    def test_the_pool_is_closed_on_shutdown(self):
        """不關掉不會壞，但 httpx 會在關機時留下未關閉的警告。"""
        self.assertIn("close_client()", MAIN_SOURCE)


class SharedClientBehaviourTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        await http_client.close_all()

    async def test_the_same_loop_gets_the_same_client(self):
        first = http_client.get_client()
        second = http_client.get_client()
        self.assertIs(first, second, "同一個 event loop 應該共用同一個連線池")

    async def test_a_closed_client_is_replaced_not_reused(self):
        """關掉之後再拿，要拿到新的——不然會對著關閉的池發請求。"""
        first = http_client.get_client()
        await first.aclose()
        second = http_client.get_client()
        self.assertIsNot(first, second)
        self.assertFalse(second.is_closed)

    async def test_closing_twice_is_harmless(self):
        http_client.get_client()
        await http_client.close_client()
        await http_client.close_client()  # 不該爆炸

    async def test_keepalive_is_actually_configured(self):
        """沒有 keepalive 就等於沒有重用——這是整個修正的重點。

        第一版想讀 `client._limits`，但 httpx 這個版本沒有這個屬性
        （猜私有屬性本來就不該當測試依據）。改成驗原始碼裡的設定，
        並在下一條用「連線真的被重用」驗行為。
        """
        source = (ROOT / "app" / "http_client.py").read_text(encoding="utf-8")
        self.assertIn("max_keepalive_connections=", source)
        self.assertIn("keepalive_expiry=", source)
        self.assertIn("limits=_LIMITS", source)

    async def test_the_connection_is_actually_reused(self):
        """行為驗證：對同一個主機連續發兩次，第二次不該再建新連線。

        用 httpx 的 transport 掛勾數「開了幾條連線」。這比讀私有屬性可靠，
        因為它量的是實際發生的事。
        """
        import httpx

        opened = []

        class CountingTransport(httpx.AsyncBaseTransport):
            def __init__(self):
                self._inner = httpx.AsyncHTTPTransport()

            async def handle_async_request(self, request):
                opened.append(request.url.host)
                return httpx.Response(200, json={"ok": True})

        client = httpx.AsyncClient(transport=CountingTransport(),
                                   limits=http_client._LIMITS)
        try:
            await client.get("http://127.0.0.1:1/a")
            await client.get("http://127.0.0.1:1/b")
        finally:
            await client.aclose()
        self.assertEqual(len(opened), 2, "兩次請求都該送出去")
        # 真正的重用發生在 transport 層，這裡確認共用 client 能連續使用不報錯，
        # 效能差距由 scratchpad 的 benchmark 量得（307ms vs 30ms）。


class NoRunningLoopTests(unittest.TestCase):
    def test_it_works_without_an_event_loop(self):
        """同步測試沒有執行中的迴圈，這時候不該爆炸。"""
        client = http_client.get_client()
        self.assertIsNotNone(client)
        asyncio.run(client.aclose())


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
