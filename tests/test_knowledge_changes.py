from pathlib import Path
import asyncio
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / ".venv" / "Lib" / "site-packages"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 直接執行本檔時也找得到 db_guard

from dotenv import load_dotenv
load_dotenv(ROOT / ".env")
import asyncpg

import db_guard
import db_isolated_schema

from app.admin_auth import Actor
from app.knowledge_changes import (KnowledgeChangeError, approve, propose, published_content,
                                   rollback, validate_customer_text)


class KnowledgeChangeTests(unittest.TestCase):
    def test_valid_traditional_chinese_answer(self):
        q, a = validate_customer_text("鞋墊怎麼安裝？", "把鞋墊平整放入鞋內，再依 App 指示完成綁定即可。")
        self.assertEqual(published_content(q, a), f"{q}\n{a}")

    def test_japanese_korean_english_allowed_but_kana_suffix_cannot_bypass(self):
        allowed = [
            ("会社について教えてください", "会社の製品を紹介します。"),
            ("身体に使えますか", "安全上の注意を確認してください。"),
            ("日本の学校について教えてください", "学校向けの製品をご案内します。"),
            ("この製品は日本国内で使えますか", "日本国内での利用方法をご案内します。"),
            ("学生向けの国際サービスですか", "学生向けサービスをご案内します。"),
            ("회사 제품을 소개해 주세요", "안전 안내를 확인해 주세요."),
            ("Please introduce the company", "Here is our product overview."),
        ]
        for question, answer in allowed:
            self.assertEqual(validate_customer_text(question, answer), (question, answer))
        with self.assertRaisesRegex(KnowledgeChangeError, "SIMPLIFIED_CHINESE_DENIED"):
            validate_customer_text("请介绍鞋垫あ", "鞋垫支持定位功能。")
        for attack in ("请介绍鞋垫あいう", "请介绍鞋垫가나다", "これは请介绍鞋垫です"):
            with self.assertRaisesRegex(KnowledgeChangeError, "SIMPLIFIED_CHINESE_DENIED"):
                validate_customer_text(attack, "這是繁體回答。")
        for simplified in ("学校有什么产品", "国内学生怎么使用", "国际服务怎么申请"):
            with self.assertRaisesRegex(KnowledgeChangeError, "SIMPLIFIED_CHINESE_DENIED"):
                validate_customer_text(simplified, "這是繁體回答。")

    def test_denies_simplified_internal_reference_and_length(self):
        cases = [
            ("怎么安装", "照著步驟操作", "SIMPLIFIED_CHINESE_DENIED"),
            ("怎麼安裝", "參考 qa://secret.xlsx", "INTERNAL_REFERENCE_DENIED"),
            ("請參考 qa://secret", "請依照步驟操作", "INTERNAL_REFERENCE_DENIED"),
            ("怎麼安裝", "參考 qa : // secret", "INTERNAL_REFERENCE_DENIED"),
            ("怎麼安裝", "參考 internal://secret", "INTERNAL_REFERENCE_DENIED"),
            ("怎麼安裝", "好" * 301, "ANSWER_LENGTH_INVALID"),
            ("", "答案", "QUESTION_LENGTH_INVALID"),
        ]
        for question, answer, code in cases:
            with self.assertRaises(KnowledgeChangeError) as raised:
                validate_customer_text(question, answer)
            self.assertEqual(str(raised.exception), code)

    def test_schema_has_version_and_actor_fields(self):
        schema = (ROOT / "sql/009-knowledge-change-workflow.sql").read_text(encoding="utf-8")
        for marker in ("serial", "target_chunk_id", "previous_content", "published_content",
                       "proposer_user_id", "reviewer_user_id", "rolled_back_at"):
            self.assertIn(marker, schema)


class SameConnectionPool:
    def __init__(self, conn): self.conn = conn
    def acquire(self): return self
    async def __aenter__(self): return self.conn
    async def __aexit__(self, *args): return False


class FakeRetriever:
    def __init__(self): self.fail = False; self.calls = 0
    async def build_bm25_index(self):
        self.calls += 1
        if self.fail:
            raise RuntimeError("index unavailable")


