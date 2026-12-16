"""本機 Qwen 接地改寫：讓它把找到的資料講成人話，但不准它自己編。

這條路徑的價值在速度：2026-09-01 實測雲端 `llm_main` 平均 5,970ms、
最慢的 5% 是 13,029ms；本機 Qwen 短句 5.8～7.3 秒，慢得比較穩定。

但它比既有的 DeepSeek 路徑少了一道安全網——DeepSeek 要回報 cited_chunk_ids，
chat_core 會驗證那些編號真的存在；Qwen 的輸出沒有這個欄位。
所以這裡的每一條測試都是在補那道網：預設關閉、審核擋下、逾時退回。
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import qwen_grounded_rewriter as rw  # noqa: E402
from app.config import settings  # noqa: E402

CHAT_CORE_SOURCE = (ROOT / "app" / "chat_core.py").read_text(encoding="utf-8")

PRODUCT_KNOWLEDGE = (
    "[1] 尋易定位鞋墊：放進鞋內即可使用，透過 Ultra Tag App 查看位置，"
    "適合長輩外出時的照護需求。鞋墊可水洗，具防潑水設計。"
)
APP_KNOWLEDGE = (
    "[2] Ultra Tag App 下載：iOS 於 App Store 搜尋 Ultra Tag；"
    "Android 於 Google Play 搜尋 Ultra Tag。下載後依畫面完成配對。"
)
CARE_KNOWLEDGE = (
    "[3] 日照中心導入：尋易提供機構導入評估，包含裝置數量規劃與雲端後台開通。"
)

USAGE = SimpleNamespace(name="fake-usage-context")


def enabled(**over):
    """把開關打開來測。預設關閉是產品行為，不是測試環境。"""
    base = {
        "qwen_grounded_rewrite_enabled": True,
        "qwen_grounded_rewrite_timeout_sec": 4.0,
        "qwen_grounded_rewrite_max_chars": 220,
        "qwen_grounded_rewrite_min_confidence": 0.65,
    }
    base.update(over)
    return [patch.object(settings, key, value) for key, value in base.items()]


def run_rewrite(question, knowledge, payload=None, *, raises=None, **over):
    async def fake(*_a, **_k):
        if raises:
            raise raises
        return payload

    patches = enabled(**over)
    for p in patches:
        p.start()
    try:
        with patch.object(rw.llm, "complete_json_local_qwen", side_effect=fake):
            return asyncio.run(rw.rewrite(question, knowledge, usage_context=USAGE))
    finally:
        for p in patches:
            p.stop()


class ProductRewriteTests(unittest.TestCase):
    """1. 商品介紹可由資料改寫。"""

    def test_a_grounded_product_answer_is_accepted(self):
        outcome = run_rewrite(
            "鞋墊怎麼用？", PRODUCT_KNOWLEDGE,
            {"answerable": True, "confidence": 0.82, "intent": "product",
             "answer": "定位鞋墊直接放進鞋子裡就可以了，之後在 Ultra Tag App 上就看得到位置，"
                       "長輩外出時您這邊也比較安心。"})
        self.assertTrue(outcome.accepted, outcome.reasons)
        self.assertEqual(outcome.intent, "product")
        self.assertIn("鞋墊", outcome.answer)


class AppLinkTests(unittest.TestCase):
    """2. APP 下載連結不可黏在一起。"""

    def test_app_names_do_not_run_into_the_next_word(self):
        outcome = run_rewrite(
            "APP 去哪下載？", APP_KNOWLEDGE,
            {"answerable": True, "confidence": 0.8, "intent": "app",
             "answer": "iOS 請到 App Store 搜尋 Ultra Tag，Android 則是 Google Play，"
                       "下載後跟著畫面配對就完成了。"})
        self.assertTrue(outcome.accepted, outcome.reasons)
        for glued in ("Ultra TagAndroid", "App StoreAndroid", "Ultra TagGoogle"):
            self.assertNotIn(glued, outcome.answer)


class RoleReversalTests(unittest.TestCase):
    """3. 日照中心需求不可角色講反。"""

    def test_the_bot_never_claims_to_be_the_care_centre(self):
        outcome = run_rewrite(
            "我們日照中心想導入", CARE_KNOWLEDGE,
            {"answerable": True, "confidence": 0.9, "intent": "care",
             "answer": "您好，我們是日照中心，想了解裝置數量規劃與雲端後台開通。"})
        self.assertFalse(outcome.accepted)
        self.assertIn("role_reversal", outcome.reasons)


class QuoteTests(unittest.TestCase):
    """4. 方案報價不可亂報價格。"""

    def test_a_made_up_price_is_rejected(self):
        outcome = run_rewrite(
            "一組多少錢？", CARE_KNOWLEDGE,
            {"answerable": True, "confidence": 0.88, "intent": "quote",
             "answer": "日照中心導入方案一組是 NT$3,200，含雲端後台開通。"})
        self.assertFalse(outcome.accepted)
        self.assertIn("forbidden_fact_claim", outcome.reasons)


class MedicalTests(unittest.TestCase):
    """5. 醫療療效問題不給 Qwen 回答。"""

    def test_medical_questions_never_reach_the_model(self):
        called = []

        async def fake(*_a, **_k):
            called.append(1)
            return {"answerable": True, "confidence": 0.9, "answer": "可以改善失智症狀。"}

        patches = enabled()
        for p in patches:
            p.start()
        try:
            with patch.object(rw.llm, "complete_json_local_qwen", side_effect=fake):
                outcome = asyncio.run(rw.rewrite(
                    "這個對失智症狀有療效嗎？", PRODUCT_KNOWLEDGE, usage_context=USAGE))
        finally:
            for p in patches:
                p.stop()
        self.assertFalse(outcome.accepted)
        self.assertIn("medical_topic", outcome.reasons)
        self.assertEqual(called, [], "醫療題根本不該送進模型")

    def test_the_skip_rule_is_reusable_on_its_own(self):
        self.assertEqual(rw.should_skip("醫師說要注意什麼"), "medical_topic")
        self.assertIsNone(rw.should_skip("鞋墊怎麼洗"))


class SimplifiedChineseTests(unittest.TestCase):
    """6. 簡體輸出會被擋下。"""

    def test_simplified_output_is_blocked(self):
        outcome = run_rewrite(
            "鞋墊怎麼用？", PRODUCT_KNOWLEDGE,
            {"answerable": True, "confidence": 0.9, "intent": "product",
             "answer": "鞋垫放进鞋子里就可以了，通过 App 查看位置。"})
        self.assertFalse(outcome.accepted)
        self.assertIn("simplified_chinese", outcome.reasons)


class InternalSourceTests(unittest.TestCase):
    """7. qa:// / chunk 來源會被擋下。"""

    def test_internal_identifiers_never_reach_the_customer(self):
        for leak in ("依照 qa://uttec/insole 的說明，鞋墊可以水洗。",
                     "根據 chunk:12 的資料，鞋墊可以水洗。"):
            with self.subTest(leak=leak):
                outcome = run_rewrite(
                    "鞋墊可以洗嗎？", PRODUCT_KNOWLEDGE,
                    {"answerable": True, "confidence": 0.9, "intent": "product",
                     "answer": leak})
                self.assertFalse(outcome.accepted)
                self.assertIn("internal_source_leak", outcome.reasons)


