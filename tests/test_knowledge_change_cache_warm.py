"""知識審核／撤回之後，快取要「失效 + 補回」，不是只失效。

要守的缺口
    `app/knowledge_changes.py` 用自己的行內 SQL 升 kb_versions（因為要跟知識內容
    同一交易），因此繞過了 `app/cache.py` 的 `bump_version()`——也就繞過了它內建的
    背景暖機。結果是：審核通過或撤回之後，該品牌的快取整組失效卻沒有人補回來，
    接下來一段時間每位顧客都走完整 LLM 生成，而且空快取每輪仍要算一次問題向量，
    付了錢卻換不到東西。

這裡怎麼驗（刻意不用字串比對）
    全部是行為測試：真的呼叫 `approve()` / `rollback()`，把 `cache.schedule_warm`
    換成假的，斷言它真的被呼叫、而且帶著正確的 tenant_id 與版本號。
    另外斷言**呼叫時序**：暖機必須排在交易提交之後、BM25 索引重建之後。
    這一條不是潔癖——暖機是背景工作、用另一條連線讀 kb_chunks，
    在交易提交前排出去就可能讀到尚未提交的舊內容，
    用舊知識產生答案再蓋上新版本號，比完全不暖機更糟。

    不連資料庫、不呼叫 LLM：用假的 conn/pool 依 SQL 關鍵字回腳本化的結果。
    要驗的是「有沒有排暖機、什麼時候排」，不是 SQL 本身（SQL 由真資料庫測試守）。
"""
from __future__ import annotations

import asyncio
import pathlib
import re
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".venv" / "Lib" / "site-packages"))
sys.path.insert(0, str(ROOT))

from app.admin_auth import Actor  # noqa: E402
from app import knowledge_changes  # noqa: E402
from app.knowledge_changes import (KnowledgeChangeError, approve,  # noqa: E402
                                   content_hash, published_content, reject, rollback)

TENANT_ID = 21
REQUEST_ID = 42
QUESTION = "運費多少？"
ANSWER = "滿千免運，未滿千元運費 80 元。"
CONTENT = published_content(QUESTION, ANSWER)
NEW_DOCUMENT_ID = 100
NEW_CHUNK_ID = 200
STATUS_IN_SQL = re.compile(r"SET status='(\w+)'")


def make_row(status: str = "pending") -> dict:
    """一筆 knowledge_change_requests。published_* 先填成「approve 會產生的樣子」，
    讓補償路徑的雜湊核對能過（假 conn 不會真的執行 UPDATE 的每個欄位）。"""
    return {
        "id": REQUEST_ID,
        "tenant_id": TENANT_ID,
        "target_chunk_id": None,          # 走「新增文件」那條，不必模擬既有段落
        "target_content_hash": None,
        "question": QUESTION,
        "proposed_answer": ANSWER,
        "serial": "KA-20260902-000042",
        "status": status,
        "previous_content": None,
        "previous_embedding": None,
        "previous_token_count": None,
        "published_chunk_id": NEW_CHUNK_ID,
        "published_document_id": NEW_DOCUMENT_ID,
        "published_content": CONTENT,
        "published_content_hash": content_hash(CONTENT),
        "published_embedding": "[0.000000]",
        "published_token_count": len(CONTENT),
    }


class FakeTransaction:
    """把提交／回滾寫進共用的事件流，好驗「暖機排在提交之後」。"""

    def __init__(self, events: list):
        self.events = events

    async def __aenter__(self):
        self.events.append("begin")
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.events.append("rollback" if exc_type else "commit")
        return False


