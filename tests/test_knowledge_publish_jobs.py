from pathlib import Path
import sys
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.kb_publish import (
    _receipt_payload, KnowledgePublishError, KnowledgePublishUnavailable,
    publish_verified_candidate,
)


class KnowledgePublishContracts(unittest.TestCase):
    def test_receipt_is_bound_to_tenant_job_base_and_embeddings(self):
        content = "候選內容"
        job_id = uuid4()
        rows = [{"item_no": 0,
                 "content_text": content,
                 "content_hash": __import__("hashlib").sha256(content.encode("utf-8")).hexdigest(),
                 "embedding": [0.1] * 1024,
                 "embedding_event_id": uuid4(),
                 "event_status": "succeeded",
                 "dispatch_status": "dispatched",
                 "subject_kind": "import",
                 "subject_id": str(job_id),
                 "event_operation": "embedding_import"}]
        source = {"category": "background-import", "title": "候選",
                  "source_scope": "scope-a", "source_url": None}
        receipt = _receipt_payload(tenant_id=1, job_id=job_id, job_kind="qa_import",
                                   source_revision="a" * 64, chunker_version="v1",
                                   source_config=source, base_version=3,
                                   total_units=1, rows=rows)
        self.assertEqual(len(receipt), 64)
        self.assertNotEqual(receipt, _receipt_payload(
            tenant_id=2, job_id=job_id, job_kind="qa_import",
            source_revision="a" * 64, chunker_version="v1",
            source_config=source, base_version=3, total_units=1, rows=rows))
        self.assertNotEqual(receipt, _receipt_payload(
            tenant_id=1, job_id=job_id, job_kind="qa_import",
            source_revision="a" * 64, chunker_version="v1",
            source_config=source, base_version=4, total_units=1, rows=rows))

    def test_empty_candidate_is_rejected(self):
        with self.assertRaisesRegex(KnowledgePublishError, "PUBLISH_EMPTY_CANDIDATE"):
            _receipt_payload(tenant_id=1, job_id=uuid4(), job_kind="qa_import",
                             source_revision="a" * 64, chunker_version="v1",
                             source_config={"category": "x", "title": "x", "source_scope": "x"},
                             base_version=0, total_units=0, rows=[])

    def test_publish_module_has_no_provider_dispatch(self):
        """發布模組不准自己對外呼叫：看語法樹的呼叫節點與 import，不看字面。

        原本是三條 `assertNotIn(..., source)`。它們的問題不是不夠嚴，是**方向錯**：

          * 註解一旦寫出「這裡不呼叫 embed()，要走排程」——把理由講清楚的那句話
            ——測試立刻永遠紅。這個模組正需要那句話。
          * 反過來，`getattr(retrieval, "em" + "bed")`、`import httpx as _h`、
            `from .retrieval import embed as _e` 都繞得過去。字串比對認的是長相。

        改成蒐集 `ast.Call` 的被呼叫名稱與 `import` 節點（含函式內的 import，
        因為這個模組本來就有 `from . import background_jobs` 那種延遲匯入）。
        註解與 docstring 不在語法樹裡，所以怎麼寫都不會影響判定。

        為什麼是 AST 不是行為測試（這是退一步，要講清楚）：要用行為證明
        「任何路徑都不會對外呼叫」，得把每條分支都跑過一次，而發布路徑需要
        完整的 job / staging / usage event 才進得去。跑得到的那幾條反而只是
        全部路徑的一小塊，證明力比靜態掃描弱。這裡選涵蓋全檔的靜態檢查，
        代價是攔不到「透過另一個看起來無辜的模組間接發出去」。
        """
        import ast

        # 對外送出去的東西。名字取自真的定義處，不是憑印象列的：
        # retrieval.embed / embed_metered、usage_ledger.mark_dispatched、
        # background_jobs.mark_dispatched_for_job。
        FORBIDDEN_CALLS = {"embed", "embed_metered", "embed_query", "embed_passage",
                           "mark_dispatched", "mark_dispatched_for_job"}
        # HTTP 客戶端。含 repo 自己的 http_client 與 llm 包裝——繞道通常走那裡，
        # 因為它們「看起來是內部模組」。
        #
        # 比對的是完整模組路徑而不是最前面那一段：這個模組合法地用了
        # `urllib.parse`（解析來源網址，純字串處理，不連線）。只擋
        # `urllib.request`，是因為把整個 urllib 擋掉會逼下一個人去改護欄，
        # 而被改過一次的護欄下次就會被整條刪掉。
        FORBIDDEN_IMPORTS = ("httpx", "requests", "aiohttp", "urllib.request",
                             "urllib3", "socket", "http.client",
                             "http_client", "llm")

        def _is_network_module(name: str) -> bool:
            return any(name == bad or name.startswith(bad + ".")
                       for bad in FORBIDDEN_IMPORTS)

        def scan(source: str) -> list[str]:
            tree = ast.parse(source)
            found = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
                    if name in FORBIDDEN_CALLS:
                        found.append(f"呼叫 {name}() 於第 {node.lineno} 行")
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if _is_network_module(alias.name):
                            found.append(f"import {alias.name} 於第 {node.lineno} 行")
                elif isinstance(node, ast.ImportFrom):
                    if _is_network_module(node.module or ""):
                        found.append(f"from {node.module} import 於第 {node.lineno} 行")
                    for alias in node.names:
                        if alias.name in FORBIDDEN_CALLS:
                            found.append(f"匯入 {alias.name} 於第 {node.lineno} 行")
            return found

        # 反向對照：掃描器自己要抓得到東西。少了這一段，掃描器壞掉（例如 AST
        # 屬性名打錯）會讓這條測試永遠綠，而永遠綠的護欄比沒有護欄更危險。
        self.assertEqual(
            len(scan("import httpx\nfrom .retrieval import embed\nembed(x)\n"
                     "async def f():\n    await mark_dispatched(c, e)\n")), 4,
            "掃描器抓不到明顯的違規，它自己壞了")

        source = (ROOT / "app" / "kb_publish.py").read_text(encoding="utf-8")
        self.assertEqual(scan(source), [], (
            "知識發布必須走排程，不可以自己直接對外呼叫："
            "有成本、有速率限制、失敗沒有重試。"))

    def test_unexpected_store_errors_are_stable(self):
        class ExplodingPool:
            def acquire(self):
                raise RuntimeError("postgres://user:secret@example.test/raw sql")

        with self.assertRaisesRegex(KnowledgePublishUnavailable, "PUBLISH_STORE_FAILED") as raised:
            __import__("asyncio").run(publish_verified_candidate(
                ExplodingPool(), tenant_id=1, job_id=uuid4(),
                expected_receipt="a" * 64))
        self.assertNotIn("secret", str(raised.exception))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
