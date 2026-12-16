"""顧客卡的品牌隔離、長對話收斂與 Qwen 退路。

守的是 2026-09-06 拿正式庫真實對話（唯讀）量到的兩個病：

  (a) 詞表是 UTTEC 的，別的品牌安靜地什麼都沒有——而且不只是空白：
      Fit-Notes 的 conv 84 問「運費多少錢」，被舊詞表的「多少錢」命中
      UTTEC 的機構詞而標成「方案報價」。空白只是沒幫上忙，貼錯會讓客服走錯方向。
  (b) 對話一長就全部亮起來：uttec conv 226（92 則）身份四個主題四個全亮，
      而那些命中多半來自顧客按的選單按鈕，不是他問的問題。

每一條測試都對著其中一個病，測試名稱直接寫那個病。
"""
import asyncio
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import customer_card as cc  # noqa: E402
from app.store import _card_refine_due, _infer_customer_card  # noqa: E402


def user(*texts):
    return [{"role": "user", "content": t} for t in texts]


class BrandIsolationTests(unittest.TestCase):
    """(a) 每個品牌只拿得到自己的詞。"""

    def test_fit_notes_gets_its_own_vocabulary_which_uttec_never_had(self):
        """晚霜、腸胃道、洗髮精——實測六場 fit-notes 對話，舊詞表一個都判不出來。"""
        labels = cc.fallback_labels(user("晚霜要怎麼用", "有推薦的益生菌嗎"), "fit-notes")
        self.assertIn("保養/膚況", labels.topics)
        self.assertIn("健康保健", labels.topics)

    def test_fit_notes_never_receives_uttec_only_labels(self):
        """跨品牌洩漏：保養品顧客不該被貼上長照機構、防潑水、外出安全。"""
        allowed = set(cc.taxonomy_for("fit-notes").topic_labels())
        allowed |= set(cc.taxonomy_for("fit-notes").identity_labels())
        for uttec_only in ("外出安全", "清潔/防潑水", "設備管理",
                           "日照/長照機構", "醫療院所/醫療人員", "物流/倉儲"):
            self.assertNotIn(uttec_only, allowed)

    def test_shipping_cost_no_longer_becomes_an_institutional_quote(self):
        """conv 84 的實犯：「運費多少錢」被舊詞表的「多少錢」判成「方案報價」。"""
        labels = cc.fallback_labels(user("怎麼退貨", "運費多少錢"), "fit-notes")
        self.assertNotIn("方案報價", labels.topics)
        self.assertIn("運費/配送", labels.topics)

    def test_a_news_brand_is_not_told_its_readers_are_shoppers(self):
        """60b-news 站上沒有東西可買，身份清單就不該有電商顧客。"""
        identities = cc.taxonomy_for("60b-news").identity_labels()
        self.assertNotIn("電商顧客/會員", identities)
        self.assertIn("讀者/訂閱者", identities)

    def test_an_unknown_brand_gets_the_generic_list_not_someone_elses(self):
        """第五個品牌上線時要少判幾件事（誠實），不是被貼上 UTTEC 的標籤。"""
        topics = cc.taxonomy_for("brand-that-does-not-exist-yet").topic_labels()
        self.assertIn("訂單查詢", topics)
        for brand_specific in ("外出安全", "保養/膚況", "隱私與條款"):
            self.assertNotIn(brand_specific, topics)

    def test_uttec_keeps_the_vocabulary_that_was_written_for_it(self):
        labels = cc.fallback_labels(user("我媽媽有失智，怕她自己走失"), "uttec")
        self.assertEqual(labels.identities, ["家屬/照顧者"])
        self.assertIn("外出安全", labels.topics)


class LongConversationTests(unittest.TestCase):
    """(b) 對話再長，欄位也不會全部亮起來。"""

    def test_a_long_conversation_cannot_light_up_every_label(self):
        """conv 226 的實犯：身份四個、主題四個全亮＝沒有資訊量。"""
        history = user("我是家屬", "我們是日照機構", "我是醫院的", "我做物流",
                       "我是代理商", "想問外出安全", "設備管理", "方案報價",
                       "APP 安裝", "清潔防潑水", "訂單查詢", "付款發票")
        labels = cc.fallback_labels(history, "uttec")
        self.assertLessEqual(len(labels.identities), cc.MAX_IDENTITIES)
        self.assertLessEqual(len(labels.topics), cc.MAX_TOPICS)

    def test_recent_messages_win_over_things_said_twenty_turns_ago(self):
        """顧客卡回答的是「他最近在問什麼」，不是「這場對話提過哪些字」。"""
        history = user("想問外出安全", *["中間閒聊"] * 12, "我要退貨", "運費算誰的")
        labels = cc.fallback_labels(history, "uttec")
        self.assertIn("退換貨/退款", labels.topics)
        self.assertNotIn("外出安全", labels.topics)

    def test_pressing_the_menu_does_not_crowd_out_the_real_question(self):
        """實測看到的機制：那些命中多半來自按鈕，不是提問。

        純導覽指令（「選單」「繼續問智能客服」）不占最近視窗的名額，
        否則顧客連按十次選單，真正問過的那句就被擠出去了。
        """
        history = user("晚霜怎麼用", *["繼續問智能客服", "選單"] * 6)
        self.assertEqual(cc.recent_user_texts(history), ["晚霜怎麼用"])
        self.assertIn("保養/膚況", cc.fallback_labels(history, "fit-notes").topics)

    def test_a_conversation_of_nothing_but_greetings_stays_empty(self):
        """conv 22758 是 20 個「嗨」。判不出來就要說判不出來。"""
        labels = cc.fallback_labels(user(*["嗨"] * 20), "uttec")
        self.assertTrue(labels.is_empty())


