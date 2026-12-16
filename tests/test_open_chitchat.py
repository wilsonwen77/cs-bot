import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.chat_core import CASUAL_FALLBACKS_ZH_TW, CORPORATE_SERVICE_REDIRECTS_ZH_TW, THIRD_TURN_SERVICE_INTRO_REDIRECTS_ZH_TW, ChatCore, corporate_service_redirect, guard_chitchat_reply, introduce_chitchat_reply, safe_casual_fallback


class OpenChitchatTests(unittest.IsolatedAsyncioTestCase):
    def test_at_least_thirty_safe_varied_fallbacks(self):
        self.assertGreaterEqual(len(CASUAL_FALLBACKS_ZH_TW), 70)
        self.assertEqual(len(CASUAL_FALLBACKS_ZH_TW), len(set(CASUAL_FALLBACKS_ZH_TW)))
        for reply in CASUAL_FALLBACKS_ZH_TW:
            self.assertLessEqual(len(reply), 150)
            self.assertEqual(guard_chitchat_reply(reply), reply)

    def test_fallback_rotation_has_no_adjacent_repeat(self):
        replies = [safe_casual_fallback("隨便聊聊") for _ in range(len(CASUAL_FALLBACKS_ZH_TW) + 2)]
        self.assertTrue(all(left != right for left, right in zip(replies, replies[1:])))

    def test_first_random_chitchat_introduces_bot_identity(self):
        # 根治順序／xdist 偶發紅（2026-10-03）：safe_casual_fallback 把 next(_CASUAL_FALLBACK_CYCLE)
        # 餵給 introduce_chitchat_reply，游標落在 70 句裡那 6 句「收尾語氣」（_WARM_CLOSING_REPLY）時
        # 不會自介 → 全套／xdist 下偶發紅、單獨跑永遠綠（前測試推進了游標）。比照
        # test_repeated_greeting_online_status 的做法，開頭先重置模組層游標，使本測試與執行順序無關。
        import itertools

        from app import chat_core

        chat_core._CASUAL_FALLBACK_CYCLE = itertools.cycle(chat_core.CASUAL_FALLBACKS_ZH_TW)
        # 防呆（顯式意圖）：本測試假設重置後首句（element 0）不是收尾語氣，才會自介；
        # 日後若重排序 tuple 讓 element 0 變「收到…」，這一行先紅、點出真因。
        self.assertFalse(chat_core._WARM_CLOSING_REPLY.match(chat_core.CASUAL_FALLBACKS_ZH_TW[0].strip()),
                         "CASUAL_FALLBACKS_ZH_TW[0] 不應是收尾語氣，否則首句不會自介")
        reply = safe_casual_fallback("今天想睡覺嗎？")
        self.assertTrue(reply.startswith("我是尋易客服小幫手。"), reply)
        self.assertIn("尋易客服小幫手", reply)
        self.assertLessEqual(len(reply), 300)

    def test_fallback_with_existing_history_does_not_repeat_identity(self):
        reply = safe_casual_fallback(
            "隨便聊聊",
            history=[
                {"role": "assistant", "content": "我是尋易客服小幫手。您好，我在這裡。"}
            ],
        )
        self.assertFalse(reply.startswith("我是尋易客服小幫手。"), reply)

    def test_public_fallbacks_do_not_sound_uncertain(self):
        banned = (
            "抓您的語氣", "再多說一點", "跟上您的節奏", "腦中第一個想到", "再補半句", "怕會錯意",
            "標準問法", "罐頭答案", "對到尋易服務", "猜系統想聽什麼", "客服模式", "陪聊模式",
            "晚點想問尋易產品再回來", "先照顧好自己；", "精神若正在打瞌睡", "肚子搶著發言",
        )
        for _ in range(len(CASUAL_FALLBACKS_ZH_TW)):
            reply = safe_casual_fallback("看來我選擇不多")
            self.assertFalse(any(term in reply for term in banned), reply)

    def test_model_chitchat_introduces_once_then_does_not_repeat(self):
        first = introduce_chitchat_reply("這句我接到了，您想輕鬆聊還是找答案？", [])
        self.assertTrue(first.startswith("我是尋易客服小幫手。"), first)
        second = introduce_chitchat_reply(
            "這句有點像話題開場，我在聽。",
            [{"role": "assistant", "content": first}],
        )
        self.assertFalse(second.startswith("我是尋易客服小幫手。"), second)

    def test_enterprise_redirect_after_two_turns_is_not_handoff(self):
        self.assertEqual(len(CORPORATE_SERVICE_REDIRECTS_ZH_TW), 50)
        self.assertEqual(len(CORPORATE_SERVICE_REDIRECTS_ZH_TW), len(set(CORPORATE_SERVICE_REDIRECTS_ZH_TW)))
        self.assertGreaterEqual(len(THIRD_TURN_SERVICE_INTRO_REDIRECTS_ZH_TW), 15)
        self.assertEqual(len(THIRD_TURN_SERVICE_INTRO_REDIRECTS_ZH_TW), len(set(THIRD_TURN_SERVICE_INTRO_REDIRECTS_ZH_TW)))
        for reply in CORPORATE_SERVICE_REDIRECTS_ZH_TW:
            self.assertLessEqual(len(reply), 150)
            self.assertTrue(any(topic in reply for topic in ("尋易", "鞋墊", "App", "照護", "機構", "物流", "方案", "產品", "導入", "規格", "報價", "使用", "位置", "設備", "採購", "場域", "需求")), reply)
            self.assertIn("請問", reply)
            self.assertTrue(reply.endswith("？"), reply)
            self.assertNotIn("真人", reply)
            self.assertNotIn("轉接", reply)
            self.assertNotIn("客服模式", reply)
            self.assertNotIn("陪聊模式", reply)
        self.assertLess(
            sum(1 for reply in CORPORATE_SERVICE_REDIRECTS_ZH_TW if reply.startswith("我是尋易客服小幫手")),
            10,
        )
        for reply in THIRD_TURN_SERVICE_INTRO_REDIRECTS_ZH_TW:
            self.assertLessEqual(len(reply), 220)
            self.assertIn("我是尋易客服小幫手", reply)
            self.assertTrue(any(term in reply for term in ("公司", "尋易", "服務")), reply)
            self.assertTrue(reply.endswith("？") or reply.endswith("。"))
            self.assertNotIn("真人", reply)
            self.assertNotIn("轉接", reply)
        for streak, size in ((2, 15), (3, 15), (4, 15), (8, 15)):
            replies = [corporate_service_redirect("zh-TW", streak) for _ in range(size + 2)]
            self.assertTrue(all(left != right for left, right in zip(replies, replies[1:])), streak)

    def test_redirect_tone_changes_for_continued_and_fifth_plus_chitchat(self):
        soft = corporate_service_redirect("zh-TW", 2)
        continued = corporate_service_redirect("zh-TW", 3)
        fifth = corporate_service_redirect("zh-TW", 4)
        for reply in (soft, continued, fifth):
            self.assertIn(reply, THIRD_TURN_SERVICE_INTRO_REDIRECTS_ZH_TW)
            self.assertIn("我是尋易客服小幫手", reply)
            self.assertTrue(any(term in reply for term in ("公司", "尋易", "服務")), reply)

    def test_safe_fallback_accepts_casual_but_rejects_service(self):
        for text in ("你覺得今天適合發呆嗎", "如果貓咪會說話呢", "我剛剛跌倒心情不好"):
            self.assertIsNotNone(safe_casual_fallback(text), text)
        for text in ("產品多少錢", "我要查訂單", "APP 不能用", "我要找真人", "家人走失了"):
            self.assertIsNone(safe_casual_fallback(text), text)

    async def test_model_timeout_uses_safe_casual_fallback(self):
        core = object.__new__(ChatCore)
        with patch("app.chat_core.llm.complete_json", new=AsyncMock(side_effect=TimeoutError)):
            reply = await core._chitchat("如果雲會唱歌呢", [], "zh-TW")
        self.assertTrue(reply)
        self.assertNotIn("真人", reply)

    async def test_model_timeout_does_not_guess_service(self):
        core = object.__new__(ChatCore)
        with patch("app.chat_core.llm.complete_json", new=AsyncMock(side_effect=TimeoutError)):
            self.assertIsNone(await core._chitchat("產品價格多少錢", [], "zh-TW"))

    async def test_overcautious_service_classification_keeps_casual_chat(self):
        core = object.__new__(ChatCore)
        model_result = {"kind": "service", "reply": ""}
        with patch("app.chat_core.llm.complete_json", new=AsyncMock(return_value=model_result)):
            casual = await core._chitchat("你覺得貓咪會不會偷偷開會", [], "zh-TW")
            service = await core._chitchat("產品價格多少錢", [], "zh-TW")
        self.assertTrue(casual)
        self.assertIsNone(service)

    async def test_core_allows_two_casual_turns_then_redirects(self):
        core = ChatCore(retriever=SimpleNamespace())
        tenant = SimpleNamespace(
            id=21, categories=[], relevance_threshold=0.5, settings={},
            extra_high_risk_keywords=[], extra_handoff_keywords=[],
        )

        first = await core.handle("我很累想要睡覺了", tenant, casual_streak=0)
        second = await core.handle("你要我說些什麼", tenant, casual_streak=1)
        third = await core.handle("你想睡？", tenant, casual_streak=2)

        self.assertEqual(first.model_used, "smalltalk")
        self.assertEqual(second.model_used, "smalltalk")
        self.assertEqual(third.model_used, "service-redirect")
        self.assertIn("我是尋易客服小幫手", third.text)
        self.assertTrue(any(topic in third.text for topic in ("尋易", "鞋墊", "App", "照護", "方案", "公司", "服務")), third.text)
        self.assertNotIn("真人", third.text)

    async def test_repeated_greeting_online_status_uses_warm_smalltalk(self):
        """回覆變體是模組層的 itertools.cycle（smalltalk._ZH_SCENARIO_CYCLES），先跑的測試會推進游標：
        單獨跑永遠拿第一句所以綠，在全套裡落到四句尾句中沒有「尋易」的那一句就紅（2026-09-11
        兩次 pre-commit 各紅一次，HEAD 直算也是 200 次裡 50 次）。照 test_line_realfeel_predeploy_scenarios
        的做法先重置游標；「不是罐頭」這一面則走完整輪 20 句，不只看一句。"""
        import itertools

        from app import smalltalk

        smalltalk._ZH_SCENARIO_CYCLES = {
            kind: itertools.cycle(replies)
            for kind, replies in smalltalk.ZH_SCENARIO_VARIANTS.items()
        }
        core = ChatCore(retriever=SimpleNamespace())
        tenant = SimpleNamespace(
            id=21, categories=[], relevance_threshold=0.5, settings={},
            extra_high_risk_keywords=[], extra_handoff_keywords=[],
        )

        reply = await core.handle("哈囉哈囉你在線上嗎", tenant, casual_streak=0)

        self.assertEqual(reply.model_used, "smalltalk")
        self.assertIn("尋易", reply.text)
        texts = [reply.text] + [
            (await core.handle("哈囉哈囉你在線上嗎", tenant, casual_streak=0)).text
            for _ in range(len(smalltalk.ZH_SCENARIO_VARIANTS["availability"]) - 1)]
        self.assertGreaterEqual(len(set(texts)), 10, "整輪應該是二十句不同的組合，不是同一句重複")
        for text in texts:
            for banned in ("標準問法", "罐頭答案", "對到尋易服務", "客服模式", "陪聊模式"):
                self.assertNotIn(banned, text)

    async def test_sales_reputation_question_answers_without_handoff(self):
        core = ChatCore(retriever=SimpleNamespace())
        tenant = SimpleNamespace(
            id=21, categories=[], relevance_threshold=0.5, settings={},
            extra_high_risk_keywords=[], extra_handoff_keywords=[],
        )

        reply = await core.handle("你們的商品賣得如何", tenant, casual_streak=0)

        self.assertIn(reply.model_used, {"smalltalk", "local-menu", "service-recovery"})
        self.assertTrue(any(term in reply.text for term in ("實際銷量", "使用情境", "詢問度", "家庭", "日照", "機構")), reply.text)
        self.assertNotIn("人工客服", reply.text)
        self.assertNotIn("留言流程", reply.text)

    def test_casual_fallback_does_not_repeat_intro_after_any_assistant_reply(self):
        reply = safe_casual_fallback(
            "你有睡飽嗎",
            history=[{"role": "assistant", "content": "午安，我在線上，剛剛有收到您的訊息。"}],
        )

        self.assertTrue(reply)
        self.assertFalse(reply.startswith("我是尋易客服小幫手。"), reply)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