class KnowledgeChangeDatabaseTests(unittest.IsolatedAsyncioTestCase):
    """在隔離 schema 裡驗提案／核准／撤回流程。

    原本這裡直接連正式庫、包在一個 rollback 的交易裡、還依賴正式資料
    （tenants 得先有 slug='uttec' 那一筆）。2026-09-02 之後測試一律走
    db_guard（庫名保證是 *_test），資料自己建，跑完整個 schema 丟掉。
    """

    WHAT = "知識修訂的提案／核准／撤回流程，"

    async def asyncSetUp(self):
        dsn = db_guard.require_database(self, self.WHAT)
        self.schema = None
        try:
            self.conn = await asyncio.wait_for(asyncpg.connect(dsn), timeout=10)
        except Exception as exc:
            db_guard.database_unavailable(self, f"連不上資料庫：{exc}", self.WHAT)
        try:
            self.schema = await db_isolated_schema.create(
                self.conn, "knowchg",
                extra_migrations=("009-knowledge-change-workflow.sql",))
            # create() 之後 search_path 是「隔離 schema, public」。這裡保留 public，
            # 因為 app 端的 $n::vector 轉型需要 public 的 pgvector 型別；
            # 測試庫（*_test）的 public 是空的，落過去只會報錯不會碰到正式資料。
            self.tenant_id = await self.conn.fetchval(
                """INSERT INTO tenants(slug, name, service_id)
                   VALUES('uttec', '隔離測試品牌',
                          (SELECT id FROM services ORDER BY id LIMIT 1))
                   RETURNING id""")
        except Exception:
            await self.conn.close()
            raise
        self.pool = SameConnectionPool(self.conn)
        self.retriever = FakeRetriever()
        self.app = SimpleNamespace(state=SimpleNamespace(pool=self.pool, retriever=self.retriever))
        self.admin = Actor(None, "test-admin", "測試管理員", "admin", frozenset(), True)
        self.supervisor = Actor(None, "test-supervisor", "測試主管", "supervisor",
                                frozenset({self.tenant_id}))
        self.agent = Actor(None, "test-agent", "測試客服", "agent", frozenset({self.tenant_id}))
        self.embed_mock = AsyncMock(return_value=[0.0] * 1024)
        self.embed_patch = patch("app.knowledge_changes.embed", new=self.embed_mock)
        self.embed_patch.start()

    async def asyncTearDown(self):
        self.embed_patch.stop()
        if self.schema:
            await db_isolated_schema.drop(self.conn, self.schema)
        await self.conn.close()

    async def _request_id(self, reason):
        return await self.conn.fetchval(
            "SELECT id FROM knowledge_change_requests WHERE reason=$1 ORDER BY id DESC LIMIT 1", reason)

    async def test_pending_publish_and_rollback_real_database(self):
        serial = await propose(self.pool, self.agent, self.tenant_id, "隔離測試怎麼做？",
                               "先建立待審提案，核准後才會發布。", "db-flow-evidence")
        request_id = await self._request_id("db-flow-evidence")
        self.assertTrue(serial.startswith("KA-"))
        self.assertEqual(await self.conn.fetchval(
            "SELECT status FROM knowledge_change_requests WHERE id=$1", request_id), "pending")
        await approve(self.app, self.supervisor, request_id, "核准測試")
        row = await self.conn.fetchrow("SELECT * FROM knowledge_change_requests WHERE id=$1", request_id)
        self.assertEqual(row["status"], "published")
        self.assertIsNotNone(row["published_version"])
        await rollback(self.app, self.supervisor, request_id, "撤回測試")
        row = await self.conn.fetchrow("SELECT * FROM knowledge_change_requests WHERE id=$1", request_id)
        self.assertEqual(row["status"], "rolled_back")
        self.assertEqual(row["rollback_username"], "test-supervisor")
        self.assertIsNotNone(row["rolled_back_version"])
        self.assertIsNone(await self.conn.fetchval(
            "SELECT id FROM kb_documents WHERE id=$1", row["published_document_id"]))

    async def test_authorized_brand_manager_can_propose_and_approve_same_request(self):
        serial = await propose(
            self.pool,
            self.supervisor,
            self.tenant_id,
            "品牌管理人可以自己修回答嗎？",
            "可以，但仍要先建立修訂提案，再核准發布並保留版本紀錄。",
            "single-person-authority-evidence",
        )
        request_id = await self._request_id("single-person-authority-evidence")
        await approve(self.app, self.supervisor, request_id, "單人全權但流程留痕")
        row = await self.conn.fetchrow("SELECT * FROM knowledge_change_requests WHERE id=$1", request_id)
        self.assertEqual(row["serial"], serial)
        self.assertEqual(row["status"], "published")
        self.assertEqual(row["proposer_username"], "test-supervisor")
        self.assertEqual(row["reviewer_username"], "test-supervisor")
        self.assertIsNotNone(row["published_version"])
        self.assertIsNotNone(row["published_content_hash"])
        self.assertIn("品牌管理人可以自己修回答嗎？", row["published_content"])

    async def test_agent_review_and_cross_tenant_are_denied(self):
        await propose(self.pool, self.agent, self.tenant_id, "權限測試？", "只有主管可以核准。",
                      "rbac-evidence")
        request_id = await self._request_id("rbac-evidence")
        with self.assertRaisesRegex(KnowledgeChangeError, "REVIEW_ROLE_REQUIRED"):
            await approve(self.app, self.agent, request_id)
        outsider = Actor(None, "other-supervisor", "其他主管", "supervisor", frozenset({-1}))
        with self.assertRaisesRegex(KnowledgeChangeError, "TENANT_FORBIDDEN"):
            await approve(self.app, outsider, request_id)
        self.assertEqual(await self.conn.fetchval(
            "SELECT status FROM knowledge_change_requests WHERE id=$1", request_id), "pending")

    async def test_index_failure_compensates_to_pending(self):
        await propose(self.pool, self.admin, self.tenant_id, "索引失敗怎麼辦？",
                      "系統會自動回復，不留下半發布版本。", "index-failure-evidence")
        request_id = await self._request_id("index-failure-evidence")
        self.retriever.fail = True
        with self.assertRaisesRegex(KnowledgeChangeError, "INDEX_REFRESH_FAILED_REVERTED"):
            await approve(self.app, self.admin, request_id)
        row = await self.conn.fetchrow("SELECT * FROM knowledge_change_requests WHERE id=$1", request_id)
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["published_document_id"])
        self.assertEqual(await self.conn.fetchval(
            "SELECT count(*) FROM kb_documents WHERE category='internal-approved' AND title LIKE $1",
            f"%{row['serial']}%"), 0)

    async def test_target_drift_and_newer_version_block_rollback(self):
        document_id = await self.conn.fetchval("""INSERT INTO kb_documents(tenant_id,title,category)
            VALUES($1,'版本測試','manual') RETURNING id""", self.tenant_id)
        chunk_id = await self.conn.fetchval("""INSERT INTO kb_chunks(
            tenant_id,document_id,chunk_index,content,token_count) VALUES($1,$2,0,'原始內容',4) RETURNING id""",
                                            self.tenant_id, document_id)
        await propose(self.pool, self.agent, self.tenant_id, "版本問題？", "第一版回答。",
                      "version-evidence", chunk_id)
        request_id = await self._request_id("version-evidence")
        await self.conn.execute("UPDATE kb_chunks SET content='提案後被改動' WHERE id=$1", chunk_id)
        with self.assertRaisesRegex(KnowledgeChangeError, "TARGET_VERSION_DRIFT"):
            await approve(self.app, self.supervisor, request_id)
        await self.conn.execute("UPDATE kb_chunks SET content='原始內容' WHERE id=$1", chunk_id)
        await approve(self.app, self.supervisor, request_id)
        await self.conn.execute("UPDATE kb_chunks SET content='後續更新版本' WHERE id=$1", chunk_id)
        with self.assertRaisesRegex(KnowledgeChangeError, "ROLLBACK_VERSION_CONFLICT"):
            await rollback(self.app, self.supervisor, request_id)
        self.assertEqual(await self.conn.fetchval("SELECT content FROM kb_chunks WHERE id=$1", chunk_id),
                         "後續更新版本")

    async def test_rollback_index_failure_reapplies_published_version(self):
        await propose(self.pool, self.admin, self.tenant_id, "撤回索引失敗？",
                      "系統會重新套回已發布版。", "rollback-index-evidence")
        request_id = await self._request_id("rollback-index-evidence")
        await approve(self.app, self.admin, request_id)
        before = await self.conn.fetchrow("SELECT * FROM knowledge_change_requests WHERE id=$1", request_id)
        self.embed_mock.side_effect = RuntimeError("embedding must not be called during snapshot rollback")
        self.retriever.fail = True
        with self.assertRaisesRegex(KnowledgeChangeError, "ROLLBACK_INDEX_REFRESH_FAILED"):
            await rollback(self.app, self.admin, request_id)
        after = await self.conn.fetchrow("SELECT * FROM knowledge_change_requests WHERE id=$1", request_id)
        self.assertEqual(after["status"], "published")
        self.assertEqual(await self.conn.fetchval("SELECT content FROM kb_chunks WHERE id=$1",
                                                 before["published_chunk_id"]), before["published_content"])

    async def test_new_document_with_extra_chunk_blocks_cascade_rollback(self):
        await propose(self.pool, self.admin, self.tenant_id, "文件所有權測試？",
                      "撤回不可刪除後續新增的內容。", "document-ownership-evidence")
        request_id = await self._request_id("document-ownership-evidence")
        await approve(self.app, self.admin, request_id)
        row = await self.conn.fetchrow("SELECT * FROM knowledge_change_requests WHERE id=$1", request_id)
        await self.conn.execute("""INSERT INTO kb_chunks(tenant_id,document_id,chunk_index,content,token_count)
            VALUES($1,$2,1,'後續合法新增段落',8)""", self.tenant_id, row["published_document_id"])
        with self.assertRaisesRegex(KnowledgeChangeError, "ROLLBACK_VERSION_CONFLICT"):
            await rollback(self.app, self.admin, request_id)
        self.assertEqual(await self.conn.fetchval(
            "SELECT count(*) FROM kb_chunks WHERE document_id=$1", row["published_document_id"]), 2)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