class OutputConstraintTests(unittest.TestCase):
    """模型的輸出由程式收斂，不是靠提示詞自律。"""

    def test_labels_outside_the_list_are_dropped_so_segments_stay_complete(self):
        """同義不同字（「退款問題」）放過去，之後就撈不齊「想退貨的人」。"""
        allowed = ("退換貨/退款", "運費/配送")
        self.assertEqual(
            cc.select_labels(["退款問題", "想退貨", "退換貨/退款"], allowed, 3),
            ["退換貨/退款"])

    def test_the_cap_is_enforced_by_code_even_if_the_model_ignores_it(self):
        taxonomy = cc.taxonomy_for("uttec")
        result = cc.evaluate(
            {"identities": list(taxonomy.identity_labels()),
             "topics": list(taxonomy.topic_labels())}, taxonomy)
        self.assertEqual(len(result.identities), cc.MAX_IDENTITIES)
        self.assertEqual(len(result.topics), cc.MAX_TOPICS)

    def test_a_model_that_invents_every_label_is_reported_as_rejected(self):
        """「模型答了但全被丟掉」跟「模型說判不出來」是兩件事，要分得出來。"""
        taxonomy = cc.taxonomy_for("uttec")
        rejected = cc.evaluate({"identities": ["路人甲"], "topics": ["天氣"]}, taxonomy)
        self.assertEqual(rejected.reasons, ("all_rejected",))
        declined = cc.evaluate({"identities": [], "topics": []}, taxonomy)
        self.assertEqual(declined.reasons, ("model_declined",))

    def test_a_fit_notes_answer_cannot_smuggle_in_a_uttec_label(self):
        """就算模型回了 UTTEC 的標籤，Fit-Notes 的卡上也不會出現。"""
        result = cc.evaluate({"identities": ["日照/長照機構"], "topics": ["外出安全"]},
                             cc.taxonomy_for("fit-notes"))
        self.assertTrue(result.is_empty())
        self.assertEqual(result.reasons, ("all_rejected",))


class FallbackTests(unittest.IsolatedAsyncioTestCase):
    """Qwen 不在、關掉、逾時、亂答時各退到哪裡。"""

    async def test_the_accounting_requirement_lives_in_the_signature(self):
        """記帳是硬性要求，而且不是靠某個分支記得去檢查。

        原本這條測的是 `labels_for`：沒給記帳上下文就走正則。那個函式
        2026-09-06 刪了（沒有呼叫端，理由寫在 app/customer_card.py），
        但它守的東西還在，而且守得更緊——`classify` 把 usage_context
        列為必填的關鍵字參數，少給就是 TypeError，連進到函式裡的機會都沒有。
        分支會被人拿掉，簽名不會被不小心拿掉。
        """
        with mock.patch.object(cc.llm, "complete_json_local_qwen") as called:
            with self.assertRaises(TypeError):
                await cc.classify(user("晚霜怎麼用"), tenant_slug="fit-notes")
        called.assert_not_called()

    async def test_the_switch_being_off_falls_back_instead_of_going_blank(self):
        with mock.patch.object(cc.settings, "qwen_customer_card_enabled", False):
            result = await cc.classify(user("晚霜怎麼用"), tenant_slug="fit-notes",
                                       usage_context=object())
        self.assertEqual(result.reasons, ("disabled",))

    async def test_a_timeout_falls_back_and_says_so(self):
        async def slow(*_a, **_k):
            await asyncio.sleep(10)
        with mock.patch.object(cc.settings, "qwen_customer_card_enabled", True), \
             mock.patch.object(cc.settings, "qwen_customer_card_timeout_sec", 0.01), \
             mock.patch.object(cc.llm, "complete_json_local_qwen", slow):
            result = await cc.classify(user("晚霜怎麼用"), tenant_slug="fit-notes",
                                       usage_context=object())
        self.assertEqual(result.reasons, ("timeout",))
        self.assertTrue(result.is_empty())

    async def test_a_provider_failure_never_escapes_to_the_caller(self):
        async def boom(*_a, **_k):
            raise RuntimeError("ollama 沒開")
        with mock.patch.object(cc.settings, "qwen_customer_card_enabled", True), \
             mock.patch.object(cc.llm, "complete_json_local_qwen", boom):
            result = await cc.classify(user("晚霜怎麼用"), tenant_slug="fit-notes",
                                       usage_context=object())
        self.assertEqual(result.reasons, ("provider_error",))

    async def test_when_the_model_declines_the_brand_regex_still_answers(self):
        """模型說判不出來時，客服看到的不是一張空卡。

        分兩段看，因為正式路徑就是分兩段走的：模型這一段回空並說明原因，
        而卡上那兩欄早就由同步的正則填好了（store 判空時故意不覆蓋）。
        """
        async def declines(*_a, **_k):
            return {"identities": [], "topics": []}
        with mock.patch.object(cc.settings, "qwen_customer_card_enabled", True), \
             mock.patch.object(cc.llm, "complete_json_local_qwen", declines):
            result = await cc.classify(user("晚霜怎麼用"), tenant_slug="fit-notes",
                                       usage_context=object())
        self.assertTrue(result.is_empty())
        self.assertEqual(result.reasons, ("model_declined",))
        fallback = cc.fallback_labels(user("晚霜怎麼用"), "fit-notes")
        self.assertIn("保養/膚況", fallback.topics)