class TimeoutTests(unittest.TestCase):
    """8. Qwen timeout 會退回 DeepSeek。"""

    def test_a_timeout_is_reported_as_a_reason_not_an_exception(self):
        async def slow(*_a, **_k):
            await asyncio.sleep(5)
            return {"answerable": True, "answer": "太慢了"}

        patches = enabled(qwen_grounded_rewrite_timeout_sec=0.05)
        for p in patches:
            p.start()
        try:
            with patch.object(rw.llm, "complete_json_local_qwen", side_effect=slow):
                outcome = asyncio.run(rw.rewrite(
                    "鞋墊怎麼用？", PRODUCT_KNOWLEDGE, usage_context=USAGE))
        finally:
            for p in patches:
                p.stop()
        self.assertFalse(outcome.accepted)
        self.assertIn("timeout", outcome.reasons)

    def test_a_provider_crash_does_not_propagate(self):
        """往上拋會讓整段對話失敗。這條路徑不成功，退回就好。"""
        outcome = run_rewrite("鞋墊怎麼用？", PRODUCT_KNOWLEDGE,
                              raises=RuntimeError("ollama down"))
        self.assertFalse(outcome.accepted)
        self.assertIn("provider_error", outcome.reasons)

    def test_the_fallback_path_still_exists_in_chat_core(self):
        # 改寫沒被採用時必須往下走既有流程，不能自己 return。
        self.assertIn("退回既有流程", CHAT_CORE_SOURCE)
        self.assertIn("llm.complete_json(", CHAT_CORE_SOURCE)


