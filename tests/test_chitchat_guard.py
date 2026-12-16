import unittest
import asyncio
import inspect
import pathlib
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.chat_core import (
    ChatCore,
    constrain_reply_length,
    corporate_service_redirect,
    guard_chitchat_reply,
    guard_service_recovery_reply,
    playful_fallback,
    safe_casual_fallback,
)
from app import chat_core, smalltalk


class ChitchatGuardTests(unittest.TestCase):
    def test_unknown_chitchat_has_bounded_model_budget(self):
        """真的跑一次閒聊，接住送給模型的 max_tokens。

        原本這裡比對 `_chitchat` 的原始碼字面：有 "max_tokens=220"、
        沒有 "max_tokens=300"。那個寫法懲罰的是把理由寫清楚的人——
        程式碼上面那行註解正在解釋「220 token 足夠 JSON 與繁中短答」，
        只要有人把被否決的 300 一起寫進去（「不用 300 是因為……」），
        這條測試就永遠紅，而程式一個字都沒改。

        改成把 llm.complete_json 換成替身、接住真正送出去的關鍵字參數。
        註解與 docstring 怎麼寫都影響不了它，因為它看的是呼叫發生時的值。

        斷言用「不大於」而不是「等於 220」：這條測試的名字是「有上限」，
        真正要擋的是有人把預算放大成無界長聊。往下調是省錢，不該紅。
        """
        captured: dict = {}

        async def fake_complete_json(_prompt, _messages, **kwargs):
            captured.update(kwargs)
            return {"kind": "chitchat", "reply": "好啊，我們聊聊天。"}

        # usage_context 留 None：_local_short_answer 在沒有帳本時直接回 None，
        # 於是流程一定會走到外部模型那一段——也就是我們要量的那一段。
        core = ChatCore(retriever=None)
        with patch.object(chat_core.llm, "complete_json", fake_complete_json):
            asyncio.run(core._chitchat("你今天過得好嗎", [], "zh-TW"))

        self.assertIn("max_tokens", captured,
                      "閒聊完全沒有給模型長度上限，等於把帳單交給模型決定")
        self.assertLessEqual(captured["max_tokens"], 220, (
            f"閒聊送出的 max_tokens 是 {captured.get('max_tokens')}，超過上限 220。"
            "閒聊最多兩句，放大預算只會換來無效長聊與帳單。"))

    def test_low_confidence_rescue_still_routes_into_chitchat(self):
        # 這幾條仍然是字串比對，但變數刻意叫 handle_source 而不是 source：
        # 它們比對的是 handle() 裡的控制流程長相，屬於還沒汰換的舊寫法。
        # 這裡不順手改，是因為它們守的東西（低分救援的分支條件）跟本次
        # 汰換的「模型預算」無關，混在一起改會讓下一個人分不出哪個改動修了哪件事。
        handle_source = inspect.getsource(ChatCore.handle)
        self.assertNotIn('if reason != "repeated":\n                quick_playful', handle_source)
        self.assertIn("if rescued and top_score < min_score and not _SERVICE_ANCHOR.search(user_message):", handle_source)
        self.assertIn("chat = await self._chitchat(user_message, history, lang", handle_source)
    def test_safe_playful_reply_is_allowed(self):
        self.assertEqual(guard_chitchat_reply("這題很有創意，我們聊聊吧。"), "這題很有創意，我們聊聊吧。")

    def test_brand_facts_numbers_and_simplified_are_denied(self):
        blocked = ["我們老闆是工程師。", "定位精度是三公尺。", "鞋墊會記錄步數。", "请问有什么可以帮你？"]
        for value in blocked:
            self.assertIsNone(guard_chitchat_reply(value), value)

    def test_playful_fallback_only_for_playful_input(self):
        self.assertIsNotNone(playful_fallback("你老闆是不是外星人？"))
        self.assertIsNotNone(playful_fallback("月球可以配送嗎？"))
        self.assertIsNone(playful_fallback("發票怎麼開？"))
        self.assertIsNone(playful_fallback("你們老闆是誰？"))

    def test_common_absurd_questions_use_zero_llm_templates(self):
        for value in ("鞋墊會不會記住我的夢？", "你老闆是不是外星人？", "我可以拿鞋墊當披薩盤嗎？", "幫我算命，我今天會迷路嗎？"):
            kind = smalltalk.detect(value)
            self.assertIsNotNone(kind, value)
            reply = smalltalk.reply_text(kind, "zh-TW")
            self.assertIsNotNone(guard_chitchat_reply(reply), reply)

    def test_lively_everyday_scenarios_are_local_and_safe(self):
        samples = {
            "我好無聊": "bored",
            "今天好累": "tired",
            "晚餐吃什麼": "hungry",
            "講一個笑話": "joke",
            "你會唱歌嗎": "sing",
            "今天天氣如何": "weather",
            "今天天氣真好": "weather",
            "天氣不錯": "weather",
            "現在幾點": "time",
            "可以當我朋友嗎": "friend",
            "你喜歡我嗎": "love",
        }
        for value, expected in samples.items():
            self.assertEqual(smalltalk.detect(value), expected, value)
            reply = smalltalk.reply_text(expected, "zh-TW")
            self.assertTrue(reply, value)
            self.assertIsNotNone(guard_chitchat_reply(reply), reply)

    def test_lively_layer_does_not_swallow_service_questions(self):
        for value in ("鞋墊會記錄定位嗎", "今天配送會到嗎", "目前訂單幾點送到", "產品可以當醫療器材嗎"):
            self.assertIsNone(smalltalk.detect(value), value)

    def test_reply_length_adapts_without_exceeding_300(self):
        short = "可以，這題一句就能回答。"
        self.assertEqual(constrain_reply_length(short), short)

        sentence = "這是必要說明" * 10 + "。" + "補充內容" * 80
        trimmed = constrain_reply_length(sentence)
        self.assertLessEqual(len(trimmed), 300)
        self.assertTrue(trimmed.endswith("。"))

        no_break = "必要內容" * 100
        trimmed = constrain_reply_length(no_break)
        self.assertEqual(len(trimmed), 300)
        self.assertTrue(trimmed.endswith("…"))

    def test_reply_keeps_at_most_one_emoji(self):
        trimmed = constrain_reply_length("好消息 😀 我來幫您看看 📮")
        self.assertEqual(sum(trimmed.count(x) for x in ("😀", "📮")), 1)

    def test_chitchat_over_300_is_denied(self):
        self.assertIsNone(guard_chitchat_reply("很有趣" * 101))

    def test_safe_casual_fallback_has_service_boundary(self):
        self.assertIsNotNone(safe_casual_fallback("如果企鵝來上班呢"))
        self.assertIsNone(safe_casual_fallback("定位鞋墊多少錢"))

    def test_two_turn_cap_redirects_to_enterprise_service(self):
        source = inspect.getsource(ChatCore.handle)
        self.assertGreaterEqual(source.count("casual_streak >= 2"), 4)
        reply = corporate_service_redirect("zh-TW", 4)
        self.assertTrue(any(topic in reply for topic in ("尋易", "鞋墊", "App", "照護", "機構", "物流", "方案", "導入", "使用")), reply)
        self.assertNotIn("確認聯絡客服", reply)

    def test_live_sweep_smalltalk_is_zero_cost(self):
        cases = {
            "謝謝你": "thanks",
            "你吃飯了嗎？": "meal",
            "我想出去玩": "outing",
            "講個笑話": "joke",
            "鞋墊會不會半夜自己去散步？": "shoe_walk",
            "我今天心情不好": "bad_mood",
            "你是真人嗎？": "about_bot",
            "你回答得像垃圾": "dissatisfied",
        }
        for text, expected in cases.items():
            self.assertEqual(smalltalk.detect(text), expected, text)
            reply = smalltalk.reply_text(expected, "zh-TW")
            self.assertTrue(reply.strip(), text)
            self.assertIsNotNone(guard_chitchat_reply(reply), reply)

    def test_typo_tolerant_conversation_continuation_stays_local(self):
        for text in ("我在這你等你說明", "你說吧", "我聽著", "等你說明"):
            self.assertEqual(smalltalk.detect(text), "continue_chat", text)
            reply = smalltalk.reply_text("continue_chat", "zh-TW")
            self.assertTrue(any(term in reply for term in ("定位鞋墊", "產品", "App", "尋易服務")), reply)
            self.assertNotIn("轉接真人", reply)
            self.assertIsNotNone(guard_chitchat_reply(reply), text)

    def test_continuation_matcher_does_not_swallow_service_questions(self):
        for text in ("我在這等你說明鞋墊怎麼安裝", "你說物流定位多少錢", "等你回覆訂單進度"):
            self.assertIsNone(smalltalk.detect(text), text)

    def test_combined_greeting_presence_question_is_basic_local_intent(self):
        for text in ("你好請問有人在嗎？", "您好，請問有人在嗎", "哈囉 有人在嗎", "請問在嗎？"):
            self.assertEqual(smalltalk.detect(text), "greeting", text)

    def test_combined_greeting_does_not_hide_customer_request(self):
        for text in ("你好請問有人在嗎，鞋墊怎麼安裝", "您好，請問有人在嗎？我要查訂單"):
            self.assertIsNone(smalltalk.detect(text), text)

    def test_service_routes_then_pure_smalltalk_precede_human_request_keyword_gate(self):
        from pathlib import Path
        source = Path("app/chat_core.py").read_text(encoding="utf-8")
        # 2026-09-11：選單判斷改走 detect_for（加上品牌過濾，見 tests/test_menu_brand_scope.py）；
        # 這條守的「選單 → 閒聊 → 真人關鍵字」順序不變。
        local = source.index("local_kind = line_menu.detect_for(tenant, user_message, history)")
        early = source.index("identity_kind = smalltalk.detect(user_message)")
        human = source.index("_hit_keyword(user_message, HUMAN_REQUEST_KEYWORDS)")
        self.assertLess(local, early)
        self.assertLess(early, human)
        self.assertIn("if identity_kind:", source[early:human])

    def test_availability_smalltalk_stays_local_but_scheduling_does_not(self):
        for text in ("請問你何時有空", "你什麼時候有空", "你現在有空嗎", "你忙嗎", "現在方便聊聊嗎"):
            self.assertEqual(smalltalk.detect(text), "availability", text)
            reply = smalltalk.reply_text("availability", "zh-TW")
            self.assertTrue(any(term in reply for term in ("有空", "在線上", "方便", "現在就能")), reply)
            self.assertNotIn("轉接", reply)
        for text in ("客服人員何時有空", "醫師什麼時候有空", "你們何時有空安裝", "請問明天下午方便預約嗎"):
            self.assertIsNone(smalltalk.detect(text), text)

    def test_internal_sources_and_medical_emergency_are_guarded(self):
        from pathlib import Path
        source = Path("app/chat_core.py").read_text(encoding="utf-8")
        self.assertIn('startswith(("https://", "http://"))', source)
        self.assertIn("_MEDICAL_EMERGENCY", source)
        self.assertIn("119", source)

    def test_service_recovery_guard_blocks_ungrounded_claims(self):
        self.assertEqual(
            guard_service_recovery_reply("我還不能確認細節，但可以先陪您釐清使用情境。"),
            "我還不能確認細節，但可以先陪您釐清使用情境。",
        )
        blocked = (
            "已為您轉接客服。",
            "價格是 3000 元。",
            "我保證一定找到人。",
            "请问有什么可以帮你？",
            "答案來自 [chunk:123]",
            "從我們接觸的家庭和機構來看，大家越來越接受。",
            "很多顧客都回饋定位照護很好用。",
            "市場反應很好，詢問度不錯。",
        )
        for value in blocked:
            self.assertIsNone(guard_service_recovery_reply(value), value)

    def test_no_branch_service_question_asks_deepseek_policy_before_handoff(self):
        class EmptyRetriever:
            async def search(self, *_args, **_kwargs):
                return []

        tenant = SimpleNamespace(
            id=21,
            name="AI智慧定位鞋墊｜尋易",
            slug="uttec",
            categories=[],
            relevance_threshold=0.5,
            settings={},
            free_shipping_hint="",
            extra_high_risk_keywords=[],
            extra_handoff_keywords=[],
        )
        core = ChatCore(EmptyRetriever())
        model_results = [
            {"kind": "service", "reply": ""},
            {
                "answerable": True,
                "reply": "我不能替您亂下定論，但可以先陪您看使用情境：是家庭照護、日照機構，還是物流定位？",
                "reason": "可用客服原則釐清需求",
            },
        ]
        with patch("app.chat_core.llm.complete_json", new=AsyncMock(side_effect=model_results)) as mocked:
            reply = asyncio.run(core.handle("定位照護這件事大家會接受嗎", tenant))
        self.assertEqual(reply.model_used, "service-recovery")
        self.assertFalse(reply.handoff)
        self.assertIn("不能替您亂下定論", reply.text)
        self.assertIn("家庭照護", reply.text)
        self.assertEqual(mocked.await_count, 2)

    def test_service_recovery_uses_existing_metered_operation(self):
        source = inspect.getsource(ChatCore._service_recovery)
        self.assertIn("SERVICE_RECOVERY_PROMPT", source)
        self.assertIn('operation="llm_chitchat"', source)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
