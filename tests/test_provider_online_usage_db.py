"""線上呼叫的計費串接：每一次真的花錢，都要在帳本上留下一筆對得起來的紀錄。

這在驗什麼、為什麼重要：

`tests/test_usage_ledger_db.py` 驗的是帳本本身的規則。這個檔案驗的是**接線**——
`app/llm.py` 與 `app/chat_core.py` 有沒有真的把帳本接上去。接線斷掉的樣子很安靜：
模型照常回答、顧客沒有感覺，只有月底的帳單對不上。所以這裡用一個假的供應商
（不打外部 API），跑完整條路徑，再回資料庫確認：

  1. **不記帳就不准花錢**：帳本掛掉時，`llm.complete` 必須在呼叫供應商**之前**就中止。
     順序反過來的話，帳本壞掉的那段時間會變成完全沒有紀錄的花費。
  2. **用量取自供應商回報的官方數字**：input/output token 要照抄供應商回的 usage，
     不能自己估。估出來的數字沒辦法跟帳單對帳。
  3. **紀錄綁在正確的租戶與對話上**，否則成本歸屬是錯的。
  4. **供應商的原始 request id 只能以雜湊落地**，而且帳本沒有任何欄位放得下
     提示詞、問題、答案或原始錯誤訊息——這張表會被拿來做成本分析，
     不該成為顧客對話內容的第二個副本。
  5. **後台試問不可以寫進答案快取**：試問是管理員自己打的假問句，
     若進了快取，之後真的顧客問類似問題就會拿到這個答案。

這個檔案原本只有 `async def main()`，pytest 收集到 0 個測試，
所以上面整組保護從來沒有在任何一次 `verify.sh` 裡跑過。

寫入一律在隨機命名的隔離 schema 裡進行（見 tests/db_isolated_schema.py），
不碰正式資料表；沒有資料庫時的處置走共用閘門 tests/db_guard.py。
"""
from __future__ import annotations

import pathlib
import sys
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # 直接執行本檔時也找得到共用模組

import db_isolated_schema
from app import line_menu, llm
from app.chat_core import ChatCore
from app.retrieval import Chunk, ScoredChunk
from app.usage_ledger import UsageContext, UsageLedgerUnavailable

WHAT = "線上呼叫與計費帳本的接線（沒記帳就不准花錢），"

# 後台試問用的問句與知識庫內容。挑一句 line_menu 接不住、只能靠知識庫回答的話，
# 這樣才會真的走到模型，計費路徑才驗得到。測試裡有一行斷言在守這個前提。
PREVIEW_QUESTION = "這款商品的保固期限是多久"
PREVIEW_ANSWER = "保固期限說明"


class FakeCompletions:
    """假的供應商端點。回傳的形狀照 OpenAI 相容 API，包含官方 usage 欄位。"""

    def __init__(self, content="metered answer"):
        self.calls = 0
        self.content = content

    async def create(self, **kwargs):
        self.calls += 1
        return SimpleNamespace(
            id="raw-provider-request",
            model="deepseek-live-shape",
            usage=SimpleNamespace(
                prompt_tokens=13, completion_tokens=5,
                prompt_tokens_details=None, completion_tokens_details=None,
            ),
            choices=[SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(content=self.content),
            )],
        )


class BrokenPool:
    """連線一取就炸的連線池，用來模擬帳本掛掉。"""

    def acquire(self):
        class Broken:
            async def __aenter__(self):
                raise RuntimeError("ledger unavailable")

            async def __aexit__(self, *args):
                return False

        return Broken()


class LedgerUnavailableTests(unittest.IsolatedAsyncioTestCase):
    """這一項不需要資料庫：帳本掛掉時，供應商一次都不能被呼叫到。"""

    async def test_provider_is_never_called_when_the_ledger_is_down(self):
        fake = FakeCompletions()
        with mock.patch.object(llm._client.chat, "completions", fake):
            ctx = UsageContext(BrokenPool(), 1, uuid.uuid4(),
                               subject_kind="admin_preview", subject_id=str(uuid.uuid4()))
            with self.assertRaises(UsageLedgerUnavailable):
                await llm.complete("system", [], usage_context=ctx, operation="llm_main")
        self.assertEqual(
            fake.calls, 0,
            "帳本掛掉時仍然呼叫了供應商：這段時間的花費不會留下任何紀錄")