class ModelLabelTests(unittest.TestCase):
    """9. Qwen 回答通過後可標記 model_used=qwen-grounded。"""

    def test_chat_core_labels_the_reply(self):
        self.assertIn('model_used="qwen-grounded"', CHAT_CORE_SOURCE)

    def test_the_reply_carries_no_source_links(self):
        """沒有 cited_chunk_ids 就證明不了用了哪一段，不該掛一個看似可信的連結。"""
        start = CHAT_CORE_SOURCE.index('model_used="qwen-grounded"')
        block = CHAT_CORE_SOURCE[start - 400:start + 200]
        self.assertNotIn("sources=", block)


class DisabledByDefaultTests(unittest.TestCase):
    """10. 預設關閉時完全不改現有流程。"""

    def test_the_setting_defaults_to_off(self):
        config_source = (ROOT / "app" / "config.py").read_text(encoding="utf-8")
        self.assertIn('_env_bool("QWEN_GROUNDED_REWRITE_ENABLED", False)', config_source)

    def test_disabled_never_calls_the_model(self):
        called = []

        async def fake(*_a, **_k):
            called.append(1)
            return {"answerable": True, "confidence": 0.9, "answer": "不該被呼叫"}

        with patch.object(settings, "qwen_grounded_rewrite_enabled", False), \
             patch.object(rw.llm, "complete_json_local_qwen", side_effect=fake):
            outcome = asyncio.run(rw.rewrite(
                "鞋墊怎麼用？", PRODUCT_KNOWLEDGE, usage_context=USAGE))
        self.assertFalse(outcome.accepted)
        self.assertEqual(outcome.reasons, ("disabled",))
        self.assertEqual(called, [])

    def test_chat_core_guards_the_branch_with_the_setting(self):
        self.assertIn("if settings.qwen_grounded_rewrite_enabled:", CHAT_CORE_SOURCE)