class CardRenderingTests(unittest.TestCase):
    """卡片的字面格式是會員頁的契約，不能動。"""

    def test_the_field_names_stay_exactly_what_the_member_page_parses(self):
        card = _infer_customer_card(user("我要退貨"), tenant_slug="fit-notes")
        fields = dict(line.split("：", 1) for line in card.splitlines() if "：" in line)
        for name in ("可能身份", "關注方向", "已提供聯絡方式", "上次互動", "曾轉人工", "最近需求"):
            self.assertIn(name, fields)

    def test_undetermined_is_still_the_exact_four_characters_the_page_looks_for(self):
        card = _infer_customer_card(user("嗨"), tenant_slug="uttec")
        self.assertIn(f"可能身份：{cc.UNDETERMINED}", card)
        self.assertIn(f"關注方向：{cc.UNDETERMINED}", card)

    def test_supplied_labels_replace_the_keyword_guess(self):
        """背景 Qwen 判完補寫時走這條：卡上要是模型的答案，不是正則的。"""
        card = _infer_customer_card(
            user("我要退貨"), tenant_slug="fit-notes",
            labels=cc.CardLabels(identities=["電商顧客/會員"], topics=["保養/膚況"],
                                 source="qwen"))
        self.assertIn("關注方向：保養/膚況", card)
        self.assertNotIn("退換貨/退款", card)

    def test_contact_details_are_still_redacted_from_the_card(self):
        card = _infer_customer_card(
            user("我的電話 0900-000-000 信箱 user@example.com"), tenant_slug="uttec")
        self.assertNotIn("0900-000-000", card)
        self.assertNotIn("user@example.com", card)
        self.assertIn("已提供聯絡方式：是", card)


class ThrottleTests(unittest.TestCase):
    """顧客連打十句話不該送十次模型。"""

    def test_the_same_conversation_is_not_reclassified_on_every_message(self):
        conv = 99001
        self.assertTrue(_card_refine_due(conv, now=1000.0))
        self.assertFalse(_card_refine_due(conv, now=1000.5))
        self.assertFalse(_card_refine_due(conv, now=1100.0))

    def test_after_the_cooldown_it_runs_again(self):
        conv = 99002
        self.assertTrue(_card_refine_due(conv, now=2000.0))
        self.assertTrue(_card_refine_due(conv, now=2000.0 + 10_000))


class NoDataLeavesTheMachineTests(unittest.TestCase):
    """紅線：顧客對話內容只能走本機。"""

    def test_the_only_endpoint_this_module_can_reach_is_local_ollama(self):
        """比對原始碼字串會被註解騙（2026-09-06 memory 有兩次實犯），所以看 AST。

        這裡驗的是「classify 只呼叫 llm.complete_json_local_qwen」——
        那支唯一的出口是 settings.ollama_base_url，預設 127.0.0.1:11434。
        有人哪天在這裡加上 httpx / requests / openai 的呼叫，這條會紅。
        """
        import ast
        tree = ast.parse(pathlib.Path(cc.__file__).read_text(encoding="utf-8"))
        # 只看「在某個東西上呼叫方法」的形狀（obj.method(...)），並且只挑
        # 會送出網路請求的那些名字。第一版把 `get` 也列進禁用，結果連
        # `raw.get("topics")` 都被判成外連——一個永遠紅的守衛跟沒有守衛一樣。
        senders = {"post", "put", "patch", "request", "urlopen", "send", "stream"}
        offenders = []
        calls = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute):
                calls.add(func.attr)
                if func.attr in senders:
                    offenders.append(ast.unparse(func))
            elif isinstance(func, ast.Name):
                calls.add(func.id)
        self.assertEqual(offenders, [],
                         f"這些呼叫會把對話送出去：{offenders}")
        self.assertIn("complete_json_local_qwen", calls,
                      "唯一允許的出口不見了：這個模組已經不走本機 Ollama 了")

    def test_the_module_imports_no_outbound_http_client(self):
        import ast
        tree = ast.parse(pathlib.Path(cc.__file__).read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                imported.add(node.module.split(".")[0])
        for client in ("httpx", "requests", "urllib", "aiohttp", "openai"):
            self.assertNotIn(client, imported)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
