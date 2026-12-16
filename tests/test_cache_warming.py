"""知識庫更新後的快取暖機：驗它會補、會省、也會在該停的時候停。

背景（2026-09-02 查真實資料庫）：
    answer_cache 有 205 筆，但 kb_versions 在 08-29 的 reindex 之後跳到 13／14，
    照版本比對只剩 2 筆有效（品牌 2 是 0 筆），`last_used_at` 最新停在 08-25。
    也就是說失效機制運作正常，壞掉的是「失效之後沒有人把常用問題補回來」。

    這一組測試守的就是那個缺口：`bump_version()` 之後要自動排暖機、
    暖機要有花錢上限、而且不可以把「用舊知識產生的答案」寫成有效快取。

這裡全部用假的 pool 與假的 ChatCore，不連資料庫也不呼叫 LLM——
要驗的是流程與上限，不是生成品質。
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import sys
import unittest
import unittest.mock
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".venv" / "Lib" / "site-packages"))
sys.path.insert(0, str(ROOT))

from app import cache  # noqa: E402


class FakeTenant:
    def __init__(self, tenant_id: int = 7):
        self.id = tenant_id
        self.slug = "warmtest"
        self.name = "暖機測試品牌"


class FakeReply:
    """夠 is_cacheable 與 warm_questions 用的最小 Reply。"""

    def __init__(self, text="這是答案。", handoff=False, handoff_reason=None,
                 cited_chunk_ids=(1,)):
        self.text = text
        self.handoff = handoff
        self.handoff_reason = handoff_reason
        self.cited_chunk_ids = list(cited_chunk_ids)
        self.sources = ["https://example.com/a"]
        self.top_score = 0.9
        self.model_used = "flash"
        self.latency_ms = 10


class FakeCore:
    """記錄被問了哪些題目與帶了什麼參數，並依腳本回覆或拋錯。"""

    def __init__(self, replies=None, raises=False):
        self.asked: list[str] = []
        self.kwargs: list[dict] = []
        self._replies = replies or {}
        self._raises = raises

    async def handle(self, question, tenant, lang="zh-TW", **kw):
        self.asked.append(question)
        self.kwargs.append(kw)
        if self._raises:
            raise RuntimeError("供應商掛了")
        return self._replies.get(question, FakeReply())


class _NullPool:
    """warm_questions 只把 pool 轉手給 current_version / lookup / store，
    這三個在測試裡都會被 patch 掉，所以 pool 本身不需要能連線。"""


def run(coro):
    return asyncio.run(coro)


class WarmQuestionsTests(unittest.TestCase):
    """暖機迴圈本身：收錄判準、命中略過、失敗中止、版本漂移中止。"""

    def setUp(self):
        self.tenant = FakeTenant()
        self.pool = _NullPool()
        self.stored: list[tuple] = []

    def _patched(self, *, version=5, lookup_result=None, store_result=1):
        async def fake_current_version(pool, tenant_id):
            return version() if callable(version) else version

        async def fake_lookup(pool, tenant_id, question, *a, **kw):
            return lookup_result(question) if callable(lookup_result) else lookup_result

        async def fake_store(pool, tenant_id, question, answer, **kw):
            self.stored.append((tenant_id, question, kw.get("expect_version")))
            return store_result

        return (patch.object(cache, "current_version", fake_current_version),
                patch.object(cache, "lookup", fake_lookup),
                patch.object(cache, "store", fake_store))

    def _warm(self, core, questions, **kw):
        patches = self._patched(**{k: v for k, v in kw.items()
                                   if k in {"version", "lookup_result", "store_result"}})
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])
        return run(cache.warm_questions(
            self.pool, core, self.tenant, questions,
            expect_version=kw.get("expect_version"),
            report=kw.get("report"),
        ))

    def test_generates_and_stores_missing_questions(self):
        core = FakeCore()
        result = self._warm(core, ["運費多少", "怎麼退貨"], expect_version=5)
        self.assertEqual(result["created"], 2)
        self.assertEqual(core.asked, ["運費多少", "怎麼退貨"])
        self.assertEqual([s[1] for s in self.stored], ["運費多少", "怎麼退貨"])

    def test_store_carries_expect_version(self):
        """寫入一定要帶當初看到的版本號，否則版本核對形同虛設。"""
        core = FakeCore()
        self._warm(core, ["運費多少"], expect_version=5)
        self.assertEqual(self.stored[0][2], 5)

    def test_handle_gets_a_usable_usage_context(self):
        """暖機一定要帶用量台帳的 subject 這一對，否則走到 LLM 的題目全部失敗。

        2026-09-02 實測：舊版 warm_cache.py 沒帶，`適用對象`「核心特色」這種
        真的要生成的題目一律 USAGE_LEDGER_BEGIN_FAILED——工具早就暖不了東西。
        UsageContext 的規則是「沒有 conversation_id 就必須有 subject_kind+subject_id」，
        而 subject_id 只收 uuid 或 sha256 的字樣，所以這裡連格式一起驗。
        """
        from app.usage_ledger import SUBJECT_KINDS, UsageContext

        core = FakeCore()
        self._warm(core, ["運費多少"], expect_version=5)
        kw = core.kwargs[0]
        self.assertEqual(kw.get("subject_kind"), "cache")
        self.assertIn("cache", SUBJECT_KINDS)
        # 真的組得出一個合法的 UsageContext 才算數（__post_init__ 會驗格式）
        UsageContext(object(), 7, kw["request_id"],
                     subject_kind=kw["subject_kind"], subject_id=kw["subject_id"])

    def test_already_cached_question_costs_no_llm_call(self):
        core = FakeCore()
        result = self._warm(core, ["運費多少"], expect_version=5,
                            lookup_result={"similarity": 0.99, "answer": "舊答案"})
        self.assertEqual(result["hit"], 1)
        self.assertEqual(result["created"], 0)
        self.assertEqual(core.asked, [], "已在快取的題目不可以再花一次生成費用")

    def test_handoff_reply_is_never_stored(self):
        """紅線一：轉真人的話術與被閘門攔下的幻覺，暖機一樣不可以收。"""
        core = FakeCore(replies={
            "可以退款嗎": FakeReply(handoff=True, handoff_reason="high_risk"),
            "有沒有出處": FakeReply(handoff=True, handoff_reason="fabricated_citation"),
            "沒引用": FakeReply(cited_chunk_ids=[]),
        })
        result = self._warm(core, ["可以退款嗎", "有沒有出處", "沒引用"], expect_version=5)
        self.assertEqual(result["skipped"], 3)
        self.assertEqual(self.stored, [], f"不該寫入任何一筆，卻寫了 {self.stored}")

    def test_consecutive_failures_stop_the_run(self):
        """供應商掛掉時繼續跑只是把預算燒在必定失敗的呼叫上。"""
        core = FakeCore(raises=True)
        with patch.dict(os.environ, {cache.WARM_MAX_FAILURES_ENV: "2"}):
            result = self._warm(core, [f"題目{i}" for i in range(10)], expect_version=5)
        self.assertEqual(result["aborted"], "too_many_failures")
        self.assertEqual(len(core.asked), 2, "連續失敗 2 次之後就不該再問了")

    def test_version_change_aborts_before_writing_stale_answer(self):
        """暖到一半知識庫又變了 → 立刻停，不可以把舊知識的答案寫成有效快取。"""
        seen = {"n": 0}

        def drifting_version():
            seen["n"] += 1
            return 5 if seen["n"] <= 1 else 6

        core = FakeCore()
        result = self._warm(core, ["第一題", "第二題", "第三題"],
                            expect_version=5, version=drifting_version)
        self.assertEqual(result["aborted"], "version_changed")
        self.assertEqual(core.asked, ["第一題"])
        self.assertEqual(len(self.stored), 1)

    def test_report_callback_sees_every_question(self):
        seen = []
        core = FakeCore(replies={"轉真人": FakeReply(handoff=True, handoff_reason="x")})
        self._warm(core, ["正常題", "轉真人"], expect_version=5,
                   report=lambda kind, q, detail="": seen.append((kind, q)))
        self.assertEqual(seen, [("created", "正常題"), ("skipped", "轉真人")])


class RecordingPool:
    """記下每一次 fetchval 的 SQL，用來確認「有沒有真的寫進去」。"""

    def __init__(self, result=99):
        self.calls: list[str] = []
        self._result = result

    def acquire(self):
        outer = self

        class _Ctx:
            async def __aenter__(self):
                class _Conn:
                    async def fetchval(self, sql, *a, **kw):
                        outer.calls.append(sql)
                        return outer._result
                return _Conn()

            async def __aexit__(self, *exc):
                return False
        return _Ctx()

    @property
    def inserted(self) -> bool:
        return any("INSERT INTO answer_cache" in sql for sql in self.calls)


class StoreVersionGuardTests(unittest.TestCase):
    """store() 的版本核對：這是「不給顧客過期答案」的最後一道。

    兩條一起看才有意義——只驗「版本不符時沒寫」，把核對整段拿掉也還是綠的
    （因為向量化會先失敗），所以同時驗「版本相符時真的有寫」。
    """

    def _store(self, expect_version, actual_version):
        pool = RecordingPool()

        async def fake_current_version(_pool, tenant_id):
            return actual_version

        async def fake_embed(text):
            return [0.1] * 1024

        with patch.object(cache, "current_version", fake_current_version), \
             patch.object(cache, "embed", fake_embed):
            result = run(cache.store(pool, 7, "問題", "答案",
                                     cited_chunk_ids=[1],
                                     expect_version=expect_version))
        return result, pool

    def test_store_writes_when_version_still_matches(self):
        result, pool = self._store(expect_version=8, actual_version=8)
        self.assertEqual(result, 99)
        self.assertTrue(pool.inserted, "版本相符時應該要真的寫進去")

    def test_store_refuses_when_version_moved_on(self):
        result, pool = self._store(expect_version=8, actual_version=9)
        self.assertIsNone(result)
        self.assertFalse(pool.inserted, "版本已變就不可以有任何寫入")


class ScheduleWarmTests(unittest.TestCase):
    """bump_version 之後的排程行為：要排、不可以擋、要能關、要能收斂。"""

    def setUp(self):
        cache.set_warm_target_resolver(lambda tenant_id: (FakeCore(), FakeTenant(tenant_id)))
        self.addCleanup(cache.set_warm_target_resolver, None)
        self.addCleanup(cache._warm_tasks.clear)

    def test_bump_version_schedules_a_warm_task(self):
        """這一條就是這次修的缺口本身：升版之後必須有人負責把快取補回來。"""
        scheduled = []

        class FakeConn:
            async def fetchval(self, *a, **kw):
                return 14

        class FakePool:
            def acquire(self):
                class _Ctx:
                    async def __aenter__(self_inner):
                        return FakeConn()

                    async def __aexit__(self_inner, *exc):
                        return False
                return _Ctx()

        async def scenario():
            with patch.object(cache, "schedule_warm",
                              lambda pool, tid, ver: scheduled.append((tid, ver))):
                return await cache.bump_version(FakePool(), 21)

        version = run(scenario())
        self.assertEqual(version, 14)
        self.assertEqual(scheduled, [(21, 14)])

    def test_schedule_returns_immediately_and_waits_before_working(self):
        """暖機不可以擋住 reindex：排程本身要立刻回，實際工作要延遲後才開始。"""
        started = []

        async def scenario():
            with patch.dict(os.environ, {cache.WARM_DELAY_ENV: "30"}):
                async def spy(pool, tenant_id, version):
                    started.append(tenant_id)

                with patch.object(cache, "_warm_after_bump", spy):
                    task = cache.schedule_warm(_NullPool(), 21, 14)
                self.assertIsNotNone(task)
                # 還沒讓出控制權，工作連開始都還沒開始
                self.assertEqual(started, [])
                await asyncio.sleep(0)
                task.cancel()

        run(scenario())

    def test_can_be_switched_off(self):
        async def scenario():
            with patch.dict(os.environ, {cache.WARM_ENABLED_ENV: "0"}):
                return cache.schedule_warm(_NullPool(), 21, 14)

        self.assertIsNone(run(scenario()))

    def test_zero_budget_means_no_warming(self):
        async def scenario():
            with patch.dict(os.environ, {cache.WARM_LIMIT_ENV: "0"}):
                return cache.schedule_warm(_NullPool(), 21, 14)

        self.assertIsNone(run(scenario()))

    def test_new_bump_cancels_the_previous_warm(self):
        """連續 bump 只留最後一次：前一次要暖的是已經過期的版本。"""
        async def scenario():
            with patch.dict(os.environ, {cache.WARM_DELAY_ENV: "30"}):
                first = cache.schedule_warm(_NullPool(), 21, 14)
                second = cache.schedule_warm(_NullPool(), 21, 15)
                await asyncio.sleep(0)
                cancelled = first.cancelled() or first.cancelling() > 0
                second.cancel()
                await asyncio.sleep(0)
                return cancelled, first is not second

        cancelled, distinct = run(scenario())
        self.assertTrue(distinct)
        self.assertTrue(cancelled, "舊的暖機工作沒有被取消")

    def test_no_warming_when_service_is_not_running(self):
        """命令列腳本或測試裡借不到 ChatCore，就不要排一個註定空轉的工作。"""
        cache.set_warm_target_resolver(lambda tenant_id: None)

        async def scenario():
            return cache.schedule_warm(_NullPool(), 21, 14)

        self.assertIsNone(run(scenario()))

    def test_no_event_loop_means_no_task(self):
        self.assertIsNone(cache.schedule_warm(_NullPool(), 21, 14))


class WarmBudgetTests(unittest.TestCase):
    """花錢上限的算法本身。"""

    def test_default_limit_is_bounded(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(cache.WARM_LIMIT_ENV, None)
            self.assertEqual(cache.warm_limit(), 20)

    def test_limit_is_capped_even_if_someone_sets_it_huge(self):
        with patch.dict(os.environ, {cache.WARM_LIMIT_ENV: "9999"}):
            self.assertEqual(cache.warm_limit(), 200)

    def test_garbage_values_fall_back_to_the_default(self):
        with patch.dict(os.environ, {cache.WARM_LIMIT_ENV: "abc",
                                     cache.WARM_DELAY_ENV: "abc"}):
            self.assertEqual(cache.warm_limit(), 20)
            self.assertEqual(cache._warm_delay(), 20.0)


class LookupShortCircuitTests(unittest.TestCase):
    """快取是空的時候，不要為了一定落空的查詢去付一次 embedding。"""

    def test_empty_cache_skips_embedding(self):
        embedded = []

        async def fake_embed(text):
            embedded.append(text)
            return [0.0] * 1024

        async def fake_current_version(pool, tenant_id):
            return 14

        async def no_valid_rows(pool, tenant_id, version):
            return False

        with patch.object(cache, "embed", fake_embed), \
             patch.object(cache, "current_version", fake_current_version), \
             patch.object(cache, "_has_valid_rows", no_valid_rows):
            got = run(cache.lookup(_NullPool(), 21, "運費多少"))

        self.assertIsNone(got)
        self.assertEqual(embedded, [], "沒有有效快取時不該算向量")


class DefaultWarmTargetTests(unittest.TestCase):
    """暖機借用的 ChatCore 絕不能自己寫快取。

    2026-09-02 Codex 審查抓到、主線獨立確認的時序洞：服務的 ChatCore 帶著
    pool，`handle()` 成功後會走自己的 `_cache_store()`，那條路沒有
    expect_version——版本在生成期間升級時，舊答案會蓋著新版本號寫進快取，
    外層帶 expect_version 的防線輪不到出手。所以 `_default_warm_target`
    只借服務的 retriever，ChatCore 要重新包、pool=None。
    """

    def _fake_service(self):
        retriever = object()
        service_pool = object()

        class _ServiceCore:
            pass

        core = _ServiceCore()
        core.retriever = retriever

        class _Registry:
            def by_id(self, _):
                return FakeTenant()

        class _State:
            pass

        state = _State()
        state.core = core
        state.tenants = _Registry()
        state.pool = service_pool

        class _App:
            pass

        class _Main:
            pass

        app = _App(); app.state = state
        main = _Main(); main.app = app
        return main, core, retriever, service_pool

    def test_warm_core_shares_the_retriever_but_cannot_store_cache(self):
        main, service_core, retriever, service_pool = self._fake_service()
        with unittest.mock.patch.dict(sys.modules, {"app.main": main}):
            got = cache._default_warm_target(7)
        self.assertIsNotNone(got)
        warm_core, tenant = got
        self.assertIsNot(warm_core, service_core,
                         "把服務的 ChatCore 原樣借出去，內層寫入就沒有 expect_version 防線")
        self.assertIs(warm_core.retriever, retriever, "貴的 retriever 要借，不能重建")
        self.assertIsNone(warm_core._pool, "pool 必須是 None，_cache_store 才會直接 return")
        self.assertIs(warm_core._usage_pool, service_pool, "台帳照記，暖機花費不能隱形")

    def test_no_service_pool_means_no_warming(self):
        main, _, _, _ = self._fake_service()
        main.app.state.pool = None
        with unittest.mock.patch.dict(sys.modules, {"app.main": main}):
            self.assertIsNone(cache._default_warm_target(7))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