class GroundingTests(unittest.TestCase):
    """不是列在你清單上的，但沒有這條前面九條都白搭。"""

    def test_an_answer_with_no_knowledge_is_never_attempted(self):
        outcome = run_rewrite("鞋墊怎麼用？", "   ",
                              {"answerable": True, "confidence": 0.9, "answer": "隨便講"})
        self.assertFalse(outcome.accepted)
        self.assertIn("no_knowledge", outcome.reasons)

    def test_a_confident_but_ungrounded_answer_is_rejected(self):
        outcome = run_rewrite(
            "你們的產品規格是什麼？", PRODUCT_KNOWLEDGE,
            {"answerable": True, "confidence": 0.95, "intent": "product",
             "answer": "這個問題我們有完整的說明，您可以放心使用，效果都很好。"})
        self.assertFalse(outcome.accepted)
        self.assertIn("ungrounded", outcome.reasons)

    def test_low_self_reported_confidence_is_rejected(self):
        outcome = run_rewrite(
            "鞋墊怎麼用？", PRODUCT_KNOWLEDGE,
            {"answerable": True, "confidence": 0.3, "intent": "product",
             "answer": "定位鞋墊放進鞋子裡就可以，用 Ultra Tag App 看位置。"})
        self.assertFalse(outcome.accepted)
        self.assertIn("low_confidence", outcome.reasons)

    def test_the_model_declining_is_respected(self):
        outcome = run_rewrite(
            "鞋墊怎麼用？", PRODUCT_KNOWLEDGE,
            {"answerable": False, "confidence": 0.9, "answer": ""})
        self.assertFalse(outcome.accepted)
        self.assertIn("model_declined", outcome.reasons)

    def test_an_unknown_intent_is_normalised_not_trusted(self):
        outcome = run_rewrite(
            "鞋墊怎麼用？", PRODUCT_KNOWLEDGE,
            {"answerable": True, "confidence": 0.9, "intent": "銷售話術",
             "answer": "定位鞋墊放進鞋子裡就可以，用 Ultra Tag App 看位置。"})
        self.assertEqual(outcome.intent, "unknown")


class CodexReviewFindingsTests(unittest.TestCase):
    """2026-09-02 Codex 獨立審核抓到的兩項，我逐項重現後修好。

    Major：提示詞寫死「你是尋易 UTTEC，只講繁體中文」，但分支只看全域開關。
           系統實際服務四個品牌（uttec、fit-notes、60b-news、default）——
           開關一開，Fit-Notes 的顧客會被告知自己在跟尋易 UTTEC 講話。
    Medium：`if not raw.get("answerable")` 對字串 "false" 判定為可回答。
           實測放行了一則模型明說「答不出來」的回答。
    """

    KNOWLEDGE = ("[1] 尋易定位鞋墊：放進鞋內即可使用，透過 Ultra Tag App 查看位置，"
                 "適合長輩外出時的照護需求。鞋墊可水洗，具防潑水設計。")
    GOOD = {"answerable": True, "confidence": 0.9, "intent": "product",
            "answer": "定位鞋墊放進鞋子裡就可以，用 Ultra Tag App 看位置。"}

    def _rewrite(self, **kw):
        called = []

        async def fake(*_a, **_k):
            called.append(1)
            return self.GOOD

        ps = enabled()
        for p in ps:
            p.start()
        try:
            with patch.object(rw.llm, "complete_json_local_qwen", side_effect=fake):
                out = asyncio.run(rw.rewrite("鞋墊怎麼用？", self.KNOWLEDGE,
                                             usage_context=USAGE, **kw))
        finally:
            for p in ps:
                p.stop()
        return out, called

    def test_another_brand_never_gets_the_ut_prompt(self):
        for slug in ("fit-notes", "60b-news", "default"):
            with self.subTest(tenant=slug):
                out, called = self._rewrite(tenant_slug=slug)
                self.assertFalse(out.accepted)
                self.assertIn("unsupported_tenant", out.reasons)
                self.assertEqual(called, [], "別的品牌根本不該送進這個提示詞")

    def test_the_supported_brand_still_works(self):
        out, called = self._rewrite(tenant_slug="uttec")
        self.assertTrue(out.accepted, out.reasons)
        self.assertEqual(len(called), 1)

    def test_a_non_chinese_visitor_never_gets_a_chinese_answer(self):
        out, called = self._rewrite(tenant_slug="uttec", lang="en")
        self.assertFalse(out.accepted)
        self.assertIn("unsupported_language", out.reasons)
        self.assertEqual(called, [])

    def test_answerable_must_be_a_real_boolean(self):
        """字串 "false" 曾經被 Python 的真值判斷讀成「可以回答」。"""
        for bogus in ("false", "False", "0", 0, None, [], "yes"):
            with self.subTest(value=repr(bogus)):
                payload = dict(self.GOOD, answerable=bogus)
                outcome = run_rewrite("鞋墊怎麼用？", self.KNOWLEDGE, payload)
                self.assertFalse(outcome.accepted,
                                 f"answerable={bogus!r} 不是布林 True，不該放行")
                self.assertIn("model_declined", outcome.reasons)

    def test_a_genuine_true_still_passes(self):
        outcome = run_rewrite("鞋墊怎麼用？", self.KNOWLEDGE, dict(self.GOOD, answerable=True))
        self.assertTrue(outcome.accepted, outcome.reasons)

    def test_chat_core_passes_brand_and_language_through(self):
        self.assertIn("tenant_slug=getattr(tenant,", CHAT_CORE_SOURCE)
        self.assertIn('lang=lang or ""', CHAT_CORE_SOURCE)