class FakeConn:
    """依 SQL 關鍵字回腳本化結果的假連線。只認得本流程會下的那幾句。"""

    def __init__(self, row: dict, events: list, first_version: int):
        self.row = row
        self.events = events
        self._next_version = first_version

    def transaction(self):
        return FakeTransaction(self.events)

    async def fetchrow(self, sql, *args):
        if "knowledge_change_requests" in sql:
            return self.row
        raise AssertionError(f"沒有預期到的 fetchrow：{sql}")

    async def fetchval(self, sql, *args):
        if "INSERT INTO kb_versions" in sql:
            version = self._next_version
            self._next_version += 1
            self.events.append(f"bump:{version}")
            return version
        if "INSERT INTO kb_documents" in sql:
            return NEW_DOCUMENT_ID
        if "INSERT INTO kb_chunks" in sql:
            return NEW_CHUNK_ID
        if "SELECT content FROM kb_chunks" in sql:
            return self.row["published_content"]
        raise AssertionError(f"沒有預期到的 fetchval：{sql}")

    async def fetch(self, sql, *args):
        if "FROM kb_chunks" in sql:
            return [{"id": self.row["published_chunk_id"],
                     "content": self.row["published_content"]}]
        raise AssertionError(f"沒有預期到的 fetch：{sql}")

    async def execute(self, sql, *args):
        # 只回寫 status：補償路徑會重新讀這一列並依 status 決定要不要動作。
        found = STATUS_IN_SQL.search(sql)
        if found:
            self.row["status"] = found.group(1)
        if sql.strip().startswith("DELETE"):
            return "DELETE 1"
        return "UPDATE 1"


class SameConnectionPool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return self

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *args):
        return False


class FakeRetriever:
    def __init__(self, events: list, fail: bool = False):
        self.events = events
        self.fail = fail
        self.calls = 0

    async def build_bm25_index(self):
        self.calls += 1
        self.events.append("bm25")
        if self.fail:
            raise RuntimeError("index unavailable")


