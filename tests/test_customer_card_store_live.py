"""顧客卡背景補寫的接線，拿真的 PostgreSQL 跑一次。

**這個檔案不證明模型判得準。** 這裡的 `classify` 是替身，驗的是它回來之後
store 有沒有把事情做對：有沒有寫進去、寫的是不是模型的答案、會員頁會不會
取到那一張、同一場對話會不會同時跑兩個、顧客有沒有被拖慢。

模型本身的活證在 `evidence/ut-customer-card-qwen-20260906/`：
21 場正式庫真實對話、真的本機 Ollama、真的記帳（21 筆 succeeded）。

三個安靜失敗，各一條測試守著：

  1. **補寫的卡沒有蓋過同步那張。** 卡是 INSERT 不是 UPDATE，會員頁取 id 最大的
     那一筆。補寫的若不是最新的一筆，畫面就顯示保守版本，而且不會報錯。
  2. **顧客被拖慢。** `refresh_conversation_memory` 是每則訊息都會 await 的。
     它一旦自己去等模型，每位顧客每句話都多等 5～15 秒，沒有任何錯誤訊息。
  3. **判不出來時把好卡蓋掉。** 模型沒話說時若照樣補寫一張空卡，
     結果比不開這個功能還糟。
"""
import asyncio
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from db_isolated_schema import IsolatedSchemaTestCase  # noqa: E402
from app import customer_card as cc, store as store_mod  # noqa: E402
from app.store import CUSTOMER_CARD_PREFIX, Store  # noqa: E402


class CustomerCardRefineTests(IsolatedSchemaTestCase):
    WHAT = "顧客卡背景補寫（誰蓋過誰、顧客有沒有被拖慢、判不出來時不亂寫）"
    PREFIX = "qf_card_refine"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.pool.acquire() as conn:
            svc = await conn.fetchval(
                "INSERT INTO services (name, slug) VALUES ('t','t') RETURNING id")
            self.tenant_id = await conn.fetchval(
                "INSERT INTO tenants (name, slug, service_id) VALUES ($1,$2,$3)"
                " ON CONFLICT (slug) DO UPDATE SET name = EXCLUDED.name RETURNING id",
                "Fit-Notes", "fit-notes", svc)
            self.conv_id = await conn.fetchval(
                "INSERT INTO conversations (tenant_id, channel, external_user_id)"
                " VALUES ($1,'web','card-refine') RETURNING id", self.tenant_id)
            for text in ("怎麼退貨", "那運費呢", "晚霜要怎麼用"):
                await conn.execute(
                    "INSERT INTO messages (conversation_id, role, content)"
                    " VALUES ($1,'user',$2)", self.conv_id, text)
        self.store = Store(self.pool)
        store_mod._card_refine_seen.clear()
        store_mod._card_refine_inflight.clear()

    async def _cards(self):
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT content FROM messages WHERE conversation_id=$1"
                " AND model_used='memory-card' ORDER BY id", self.conv_id)
        return [r["content"].removeprefix(CUSTOMER_CARD_PREFIX) for r in rows]

    def _fake_classify(self, labels):
        async def classify(*_a, **_k):
            return labels
        return mock.patch.object(cc, "classify", classify)

    async def test_the_refined_card_is_the_one_the_member_page_will_read(self):
        """會員頁取 id 最大的那筆，所以補寫的必須是最後一筆。"""
        await self.store.refresh_conversation_memory(self.conv_id)
        # 挑一個關鍵詞比對**判不出來**的標籤當標記：這段對話沒出現「益生菌」
        # 之類的字，所以「健康保健」只可能來自模型。用正則也會判出的標籤當標記，
        # 這條測試就永遠綠——不管補寫有沒有真的發生（第一版就是這樣寫錯的）。
        with mock.patch.object(store_mod.settings, "qwen_customer_card_enabled", True), \
             self._fake_classify(cc.CardLabels(identities=["電商顧客/會員"],
                                               topics=["健康保健"], source="qwen")):
            wrote = await self.store.refine_customer_card_with_qwen(self.conv_id)
        self.assertTrue(wrote)
        cards = await self._cards()
        self.assertGreaterEqual(len(cards), 2)
        self.assertIn("關注方向：健康保健", cards[-1])
        # 同步那一張還在（不是被改掉的），只是不再是最新的一張。
        self.assertNotIn("健康保健", cards[0])
        self.assertIn("保養/膚況", cards[0])

    async def test_the_customer_path_never_waits_for_the_model(self):
        """`refresh_conversation_memory` 自己不呼叫模型。

        這是整個設計的前提：它每則訊息都會被 await 一次。
        用替身讓模型「跑很久」，同步那一步照樣要立刻回來。
        """
        async def never_returns(*_a, **_k):
            await asyncio.sleep(30)
        with mock.patch.object(store_mod.settings, "qwen_customer_card_enabled", True), \
             mock.patch.object(cc, "classify", never_returns):
            await asyncio.wait_for(
                self.store.refresh_conversation_memory(self.conv_id), timeout=10)
        # 背景任務還掛著，但顧客那一輪已經結束了。收乾淨再離開。
        for task in list(store_mod._card_refine_tasks):
            task.cancel()

    async def test_a_model_with_nothing_to_say_does_not_overwrite_the_good_card(self):
        await self.store.refresh_conversation_memory(self.conv_id)
        before = await self._cards()
        with mock.patch.object(store_mod.settings, "qwen_customer_card_enabled", True), \
             self._fake_classify(cc.CardLabels(source="qwen", reasons=("model_declined",))):
            wrote = await self.store.refine_customer_card_with_qwen(self.conv_id)
        self.assertFalse(wrote)
        self.assertEqual(await self._cards(), before)

    async def test_the_switch_being_off_writes_nothing(self):
        with mock.patch.object(store_mod.settings, "qwen_customer_card_enabled", False):
            self.assertFalse(await self.store.refine_customer_card_with_qwen(self.conv_id))
        self.assertEqual(await self._cards(), [])

    async def test_two_refinements_of_one_conversation_do_not_both_write(self):
        """同一場對話同時只跑一個，第二個直接跳過。

        擋這件事的是程序內的 in-flight 集合，不是資料庫的 advisory lock——
        資料庫鎖要一直握著連線，而這條路徑實測要 2～15 秒，
        十場同時補卡就會把 max_size=10 的連線池佔滿、讓顧客的訊息排隊。
        """
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow(*_a, **_k):
            started.set()
            await release.wait()
            return cc.CardLabels(identities=["電商顧客/會員"], topics=["健康保健"],
                                 source="qwen")

        with mock.patch.object(store_mod.settings, "qwen_customer_card_enabled", True), \
             mock.patch.object(cc, "classify", slow):
            first = asyncio.create_task(
                self.store.refine_customer_card_with_qwen(self.conv_id))
            await started.wait()
            second = await self.store.refine_customer_card_with_qwen(self.conv_id)
            release.set()
            self.assertTrue(await first)
        self.assertFalse(second, "第二個工作應該被 in-flight 集合擋掉")
        self.assertEqual(len(await self._cards()), 1)

    async def test_the_card_carries_the_brands_own_vocabulary_end_to_end(self):
        """跑完整條同步路徑：品牌從資料庫查出來，卡上要是 Fit-Notes 的詞。"""
        await self.store.refresh_conversation_memory(self.conv_id)
        card = (await self._cards())[-1]
        self.assertIn("保養/膚況", card)
        for uttec_only in ("外出安全", "日照/長照機構", "清潔/防潑水"):
            self.assertNotIn(uttec_only, card)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