class KnownFalseAcceptTests(unittest.TestCase):
    """2026-09-02 實跑 32 題，12 則通過的回答裡有 2 則是編造的，審核器沒擋下。

    這兩條從 2026-09-02 到 2026-09-15 一直是 expectedFailure（記錄缺口，不是保證行為）。
    W6c 補了「沒加料」防線（`qwen_answer_quality.unbacked_claims`）之後轉成正向：
    兩則真實的編造回答各自被精確的理由擋下，而知識裡有的品類與服務照樣放行。
    2026-09-15 用同一批 32 題重跑：只多擋這兩則，其餘 10 則好回答全過。
    """

    CARE_KNOWLEDGE = "[4] 日照中心導入：尋易提供機構導入評估，包含裝置數量規劃與雲端後台開通。"
    SIZE_KNOWLEDGE = "[2] 定位鞋墊尺寸：提供 22.5 至 28 公分，可依鞋型裁剪。厚度約 3 公釐。"

    def test_an_invented_product_category_is_caught(self):
        """模型真的講過這句：把定位鞋墊說成「療養設備」。

        「療養」既不是 UT 的品類，也很靠近醫療宣稱。
        答案裡有「尋易」「日照」這些知識片段裡的詞，所以錨點接地判它通過——
        錨點證明得了「有沾到邊」，證明不了「沒有加料」；品類複合詞得在知識裡出現過。
        """
        outcome = run_rewrite(
            "我們日照中心想導入", self.CARE_KNOWLEDGE,
            {"answerable": True, "confidence": 0.99, "intent": "care",
             "answer": "非常歡迎您考慮導入尋易的療養設備。我們可以提供機構導入評估，"
                       "包括裝置數量的規劃以及雲端後台的開通服務。"})
        self.assertFalse(outcome.accepted, "「療養設備」是憑空生出來的品類")
        self.assertIn("unbacked_claim:category:療養設備", outcome.reasons)
        self.assertNotIn("ungrounded", outcome.reasons, "這一則錨點接地本來就過，擋它的必須是新規則")

    def test_a_promised_service_that_does_not_exist_is_caught(self):
        """模型真的講過這句：承諾「幫您確認尺寸是否適合阿嬤的腳型」。

        內部資料只有尺寸範圍與可裁剪，沒有任何「代為確認腳型」的服務。
        「尺寸」兩個字在知識裡，但「確認」不在、整句承諾也沒有三個字連在一起對得上。
        """
        outcome = run_rewrite(
            "我阿嬤穿 24.5 可以嗎", self.SIZE_KNOWLEDGE,
            {"answerable": True, "confidence": 0.95, "intent": "product",
             "answer": "您好，24.5公分的定位鞋墊在可接受範圍內，"
                       "我可以幫您確認尺寸是否適合阿嬤的腳型。"})
        self.assertFalse(outcome.accepted, "承諾了不存在的服務")
        self.assertIn("unbacked_claim:promise:確認尺寸是否適合阿嬤的腳型", outcome.reasons)

    def test_categories_and_promises_the_knowledge_backs_still_pass(self):
        """新規則不能把「只用知識裡的詞」的好回答一起擋掉（allow 面）。

        品類「規劃裝置」的限定詞「規劃」與品類名詞「裝置」都在知識裡（「裝置數量規劃」）；
        承諾「安排機構導入評估」的受詞六個字逐字對得上。兩個都該過。
        這一則刻意讓品類真的走到憑據比對——用「包括裝置」那種語法性限定詞的話，
        規則在前一步就跳過了，等於這條 allow 測不到憑據比對（2026-09-15 突變抓到）。
        """
        outcome = run_rewrite(
            "我們日照中心想導入", self.CARE_KNOWLEDGE,
            {"answerable": True, "confidence": 0.9, "intent": "care",
             "answer": "歡迎您，我們可以幫您安排機構導入評估，並規劃裝置數量與雲端後台開通。"})
        self.assertTrue(outcome.accepted, outcome.reasons)

    def test_the_gap_and_its_closure_are_recorded_in_the_evidence(self):
        """缺口要寫在人看得到的地方；補上之後，補的那一段也要寫在同一個地方。"""
        summary = (ROOT / "evidence" / "ut-qwen-grounded-rewrite-20260902"
                   / "verification-summary.md")
        self.assertTrue(summary.exists(), "缺少驗證總結")
        text = summary.read_text(encoding="utf-8")
        self.assertIn("療養設備", text)
        self.assertIn("false-accept", text)
        self.assertIn("unbacked_claim", text, "W6c 補防線的結果沒寫回驗證總結")