class CacheWarmAfterReviewTests(unittest.TestCase):
    """審核通過與撤回兩條路徑都要排暖機，而且要排在正確的時間點。"""

    def setUp(self):
        self.events: list = []
        self.warm_calls: list[tuple] = []
        self.supervisor = Actor(None, "sv", "測試主管", "supervisor", frozenset({TENANT_ID}))

        def fake_schedule_warm(pool, tenant_id, version):
            self.events.append("warm")
            self.warm_calls.append((pool, tenant_id, version))
            return object()

        self.patches = [
            patch("app.cache.schedule_warm", new=fake_schedule_warm),
            patch("app.knowledge_changes.embed", new=AsyncMock(return_value=[0.0] * 1024)),
        ]
        for item in self.patches:
            item.start()
        self.addCleanup(lambda: [item.stop() for item in self.patches])

    def _app(self, row: dict, *, first_version: int, index_fails: bool = False):
        conn = FakeConn(row, self.events, first_version)
        pool = SameConnectionPool(conn)
        retriever = FakeRetriever(self.events, fail=index_fails)
        app = SimpleNamespace(state=SimpleNamespace(pool=pool, retriever=retriever))
        return app, pool

    # ---------------- 通過 ----------------

    def test_approve_schedules_warm_after_commit(self):
        app, pool = self._app(make_row("pending"), first_version=7)
        asyncio.run(approve(app, self.supervisor, REQUEST_ID, "核准"))

        self.assertEqual(self.warm_calls, [(pool, TENANT_ID, 7)],
                         "審核通過必須用剛升好的版本號排一次暖機")
        self._assert_warm_after_commit_and_index()

    # ---------------- 回滾 ----------------

    def test_rollback_schedules_warm_after_commit(self):
        app, pool = self._app(make_row("published"), first_version=9)
        asyncio.run(rollback(app, self.supervisor, REQUEST_ID, "撤回"))

        self.assertEqual(self.warm_calls, [(pool, TENANT_ID, 9)],
                         "撤回同樣讓快取整組失效，必須排暖機")
        self._assert_warm_after_commit_and_index()

    def _assert_warm_after_commit_and_index(self):
        """暖機是背景工作，排早了會讀到尚未提交的舊內容 / 舊索引。"""
        self.assertIn("warm", self.events)
        warm_at = self.events.index("warm")
        self.assertIn("commit", self.events[:warm_at],
                      f"暖機排在交易提交之前，會讀到未提交的資料：{self.events}")
        self.assertIn("bm25", self.events[:warm_at],
                      f"暖機排在索引重建之前，會拿舊段落生成答案：{self.events}")
        self.assertNotIn("commit", self.events[warm_at:])

    # ---------------- 不該暖的時候不要花錢 ----------------

    def test_rejected_request_never_warms(self):
        """退件不動知識內容也不升版，快取還有效，暖機是純浪費。"""
        row = make_row("pending")
        conn = FakeConn(row, self.events, 7)
        pool = SameConnectionPool(conn)
        asyncio.run(reject(pool, self.supervisor, REQUEST_ID, "資料不足"))
        self.assertEqual(self.warm_calls, [])
        self.assertNotIn("bump:7", self.events)

    def test_non_pending_approve_raises_and_never_warms(self):
        app, _ = self._app(make_row("published"), first_version=7)
        with self.assertRaises(KnowledgeChangeError) as raised:
            asyncio.run(approve(app, self.supervisor, REQUEST_ID, "核准"))
        self.assertEqual(str(raised.exception), "REQUEST_NOT_PENDING")
        self.assertEqual(self.warm_calls, [])

    # ---------------- 補償路徑同樣升版，同樣要補回 ----------------

    def test_failed_index_refresh_warms_with_compensated_version(self):
        app, pool = self._app(make_row("pending"), first_version=7, index_fails=True)
        with self.assertRaises(KnowledgeChangeError) as raised:
            asyncio.run(approve(app, self.supervisor, REQUEST_ID, "核准"))
        self.assertEqual(str(raised.exception), "INDEX_REFRESH_FAILED_REVERTED")
        # 發布升到 7、補償回復又升到 8；有效的是 8，暖機只能排這一個。
        self.assertEqual(self.warm_calls, [(pool, TENANT_ID, 8)])

    def test_failed_rollback_index_refresh_warms_with_compensated_version(self):
        app, pool = self._app(make_row("published"), first_version=9, index_fails=True)
        with self.assertRaises(KnowledgeChangeError) as raised:
            asyncio.run(rollback(app, self.supervisor, REQUEST_ID, "撤回"))
        self.assertEqual(str(raised.exception), "ROLLBACK_INDEX_REFRESH_FAILED")
        self.assertEqual(self.warm_calls, [(pool, TENANT_ID, 10)])


class WarmSchedulerContractTests(unittest.TestCase):
    """本模組是在交易裡升版的，所以只能借用 cache 的排程函式而不是 bump_version()。

    這一條驗的是介面事實：`cache.bump_version` 收的是 pool（會自己開新連線），
    無法加入既有交易；`cache.schedule_warm` 才是本呼叫點用得上的那一半。
    介面若被改動，這裡會紅，提醒重新檢查交易時序的結論。
    """

    def test_bump_version_opens_its_own_connection(self):
        from app import cache

        events: list = []

        class RecordingConn:
            async def fetchval(self, sql, *args):
                events.append("fetchval")
                return 3

        class RecordingPool:
            def acquire(self):
                events.append("acquire")
                return self

            async def __aenter__(self):
                return RecordingConn()

            async def __aexit__(self, *args):
                return False

        with patch("app.cache.schedule_warm", new=lambda *a, **kw: None):
            version = asyncio.run(cache.bump_version(RecordingPool(), TENANT_ID))

        self.assertEqual(version, 3)
        # 它自己 acquire 一條連線才下 SQL＝不可能跑在呼叫端已開著的交易裡，
        # 所以本模組（在交易內升版）只能借用 schedule_warm，不能改呼叫 bump_version。
        self.assertEqual(events, ["acquire", "fetchval"])


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
