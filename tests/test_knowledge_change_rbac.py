"""知識審核的權限閘門：不靠資料庫也要驗得到。

這個檔案原本十二條斷言全部是「把 app/knowledge_changes.py 讀成字串再 assertIn」，
守的卻是「客服不能自己核准知識」「不能改別的品牌」這種權限紅線。
用 grep 驗權限有兩個問題：改寫法就紅（例如把條件抽成函式）、改行為卻不紅
（例如把 raise 改成 pass 而字串還在）。2026-09-02 由另一條工線指出。

真正的行為驗證在 `tests/test_knowledge_changes.py::test_agent_review_and_cross_tenant_are_denied`，
但**那些測試沒有資料庫就會 skip**——於是最需要保護的東西在最脆弱的環境裡沒人守。
所以這裡改成用假連線驗同樣的閘門：不碰資料庫，但真的呼叫 approve()。
"""
import asyncio
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / ".venv" / "Lib" / "site-packages"))
sys.path.insert(0, str(ROOT))

from app.admin_auth import Actor
from app import knowledge_changes
from app.knowledge_changes import KnowledgeChangeError

TENANT = 7
OTHER_TENANT = 99


class _PoolMustNotBeTouched:
    """角色不對的時候，連線都不該借。借了就是檢查放在太後面。"""

    def acquire(self):
        raise AssertionError("角色檢查應該在借連線之前就擋下來，不該碰到資料庫")


class _Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _ConnWithOneRow:
    def __init__(self, row):
        self.row = row
        self.queries = []

    def transaction(self):
        return _Transaction()

    async def fetchrow(self, sql, *args):
        self.queries.append(sql)
        return self.row


class _PoolWith:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        conn = self.conn

        class _Acquire:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False

        return _Acquire()


class _App:
    def __init__(self, pool):
        self.state = type("S", (), {"pool": pool})()


def _pending_row(tenant_id):
    return {"id": 1, "status": "pending", "tenant_id": tenant_id}


class ReviewRoleGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_agent_cannot_approve_and_never_reaches_the_database(self):
        agent = Actor(None, "test-agent", "測試客服", "agent", frozenset({TENANT}))
        app = _App(_PoolMustNotBeTouched())
        with self.assertRaisesRegex(KnowledgeChangeError, "REVIEW_ROLE_REQUIRED"):
            await knowledge_changes.approve(app, agent, 1)

    async def test_agent_cannot_rollback_either(self):
        """核准擋住了、回滾沒擋，等於沒擋——回滾一樣會改動線上知識。"""
        agent = Actor(None, "test-agent", "測試客服", "agent", frozenset({TENANT}))
        app = _App(_PoolMustNotBeTouched())
        with self.assertRaisesRegex(KnowledgeChangeError, "REVIEW_ROLE_REQUIRED"):
            await knowledge_changes.rollback(app, agent, 1)


class TenantIsolationGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_supervisor_of_another_brand_is_refused(self):
        outsider = Actor(None, "other-supervisor", "其他品牌主管", "supervisor",
                         frozenset({OTHER_TENANT}))
        conn = _ConnWithOneRow(_pending_row(TENANT))
        app = _App(_PoolWith(conn))
        with self.assertRaisesRegex(KnowledgeChangeError, "TENANT_FORBIDDEN"):
            await knowledge_changes.approve(app, outsider, 1)

    async def test_the_tenant_check_is_not_so_broad_it_blocks_admins(self):
        """admin 跨品牌是設計上允許的。少了這條，把檢查寫成「一律擋」也會全綠。"""
        admin = Actor(None, "test-admin", "測試管理員", "admin", frozenset(), True)
        conn = _ConnWithOneRow(_pending_row(TENANT))
        app = _App(_PoolWith(conn))
        with self.assertRaises(Exception) as caught:
            await knowledge_changes.approve(app, admin, 1)
        # admin 會走過權限檢查、往下撞在假連線缺的東西上；
        # 只要不是 TENANT_FORBIDDEN 就證明它沒被租戶檢查擋住。
        self.assertNotIn("TENANT_FORBIDDEN", str(caught.exception))

    async def test_a_request_that_is_not_pending_is_refused_before_tenant_check(self):
        supervisor = Actor(None, "test-supervisor", "測試主管", "supervisor",
                           frozenset({TENANT}))
        conn = _ConnWithOneRow({"id": 1, "status": "approved", "tenant_id": TENANT})
        app = _App(_PoolWith(conn))
        with self.assertRaisesRegex(KnowledgeChangeError, "REQUEST_NOT_PENDING"):
            await knowledge_changes.approve(app, supervisor, 1)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