class OnlineUsageDatabaseTests(db_isolated_schema.IsolatedSchemaTestCase):
    WHAT = WHAT
    PREFIX = "qf_online"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.pool.acquire() as conn:
            service = await conn.fetchval("SELECT id FROM services ORDER BY id LIMIT 1")
            self.tenant = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'online-usage','Online Ledger','{}') RETURNING id", service)
            self.conversation = await conn.fetchval(
                "INSERT INTO conversations(tenant_id,channel,external_user_id)"
                " VALUES($1,'web','online-user') RETURNING id", self.tenant)

    async def test_one_completion_writes_one_settled_event_with_official_usage(self):
        fake = FakeCompletions()
        request_id = uuid.uuid4()
        with mock.patch.object(llm._client.chat, "completions", fake):
            ctx = UsageContext(self.pool, self.tenant, request_id, self.conversation,
                               subject_kind="customer_chat")
            answer = await llm.complete(
                "system", [{"role": "user", "content": "must-not-persist"}],
                usage_context=ctx, operation="llm_main")
        self.assertEqual(answer, "metered answer")
        self.assertEqual(fake.calls, 1)
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM provider_usage_events WHERE request_id=$1", request_id)
        self.assertEqual(len(rows), 1, "一次呼叫只能記一筆帳")
        row = rows[0]
        self.assertEqual(row["tenant_id"], self.tenant)
        self.assertEqual(row["conversation_id"], self.conversation)
        self.assertEqual(row["status"], "succeeded")
        self.assertEqual(row["dispatch_status"], "dispatched")
        self.assertEqual(row["usage_state"], "reported")
        # 這兩個數字必須完全等於供應商回報的 usage，不能是估算。
        self.assertEqual((row["input_tokens"], row["output_tokens"]), (13, 5))
        # 實際用到的型號也要照抄——供應商可能把請求路由到別的型號，價錢不一樣。
        self.assertEqual(row["actual_model"], "deepseek-live-shape")
        self.assertTrue(row["provider_request_id_hash"])
        self.assertNotIn("raw-provider-request", row["provider_request_id_hash"])

    async def test_the_ledger_has_nowhere_to_store_conversation_content(self):
        async with self.pool.acquire() as conn:
            columns = {r["column_name"] for r in await conn.fetch(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_schema=$1 AND table_name='provider_usage_events'",
                self.schema)}
        forbidden = {"prompt", "question", "answer", "context", "raw_error"} & columns
        self.assertEqual(
            forbidden, set(),
            f"帳本多了會裝下對話內容的欄位 {forbidden}；成本表不該變成對話內容的副本")

    async def test_admin_preview_is_metered_but_never_cached(self):
        # 後台試問走的是同一條回答路徑，但它的答案不可以留在答案快取裡：
        # 那是管理員自己編的問句，之後真的顧客問到類似問題會直接拿到它。
        #
        # 問句必須是一句「只能靠知識庫回答」的話。ChatCore 在進模型之前會先問
        # `line_menu.detect()`，命中的話直接回罐頭答案、完全不呼叫模型，
        # 這一項就等於沒驗到。原本用的「請說明定位功能」後來被 line_menu 收編成
        # product_features，測試因此驗了個空——所以下面先擋一次，
        # 哪天這句也被收編，失敗訊息會直接說原因，而不是丟一段對不起來的答案。
        self.assertIsNone(
            line_menu.detect(PREVIEW_QUESTION),
            f"「{PREVIEW_QUESTION}」已經會被 line_menu 直接回答，不會走到模型。"
            "請換一句仍需知識庫作答的問句，否則這項測試驗不到計費路徑。")

        class PreviewRetriever:
            async def search(self, query, tenant_id, *, usage_context, use_memory_cache):
                assert use_memory_cache is False, "試問不該吃記憶體快取，否則驗不到真實路徑"
                return [ScoredChunk(
                    Chunk(991, PREVIEW_ANSWER, "產品", "https://example.com/product"), 0.9, 1)]

        preview_response = ('{"answerable":true,"answer":"%s [chunk:991]",'
                            '"cited_chunk_ids":[991],"confidence":0.9}' % PREVIEW_ANSWER)
        preview_request = uuid.uuid4()
        preview_tenant = SimpleNamespace(
            id=self.tenant, extra_high_risk_keywords=[], relevance_threshold=0.5,
            categories=[], free_shipping_hint="", default_lang="zh-TW",
        )
        async with self.pool.acquire() as conn:
            cache_before = await conn.fetchval(
                "SELECT count(*) FROM answer_cache WHERE tenant_id=$1", self.tenant)
        with mock.patch.object(llm._client.chat, "completions",
                               FakeCompletions(preview_response)):
            result = await ChatCore(
                PreviewRetriever(), pool=None, usage_pool=self.pool,
                use_embedding_memo=False,
            ).handle(PREVIEW_QUESTION, preview_tenant, request_id=preview_request,
                     subject_kind="admin_preview", subject_id=str(preview_request))
        self.assertIn(PREVIEW_ANSWER, result.text)
        async with self.pool.acquire() as conn:
            cache_after = await conn.fetchval(
                "SELECT count(*) FROM answer_cache WHERE tenant_id=$1", self.tenant)
            events = await conn.fetch(
                "SELECT operation,status FROM provider_usage_events WHERE request_id=$1",
                preview_request)
        self.assertEqual(cache_before, cache_after,
                         "後台試問的答案被寫進答案快取了，之後真的顧客會拿到它")
        self.assertEqual([(r["operation"], r["status"]) for r in events],
                         [("llm_main", "succeeded")],
                         "一次試問應該剛好留下一筆已結算的 llm_main 帳")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