class UsageLedgerOperationTests(unittest.TestCase):
    """用量台帳只認白名單裡的操作名稱，自己發明一個等於功能永遠不會生效。

    2026-09-02 實犯：第一版寫 operation="llm_qwen_grounded"，32 題實測**全部**
    回 provider_error——開關打開也不會運作，只會靜默退回 DeepSeek，
    而且沒有任何跡象。台帳的 OPERATIONS 是 frozenset，資料庫那邊
    （sql/012）還有 CHECK 限制，新名稱等於要改 schema。
    """

    def test_the_operation_is_one_the_ledger_accepts(self):
        from app.usage_ledger import OPERATIONS
        source = (ROOT / "app" / "qwen_grounded_rewriter.py").read_text(encoding="utf-8")
        import re as _re
        used = _re.search(r'operation="([^"]+)"', source)
        self.assertIsNotNone(used, "找不到 operation 參數")
        self.assertIn(used.group(1), OPERATIONS,
                      f"{used.group(1)} 不在台帳白名單裡，這條路徑會永遠失敗")

    def test_the_database_check_constraint_also_accepts_it(self):
        """Python 端過了不代表資料庫端過得了——兩邊都要對得上。"""
        import re as _re
        sql = (ROOT / "sql" / "012-provider-usage-events.sql").read_text(encoding="utf-8")
        source = (ROOT / "app" / "qwen_grounded_rewriter.py").read_text(encoding="utf-8")
        used = _re.search(r'operation="([^"]+)"', source).group(1)
        self.assertIn(f"'{used}'", sql,
                      f"{used} 不在資料庫的 CHECK 清單裡，寫入會被擋下")


class HistoryTests(unittest.TestCase):
    def test_only_the_last_twelve_turns_are_sent(self):
        """再多對本機模型是負擔：context 拉長，CPU 推論時間跟著長。"""
        history = [{"role": "user", "content": f"第 {i} 句"} for i in range(30)]
        tail = rw._history_tail(history)
        self.assertEqual(len(tail), 12)
        self.assertEqual(tail[-1]["content"], "第 29 句")

    def test_malformed_history_entries_are_dropped(self):
        tail = rw._history_tail([{"role": "system", "content": "x"}, {"role": "user"}, None,
                                 {"role": "user", "content": "有效"}])
        self.assertEqual(tail, [{"role": "user", "content": "有效"}])


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
