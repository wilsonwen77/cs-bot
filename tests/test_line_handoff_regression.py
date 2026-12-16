import ast
import asyncio
import pathlib
import sys
import unittest

from fastapi.responses import Response
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from unittest.mock import AsyncMock, patch

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.tenants import Tenant
from app.channels.line_channel import (
    LINE_SUPPORT_BUSY_PREFIX,
    LINE_SUPPORT_PROGRESS_TEXTS,
    LINE_SUPPORT_WAITING_TEXT,
    LINE_WAITING_AGENT_STEP,
    _is_support_command,
    _non_text_notice,
    _public_sources,
    welcome_message,
)
from app.config import HUMAN_REQUEST_KEYWORDS
from app.service_hours import TAIPEI
from app.chat_core import _context_for_generation
from app.store import _infer_customer_card, _summarize_conversation



def a_tenant(**over):
    """測試用的品牌，用**真的 Tenant** 而不是 SimpleNamespace。

    原本這裡是 `SimpleNamespace(id=21, slug="uttec")`——一個只有兩個欄位的
    冒牌貨。2026-09-06 加了品牌招呼語之後，`welcome_message()` 去讀
    `tenant.welcome_text`，這幾個假品牌當場 AttributeError。

    改用真的 Tenant 不只是為了修這三條紅：SimpleNamespace 對「品牌該有什麼」
    沒有任何意見，所以它永遠不會告訴你少了什麼——跟假資料庫連線對 SQL
    合不合法沒有意見是同一個問題。用真的類別，以後 Tenant 長出新欄位，
    這些測試自動跟上，而不是等到某一天在顧客路徑上炸開。
    """
    fields = {"id": 21, "slug": "uttec", "name": "UTTEC 有創科技"}
    fields.update(over)
    return Tenant(**fields)

class LineHandoffRegressionTests(unittest.TestCase):
    def test_image_receives_explicit_limitation_and_next_step(self):
        notice = _non_text_notice("image")
        self.assertIn("圖片收到", notice)
        self.assertIn("無法辨識", notice)
        self.assertIn("文字描述", notice)

    def test_model_keeps_at_least_previous_two_turns(self):
        source = (pathlib.Path(__file__).parents[1] / "app" / "chat_core.py").read_text(encoding="utf-8")
        self.assertIn("*_context_for_generation(history)", source)
        self.assertIn("*_dialogue_history(history)[-4:]", source)
        line = Path("app/channels/line_channel.py").read_text(encoding="utf-8")
        web = Path("app/channels/web_channel.py").read_text(encoding="utf-8")
        # 「取幾輪對話」改由下面的 ContextWindowTests 守，不在這裡比對字面。
        store = Path("app/store.py").read_text(encoding="utf-8")
        self.assertIn("CUSTOMER_CARD_PREFIX", store)
        self.assertIn("SUMMARY_PREFIX", store)
        self.assertIn("async def refresh_conversation_memory", store)
        self.assertIn("async def get_context_history", store)
        self.assertIn("memory + recent", store)
        self.assertIn("_refresh_memory_if_supported", line)
        self.assertIn("_refresh_memory_if_supported", web)

    def test_generation_context_keeps_memory_plus_twelve_dialogue_turns(self):
        history = [
            {"role": "system", "content": "【顧客卡】可能身份：日照/長照機構"},
            {"role": "system", "content": "【對話摘要】顧客關心外出安全/走失預防"},
            *[
                {"role": "user" if idx % 2 == 0 else "assistant", "content": f"turn-{idx}"}
                for idx in range(16)
            ],
        ]
        context = _context_for_generation(history)
        self.assertEqual(context[0]["content"], "【顧客卡】可能身份：日照/長照機構")
        self.assertEqual(context[1]["content"], "【對話摘要】顧客關心外出安全/走失預防")
        dialogue = [m for m in context if m["role"] != "system"]
        self.assertEqual(len(dialogue), 12)
        self.assertEqual(dialogue[0]["content"], "turn-4")
        self.assertEqual(dialogue[-1]["content"], "turn-15")

    def test_customer_memory_summarizes_need_and_redacts_contact(self):
        history = [
            {"role": "user", "content": "我是日照機構，想評估外出安全和方案報價"},
            {"role": "assistant", "content": "我先幫您整理導入方向。"},
            {"role": "user", "content": "0900-000-000 user@example.com 想了解照護問題"},
        ]
        # 品牌要指名。「日照/長照機構」「外出安全」「方案報價」是 UTTEC 自己的詞，
        # 2026-09-06 起身份與主題清單照品牌分（見 app/customer_card.py）：
        # 沒指名品牌時只會拿到通用電商詞，Fit-Notes 的顧客不會再被貼上長照機構。
        # 斷言一個字都沒改，改的只是把「這是 UTTEC 的情境」講出來。
        card = _infer_customer_card(history, tenant_slug="uttec")
        summary = _summarize_conversation(history)
        self.assertIn("日照/長照機構", card)
        self.assertIn("外出安全", card)
        self.assertIn("方案報價", card)
        self.assertIn("已提供聯絡方式：是", card)
        self.assertNotIn("0900-000-000", card)
        self.assertNotIn("user@example.com", card)
        self.assertIn("顧客可能有機構導入或報價意願", summary)
        self.assertNotIn("user@example.com", summary)

    def test_customer_card_carries_last_visit_and_handoff_history(self):
        """Week 2 顧客卡補欄：上次互動時間與是否曾轉人工；無資料時誠實顯示預設。"""
        history = [{"role": "user", "content": "想了解定位鞋墊"}]
        default_card = _infer_customer_card(history)
        self.assertIn("上次互動：第一次來訪", default_card)
        self.assertIn("曾轉人工：否", default_card)

        card = _infer_customer_card(history, last_visit="2026-08-30 14:00", had_handoff=True)
        self.assertIn("上次互動：2026-08-30 14:00", card)
        self.assertIn("曾轉人工：是", card)

    def test_customer_memory_recognizes_ecommerce_and_fit_notes_summary(self):
        fit = a_tenant(id=2, slug="fit-notes", name="Fit-Notes")
        history = [
            {"role": "user", "content": "我是會員，想查 order A123 的訂單出貨進度"},
            {"role": "assistant", "content": "我先幫您整理訂單查詢。"},
            {"role": "user", "content": "也想問付款失敗和發票載具"},
        ]
        card = _infer_customer_card(history)
        summary = _summarize_conversation(history, fit)
        self.assertIn("電商顧客/會員", card)
        self.assertIn("訂單查詢", card)
        self.assertIn("付款/發票", card)
        self.assertIn("顧客正在查詢 Fit-Notes 訂單/配送狀態", summary)
        self.assertIn("顧客有付款/發票問題", summary)
        self.assertNotIn("尋易", summary)
        self.assertNotIn("Ultra Tag", summary)

    def test_turn_human_phrases_are_recognized(self):
        for phrase in ("轉人工", "請轉人工", "人工客服"):
            self.assertTrue(any(key in phrase for key in HUMAN_REQUEST_KEYWORDS), phrase)

    def test_line_contact_button_is_a_direct_support_command(self):
        for phrase in ("👩‍💼 聯絡客服", "轉人工客服", "確認聯絡客服"):
            self.assertTrue(_is_support_command(phrase), phrase)

    def test_internal_qa_sources_are_hidden(self):
        sources = _public_sources([
            "qa://uttec-qa.xlsx",
            "internal://document/12",
            "https://ultra-tag.com/home/",
        ])
        self.assertEqual(sources, ["https://ultra-tag.com/home/"])

    def test_web_low_confidence_requires_confirmation_before_ticket(self):
        from app.handoff_flow import advance, offer
        state = offer("low_confidence").state
        contact = advance(state, "確認聯絡客服")
        self.assertEqual(contact.state["step"], "contact_bundle")
        self.assertFalse(contact.complete)
        missing_need = advance(contact.state, "0912-345-678")
        self.assertEqual(missing_need.state["step"], "contact_bundle")
        self.assertFalse(missing_need.complete)
        consent = advance(missing_need.state, "需要確認定位鞋墊方案")
        self.assertEqual(consent.state["step"], "consent")
        self.assertFalse(consent.complete)
        self.assertTrue(advance(consent.state, "同意並送出").complete)

    def test_web_preserves_local_menu_options(self):
        from pathlib import Path
        source = Path("app/channels/web_channel.py").read_text(encoding="utf-8")
        self.assertIn("menu_text, menu_options = menu_response(menu_kind, tenant=tenant)", source)
        self.assertIn('"options": menu_options', source)

    def test_web_and_line_share_handoff_menu_kind_boundary(self):
        from pathlib import Path
        web = Path("app/channels/web_channel.py").read_text(encoding="utf-8")
        line = Path("app/channels/line_channel.py").read_text(encoding="utf-8")
        self.assertIn("HANDOFF_MENU_KINDS", web)
        self.assertIn("HANDOFF_MENU_KINDS", line)
        self.assertIn("menu_kind in HANDOFF_MENU_KINDS", web)
        self.assertIn("menu_kind in HANDOFF_MENU_KINDS", line)

    def test_web_local_menu_reads_context_before_fast_reply(self):
        from pathlib import Path
        source = Path("app/channels/web_channel.py").read_text(encoding="utf-8")
        route = source[source.index("async def web_chat"):source.index("chat_stream = StreamingResponse")]
        conv_pos = route.index("conv = await store.get_or_create_conversation")
        history_pos = route.index("history_for_context = await _context_history")
        handoff_pos = route.index('if conv["status"] == "handoff":')
        self.assertLess(conv_pos, history_pos)
        self.assertLess(history_pos, handoff_pos)
        self.assertIn("_persist_local_reply", source)
        self.assertIn("asyncio.create_task(persist)", source)
        self.assertIn('if model_used in {"smalltalk", "service-redirect"}', source)
        self.assertIn('model_used="local-menu", latency_ms=0', source)
        self.assertIn("_FAST_PREDB_MENU_KINDS", source)
        self.assertIn("_fast_predb_menu_kind", source)
        self.assertIn("_fast_predb_local_reply", source)
        self.assertIn("detect_contextual_menu(message, history or [])", source)
        self.assertIn("smalltalk.detect", source)
        self.assertIn("_fixed_sse_response", source)
        self.assertIn('"Content-Length"', source)
        self.assertIn('@router.get("/api/chat/quick")', source)
        widget = Path("web/widget.html").read_text(encoding="utf-8")
        self.assertIn("const QUICK_API", widget)
        self.assertIn("shouldTryQuick", widget)
        self.assertIn("tryQuickAnswer(text, status)", widget)

    def test_welcome_is_line_ready_and_visual(self):
        text, options = welcome_message()
        self.assertTrue(text.startswith("目前狀態：智能客服"), text)
        self.assertIn("尋易", text)
        self.assertIn("👋", text)
        self.assertIn("先陪您把事情弄清楚", text)
        self.assertNotIn("不知道從哪裡開始", text)
        self.assertNotIn("點一下下方選項", text)
        self.assertEqual(len(options), 6)
        self.assertTrue(all(len(label) <= 20 for label in options))
        self.assertIn("👟 產品特色", options)

    def test_line_support_wait_uses_time_progress_markers(self):
        self.assertIn("▱▱▱ 0/30 秒", LINE_SUPPORT_WAITING_TEXT)
        self.assertIn("▰▱▱ 10/30 秒", LINE_SUPPORT_PROGRESS_TEXTS[0])
        self.assertIn("▰▰▱ 20/30 秒", LINE_SUPPORT_PROGRESS_TEXTS[1])
        self.assertIn("▰▰▰ 30/30 秒", LINE_SUPPORT_BUSY_PREFIX)


class LineHandoffStatusBypassTests(unittest.IsolatedAsyncioTestCase):
    class FakeStore:
        def __init__(self):
            self.saved = []
            self.flow = None
            self.status = "handoff"
            self.created = []
            self.appended = []
            self.casual_count = 0
            self.history = []
            self.refresh_count = 0

        async def get_or_create_conversation(self, *_):
            return {"id": 7, "status": self.status, "preferred_lang": "zh-TW"}

        async def get_handoff_flow(self, _): return self.flow
        async def set_handoff_flow(self, _, state): self.flow = state
        async def set_status(self, _, status): self.status = status
        async def get_history(self, *_args, **_kwargs): return self.history
        async def count_recent_casual_replies(self, *_args): return self.casual_count
        async def refresh_conversation_memory(self, *_args): self.refresh_count += 1
        async def save_message(self, *args, **kwargs): self.saved.append((args, kwargs))
        async def create_handoff(self, *args, **kwargs): self.created.append((args, kwargs))
        async def append_handoff_contact(self, *args): self.appended.append(args); return True

    async def test_menu_command_still_works_while_handoff_is_open(self):
        from app.channels import line_channel
        store = self.FakeStore()
        app = SimpleNamespace(state=SimpleNamespace(store=store, core=None))
        event = {"source": {"userId": "U1"}, "message": {"text": "選單"}, "replyToken": "R1"}
        tenant = a_tenant()
        with patch.object(line_channel, "reply", new=AsyncMock(return_value=None)) as sent:
            await line_channel._handle_event(app, event, tenant, "token")
        text = sent.await_args.args[1]
        options = sent.await_args.args[3]
        self.assertTrue(text.startswith("目前狀態：智能客服"), text)
        # 原本這裡斷言「歡迎來到」——那是寫死文案的用字，而文案現在跟著品牌走。
        # 綁字面等於把測試釘在某一個品牌的說法上，下一個品牌換句話說就紅，
        # 而它想證的其實是「選單指令在轉人工進行中仍然吐得出這個品牌的歡迎訊息」。
        # 所以改成找**品牌名**：那是任何一版歡迎詞都必須有的東西。
        self.assertIn(tenant.name, text)
        self.assertNotIn("客服需求還在處理中", text)
        self.assertEqual(store.status, "bot")
        # 按鈕同理：原本找「👟 產品特色」，那是鞋墊的詞。
        # 改成比對這個品牌自己的那組——空的也算失敗，因為沒有按鈕的
        # 歡迎訊息會讓顧客不知道下一步能做什麼。
        self.assertTrue(options)
        self.assertEqual(options, list(tenant.welcome_options))

    async def test_sales_reputation_line_message_stays_in_bot(self):
        from app.channels import line_channel
        store = self.FakeStore()
        store.status = "bot"
        app = SimpleNamespace(state=SimpleNamespace(store=store, core=None))
        event = {"source": {"userId": "U1"}, "message": {"text": "你們的商品賣得如何"}, "replyToken": "R1"}
        tenant = a_tenant()
        with patch.object(line_channel, "reply", new=AsyncMock(return_value=None)) as sent:
            await line_channel._handle_event(app, event, tenant, "token")
        text = sent.await_args.args[1]
        options = sent.await_args.args[3]
        self.assertTrue(text.startswith("目前狀態：智能客服"), text)
        self.assertIn("詢問度不錯", text)
        self.assertIn("不會亂報實際銷量", text)
        self.assertNotIn("人工客服留言流程", text)
        self.assertEqual(options, ["家庭照護使用", "日照照護模組", "物流定位系統"])

    async def test_return_to_bot_button_resumes_before_open_handoff_chitchat(self):
        from app.channels import line_channel
        store = self.FakeStore()
        core = SimpleNamespace(_chitchat=AsyncMock(side_effect=AssertionError("resume command must not call model")))
        app = SimpleNamespace(state=SimpleNamespace(store=store, core=core))
        event = {"source": {"userId": "U1"}, "message": {"text": "繼續問智能客服"}, "replyToken": "R1"}
        tenant = a_tenant()
        with patch.object(line_channel, "reply", new=AsyncMock(return_value=None)) as sent:
            await line_channel._handle_event(app, event, tenant, "token")
        text = sent.await_args.args[1]
        self.assertTrue(text.startswith("目前狀態：智能客服"), text)
        self.assertIn("切回智能客服", text)
        self.assertIn("原本的客服紀錄還在", text)
        self.assertEqual(store.status, "bot")
        self.assertEqual(store.flow["step"], "idle")
        self.assertTrue(any(kwargs.get("model_used") == "handoff-resume-bot" for _, kwargs in store.saved))
        core._chitchat.assert_not_called()

    async def test_random_chitchat_while_handoff_is_open_reminds_and_offers_resume(self):
        from app.channels import line_channel
        store = self.FakeStore()
        core = SimpleNamespace(_chitchat=AsyncMock(side_effect=AssertionError("handoff chitchat must not call model")))
        app = SimpleNamespace(state=SimpleNamespace(store=store, core=core))
        event = {"source": {"userId": "U1"}, "message": {"text": "今天想睡覺"}, "replyToken": "R1"}
        tenant = a_tenant()
        with patch.object(line_channel, "reply", new=AsyncMock(return_value=None)) as sent:
            await line_channel._handle_event(app, event, tenant, "token")
        text = sent.await_args.args[1]
        options = sent.await_args.args[3]
        self.assertTrue(text.startswith("目前狀態：人工客服處理中"), text)
        self.assertIn("我是尋易客服小幫手", text)
        self.assertIn("人工客服需求還在紀錄中", text)
        self.assertIn("繼續問智能客服", options)
        self.assertGreaterEqual(store.refresh_count, 1)
        self.assertTrue(any(kwargs.get("model_used") == "handoff-chitchat" for _, kwargs in store.saved))
        core._chitchat.assert_not_called()

    async def test_contextual_short_answer_beats_handoff_chitchat(self):
        from app.channels import line_channel
        store = self.FakeStore()
        store.history = [
            {"role": "user", "content": "機構導入"},
            {"role": "assistant", "content": "請問您比較接近日照、長照機構，還是醫療院所？"},
            {"role": "user", "content": "外出安全"},
            {"role": "assistant", "content": "外出安全通常包含團體外出、長輩自行離開、出入口提醒與通知對象。若您回「都有」或想問外出管理，我會直接幫您整理成導入／報價需求。"},
        ]
        core = SimpleNamespace(_chitchat=AsyncMock(side_effect=AssertionError("contextual route must not call handoff chitchat")))
        app = SimpleNamespace(state=SimpleNamespace(store=store, core=core))
        event = {"source": {"userId": "U1"}, "message": {"text": "都有"}, "replyToken": "R1"}
        tenant = a_tenant()
        with patch.object(line_channel, "reply", new=AsyncMock(return_value=None)) as sent:
            await line_channel._handle_event(app, event, tenant, "token")
        text = sent.await_args.args[1]
        options = sent.await_args.args[3]
        self.assertIn("導入與報價", text)
        self.assertIn("電話或 Email", text)
        self.assertIn("聯絡客服人員", options)
        self.assertTrue(any(kwargs.get("model_used") == "local-menu" for _, kwargs in store.saved))
        core._chitchat.assert_not_called()

    async def test_contact_button_starts_waiting_flow_without_creating_ticket(self):
        from app.channels import line_channel
        store = self.FakeStore()
        app = SimpleNamespace(state=SimpleNamespace(store=store, core=None))
        event = {"source": {"userId": "U1"}, "message": {"text": "👩‍💼 聯絡客服"}, "replyToken": "R1"}
        tenant = a_tenant()

        async def no_wait_task(*_args, **_kwargs): return None

        with patch.object(line_channel, "_line_handoff_waiting_nudges", new=no_wait_task), \
             patch.object(line_channel, "service_status",
                          new=AsyncMock(return_value={"agent_online": True})), \
             patch.object(line_channel, "reply", new=AsyncMock(return_value=None)) as sent:
            await line_channel._handle_event(app, event, tenant, "token")

        text = sent.await_args.args[1]
        options = sent.await_args.args[3]
        self.assertTrue(text.startswith("目前狀態：等待人工客服接手"), text)
        self.assertIn("▱▱▱ 0/30 秒", text)
        self.assertIn("每 10 秒", text)
        self.assertIn("30 秒", text)
        self.assertIn("先留下資料", options)
        self.assertEqual(store.flow["step"], LINE_WAITING_AGENT_STEP)

    async def _support_command_reply(self, frozen_now):
        """按下「聯絡客服」後實際送出的訊息。時間一定要凍住，否則測試半夜會自己變紅。"""
        from app.channels import line_channel
        from app import service_hours

        store = self.FakeStore()
        app = SimpleNamespace(state=SimpleNamespace(store=store, core=None))
        event = {"source": {"userId": "U1"}, "message": {"text": "👩‍💼 聯絡客服"}, "replyToken": "R1"}
        tenant = a_tenant()

        with patch.object(service_hours, "_clock", lambda tz: frozen_now.astimezone(tz)),              patch.object(line_channel, "reply", new=AsyncMock(return_value=None)) as sent:
            await line_channel._handle_event(app, event, tenant, "token")
        return store, sent.await_args.args[1], sent.await_args.args[3]

    async def test_support_command_with_no_agent_online_goes_straight_to_contact_form(self):
        """Week 1 驗收（規格 §4.3）：無人在線不假裝有人——直接留言、不進等待。

        FakeStore 的 app.state 沒有 pool，service_status 依 fail-closed 視同無人在線，
        同時驗證「資料庫不可用也不讓顧客空等」。這裡凍在平日上午，代表
        「服務時間內但這一刻沒人在座位上」。
        """
        weekday_morning = datetime(2026, 9, 7, 10, 0, tzinfo=TAIPEI)
        store, text, options = await self._support_command_reply(weekday_morning)

        self.assertIn("暫時不在線", text)
        self.assertIn("09:00", text)
        self.assertNotIn("等待進度", text)
        self.assertNotIn("0/30 秒", text)
        self.assertIn("取消留言", options)
        self.assertEqual(store.flow["step"], "contact_bundle")
        self.assertTrue(any(kwargs.get("model_used") == "line-support-offline-form"
                            for _, kwargs in store.saved))

    async def test_support_command_outside_office_hours_states_the_next_open_time(self):
        """非服務時間不能只說「暫時不在線」——要講出客服幾點上班。"""
        friday_night = datetime(2026, 9, 4, 22, 0, tzinfo=TAIPEI)
        store, text, options = await self._support_command_reply(friday_night)

        self.assertIn("現在是非服務時間", text)
        self.assertIn("週一至週五 09:00–18:00", text)
        self.assertIn("9/7（週一）09:00", text)
        self.assertNotIn("暫時不在線", text)
        self.assertNotIn("0/30 秒", text)
        self.assertIn("取消留言", options)
        self.assertEqual(store.flow["step"], "contact_bundle")

    async def test_medical_device_question_starts_handoff_offer(self):
        from app.channels import line_channel
        store = self.FakeStore()
        store.status = "bot"
        app = SimpleNamespace(state=SimpleNamespace(store=store, core=None))
        event = {"source": {"userId": "U1"}, "message": {"text": "這是醫療器材嗎？"}, "replyToken": "R1"}
        tenant = a_tenant()
        with patch.object(line_channel, "reply", new=AsyncMock(return_value=None)) as sent:
            await line_channel._handle_event(app, event, tenant, "token")

        text = sent.await_args.args[1]
        options = sent.await_args.args[3]
        self.assertIn("醫療器材", text)
        self.assertIn("客服人員", text)
        self.assertEqual(set(options), {"繼續問智能客服", "確認聯絡客服"})
        self.assertEqual(store.flow["step"], "confirm")
        self.assertEqual(store.flow["reason"], "medical_device")
        self.assertTrue(any(kwargs.get("handoff_reason") == "medical_device" for _, kwargs in store.saved))

    async def test_waiting_timeout_pushes_contact_bundle(self):
        from app.channels import line_channel
        store = self.FakeStore()
        # 補 started_at：真實 Store.set_handoff_flow 會自動戳；手寫缺欄會被 TTL 當過期。
        store.flow = {
            "step": LINE_WAITING_AGENT_STEP,
            "reason": "user_request",
            "started_at": datetime.now(TAIPEI).isoformat(),
        }
        app = SimpleNamespace(state=SimpleNamespace(store=store))
        with patch.object(line_channel.asyncio, "sleep", new=AsyncMock(return_value=None)), \
             patch.object(line_channel, "push", new=AsyncMock(return_value=True)) as pushed:
            await line_channel._line_handoff_waiting_nudges(app, 7, "U1", "token")
        self.assertIn("▰▱▱ 10/30 秒", pushed.await_args_list[0].args[1])
        self.assertIn("▰▰▱ 20/30 秒", pushed.await_args_list[1].args[1])
        final_push = pushed.await_args_list[-1].args[1]
        self.assertIn("▰▰▰ 30/30 秒", final_push)
        self.assertIn("電話或 Email", final_push)
        self.assertIn("想了解", final_push)
        self.assertEqual(store.flow["step"], "contact_bundle")

    async def test_contact_bundle_precedes_open_handoff_chitchat(self):
        from app.channels import line_channel
        store = self.FakeStore()
        # 補 started_at：真實 Store.set_handoff_flow 會自動戳；手寫缺欄會被 TTL 當過期。
        store.flow = {
            "step": "contact_bundle",
            "reason": "user_request",
            "started_at": datetime.now(TAIPEI).isoformat(),
        }
        store.status = "handoff"
        core = SimpleNamespace(_chitchat=AsyncMock(side_effect=AssertionError("contact form must win")))
        app = SimpleNamespace(state=SimpleNamespace(store=store, core=core))
        event = {"source": {"userId": "U1"}, "message": {"text": "090000000065 問照護問題"}, "replyToken": "R1"}
        tenant = a_tenant()
        with patch.object(line_channel, "reply", new=AsyncMock(return_value=None)) as sent:
            await line_channel._handle_event(app, event, tenant, "token")
        text = sent.await_args.args[1]
        self.assertIn("客服接手會比較快", text)
        self.assertIn("同意並送出", sent.await_args.args[3])
        self.assertEqual(store.flow["step"], "consent")
        core._chitchat.assert_not_called()

    async def test_completed_flow_releases_to_handoff_chitchat(self):
        from app.channels import line_channel
        store = self.FakeStore()
        store.flow = {"step": "complete", "reason": "user_request"}
        store.status = "handoff"
        core = SimpleNamespace(_chitchat=AsyncMock(side_effect=AssertionError("handoff chitchat must not call model")))
        app = SimpleNamespace(state=SimpleNamespace(store=store, core=core))
        event = {"source": {"userId": "U1"}, "message": {"text": "你今天早上吃什麼"}, "replyToken": "R1"}
        tenant = a_tenant()
        with patch.object(line_channel, "reply", new=AsyncMock(return_value=None)) as sent:
            await line_channel._handle_event(app, event, tenant, "token")
        text = sent.await_args.args[1]
        self.assertNotIn("流程已結束", text)
        self.assertTrue(any(term in text for term in ("吃飯", "能量", "肚子", "尋易")), text)
        core._chitchat.assert_not_called()
        self.assertEqual(store.flow["step"], "idle")


class WebQuickPathTests(unittest.IsolatedAsyncioTestCase):
    class FakeStore:
        def __init__(self):
            self.saved = []
            self.flow = None
            self.casual_count = 0
            self.history = []

        async def get_or_create_conversation(self, *_):
            return {"id": 7, "status": "bot", "preferred_lang": "zh-TW"}

        async def get_handoff_flow(self, _):
            return self.flow

        async def get_history(self, *_args, **_kwargs):
            return self.history

        async def set_handoff_flow(self, _, state):
            self.flow = state

        async def count_recent_casual_replies(self, *_args):
            return self.casual_count

        async def save_message(self, *args, **kwargs):
            self.saved.append((args, kwargs))

    async def test_quick_path_returns_local_menu_json_and_background_persists(self):
        from app.channels.web_channel import web_chat_quick
        store = self.FakeStore()
        tenant = a_tenant(min_relevance_score=0.5)
        tenants = SimpleNamespace(by_slug=lambda slug: tenant if slug == "uttec" else None)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            store=store,
            tenants=tenants,
        )))

        payload = await web_chat_quick(request, Response(), session_id="quick-test", message="選單", tenant="uttec")
        self.assertTrue(payload["hit"])
        self.assertIn("歡迎來到", payload["text"])
        self.assertGreaterEqual(len(payload["options"]), 3)
        self.assertEqual(payload["latency_ms"], 0)

    async def test_quick_path_returns_ecommerce_order_lookup_locally(self):
        from app.channels.web_channel import web_chat_quick
        store = self.FakeStore()
        tenant = a_tenant(id=2, slug="fit-notes", name="Fit-Notes", min_relevance_score=0.5)
        tenants = SimpleNamespace(by_slug=lambda slug: tenant if slug == "fit-notes" else None)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            store=store,
            tenants=tenants,
        )))

        payload = await web_chat_quick(
            request, Response(), session_id="quick-test", message="查詢訂單", tenant="fit-notes",
        )
        self.assertTrue(payload["hit"])
        self.assertIn("訂單編號", payload["text"])
        self.assertIn("Email 或電話", payload["text"])
        self.assertNotIn("已查到", payload["text"])
        self.assertIn("聯絡客服人員", payload["options"])

    async def test_quick_path_returns_sales_reputation_locally(self):
        from app.channels.web_channel import web_chat_quick
        store = self.FakeStore()
        tenant = a_tenant(min_relevance_score=0.5)
        tenants = SimpleNamespace(by_slug=lambda slug: tenant if slug == "uttec" else None)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            store=store,
            tenants=tenants,
        )))

        payload = await web_chat_quick(
            request, Response(), session_id="quick-test", message="你們的商品賣得如何", tenant="uttec",
        )
        self.assertTrue(payload["hit"])
        self.assertIn("詢問度不錯", payload["text"])
        self.assertIn("不會亂報實際銷量", payload["text"])
        self.assertNotIn("人工客服", payload["text"])

    async def test_quick_path_returns_service_institution_and_logistics_locally(self):
        from app.channels.web_channel import web_chat_quick
        store = self.FakeStore()
        tenant = a_tenant(min_relevance_score=0.5)
        tenants = SimpleNamespace(by_slug=lambda slug: tenant if slug == "uttec" else None)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            store=store,
            tenants=tenants,
        )))

        cases = [
            ("請問貴公司的服務", "定位鞋墊＋Ultra Tag App", "方案報價"),
            ("日照導入", "日照／長照導入", "聯絡客服人員"),
            ("物流定位", "物流定位", "載具／籠車"),
        ]
        for message, expected_text, expected_option in cases:
            payload = await web_chat_quick(request, Response(), session_id=f"quick-{message}", message=message, tenant="uttec")
            self.assertTrue(payload["hit"], message)
            self.assertIn(expected_text, payload["text"])
            self.assertTrue(any(expected_option in option for option in payload["options"]), payload["options"])
            self.assertEqual(payload["latency_ms"], 0)

    async def test_quick_path_returns_commerce_menu_locally(self):
        from app.channels.web_channel import web_chat_quick
        store = self.FakeStore()
        tenant = a_tenant(min_relevance_score=0.5)
        tenants = SimpleNamespace(by_slug=lambda slug: tenant if slug == "uttec" else None)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            store=store,
            tenants=tenants,
        )))

        payload = await web_chat_quick(
            request, Response(), session_id="quick-commerce", message="購物須知", tenant="uttec",
        )

        self.assertTrue(payload["hit"])
        self.assertIn("付款", payload["text"])
        self.assertLessEqual(len(payload["options"]), 4)
        self.assertEqual(payload["options"], ["付款", "發票", "配送", "退貨"])

    async def test_quick_path_does_not_intercept_contact_need_or_support(self):
        from app.channels.web_channel import web_chat_quick
        store = self.FakeStore()
        tenant = a_tenant(min_relevance_score=0.5)
        tenants = SimpleNamespace(by_slug=lambda slug: tenant if slug == "uttec" else None)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            store=store,
            tenants=tenants,
        )))

        for message in ("想了解家庭照護方案", "客服", "請轉人工"):
            payload = await web_chat_quick(request, Response(), session_id="quick-test", message=message, tenant="uttec")
            self.assertFalse(payload["hit"], message)

    async def test_quick_path_uses_context_before_smalltalk_or_fallback(self):
        from app.channels.web_channel import web_chat_quick
        store = self.FakeStore()
        store.history = [
            {"role": "user", "content": "機構導入"},
            {"role": "assistant", "content": "請問您比較接近日照、長照機構，還是醫療院所？"},
            {"role": "user", "content": "外出安全"},
            {"role": "assistant", "content": "外出安全通常包含團體外出、長輩自行離開、出入口提醒與通知對象。若您回「都有」或想問外出管理，我會直接幫您整理成導入／報價需求。"},
        ]
        tenant = a_tenant(min_relevance_score=0.5)
        tenants = SimpleNamespace(by_slug=lambda slug: tenant if slug == "uttec" else None)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            store=store,
            tenants=tenants,
        )))

        payload = await web_chat_quick(request, Response(), session_id="quick-test", message="都有", tenant="uttec")
        self.assertTrue(payload["hit"])
        self.assertIn("導入與報價", payload["text"])
        self.assertIn("聯絡客服人員", payload["options"])

    async def test_quick_path_does_not_steal_active_contact_form(self):
        from app.channels.web_channel import web_chat_quick
        store = self.FakeStore()
        # 補 started_at：真實 Store.set_handoff_flow 會自動戳；手寫缺欄會被 TTL 當過期。
        store.flow = {
            "step": "contact_bundle",
            "reason": "user_request",
            "started_at": datetime.now(TAIPEI).isoformat(),
        }
        store.history = [
            {"role": "assistant", "content": "外出安全通常包含團體外出、長輩自行離開。若您回「都有」，我會整理成導入／報價需求。"},
        ]
        tenant = a_tenant(min_relevance_score=0.5)
        tenants = SimpleNamespace(by_slug=lambda slug: tenant if slug == "uttec" else None)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            store=store,
            tenants=tenants,
        )))

        payload = await web_chat_quick(request, Response(), session_id="quick-test", message="都有", tenant="uttec")
        self.assertFalse(payload["hit"])

    async def test_quick_path_returns_safe_smalltalk_and_cleaning_locally(self):
        from app.channels.web_channel import web_chat_quick
        store = self.FakeStore()
        tenant = a_tenant(min_relevance_score=0.5)
        tenants = SimpleNamespace(by_slug=lambda slug: tenant if slug == "uttec" else None)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            store=store,
            tenants=tenants,
        )))

        weather = await web_chat_quick(request, Response(), session_id="quick-test", message="今天天氣真好", tenant="uttec")
        self.assertTrue(weather["hit"])
        self.assertIn("天氣", weather["text"])

        cleaning = await web_chat_quick(request, Response(), session_id="quick-test", message="鞋墊弄濕怎麼辦", tenant="uttec")
        self.assertTrue(cleaning["hit"])
        self.assertIn("防潑水設計", cleaning["text"])

    async def test_quick_path_allows_two_smalltalk_turns_then_redirects(self):
        from app.channels.web_channel import web_chat_quick
        store = self.FakeStore()
        tenant = a_tenant(min_relevance_score=0.5)
        tenants = SimpleNamespace(by_slug=lambda slug: tenant if slug == "uttec" else None)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            store=store,
            tenants=tenants,
        )))

        store.casual_count = 0
        first = await web_chat_quick(request, Response(), session_id="quick-test", message="我很累想要睡覺了", tenant="uttec")
        store.casual_count = 1
        second = await web_chat_quick(request, Response(), session_id="quick-test", message="你要我說些什麼", tenant="uttec")
        store.casual_count = 2
        third = await web_chat_quick(request, Response(), session_id="quick-test", message="你想睡？", tenant="uttec")

        self.assertTrue(first["hit"])
        self.assertTrue(second["hit"])
        self.assertTrue(third["hit"])
        self.assertNotIn("真人", first["text"])
        self.assertNotIn("真人", second["text"])
        self.assertTrue(any(topic in third["text"] for topic in ("尋易", "鞋墊", "App", "照護", "方案")), third["text"])
        self.assertNotIn("真人", third["text"])


class AgentTakeoverNoticeTests(unittest.IsolatedAsyncioTestCase):
    """客服接手後，顧客必須知道，且等待倒數必須停下來。

    修復前：claim 只更新工單擁有者，顧客端毫無訊息，而倒數只看 handoff flow
    的 step，於是真人已接手、顧客仍在 30 秒後被推去填留言表單（規格 §9）。
    """

    class FakeStore:
        def __init__(self):
            self.flow = {"step": "line_waiting_agent", "reason": "user_request"}
            self.saved = []

        async def set_handoff_flow(self, conversation_id, state):
            self.flow = state

        async def get_handoff_assignment(self, conversation_id):
            return {"state": "assigned", "agent_name": "小美"}

        async def save_message(self, conversation_id, role, content, **kwargs):
            self.saved.append((role, content, kwargs))

    def _request(self, store, row):
        pool = SimpleNamespace()
        return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(store=store, pool=pool))), row

    async def test_takeover_notifies_line_customer_and_stops_the_countdown(self):
        from app import admin
        store = self.FakeStore()
        row = {"conversation_id": 7, "resolved_at": None, "channel": "line",
               "external_user_id": "U1", "credentials": {"channel_token": "tok"}}
        request, _ = self._request(store, row)

        with patch.object(admin, "_handoff_delivery_row", new=AsyncMock(return_value=row)), \
             patch.object(admin, "line_push", new=AsyncMock(return_value=True)) as pushed:
            await admin._announce_agent_takeover(request, 42)

        # 顧客真的收到通知，而且看得到是誰接手。
        pushed.assert_awaited_once()
        notice = pushed.await_args.args[1]
        self.assertIn("小美", notice)
        self.assertIn("接手", notice)
        self.assertIn("切回智能客服", notice)
        # 倒數只看 step：必須離開等待態，否則顧客仍會被推去填表單。
        self.assertNotEqual(store.flow["step"], "line_waiting_agent")
        # 且必須是 idle——line_channel 會把其他 step 餵進留言表單狀態機。
        self.assertEqual(store.flow["step"], "idle")
        self.assertTrue(any(kwargs.get("model_used") == "agent-takeover-notice"
                            for _, _, kwargs in store.saved))

    async def test_takeover_survives_push_failure_without_losing_the_claim(self):
        from app import admin
        store = self.FakeStore()
        row = {"conversation_id": 7, "resolved_at": None, "channel": "line",
               "external_user_id": "U1", "credentials": {"channel_token": "tok"}}
        request, _ = self._request(store, row)

        with patch.object(admin, "_handoff_delivery_row", new=AsyncMock(return_value=row)), \
             patch.object(admin, "line_push", new=AsyncMock(return_value=False)):
            await admin._announce_agent_takeover(request, 42)

        # 推播失敗不得讓接手失敗，倒數一樣要停。
        self.assertEqual(store.flow["step"], "idle")

    async def test_takeover_skips_resolved_ticket(self):
        from app import admin
        store = self.FakeStore()
        row = {"conversation_id": 7, "resolved_at": "2026-09-01", "channel": "line",
               "external_user_id": "U1", "credentials": {}}
        request, _ = self._request(store, row)

        with patch.object(admin, "_handoff_delivery_row", new=AsyncMock(return_value=row)), \
             patch.object(admin, "line_push", new=AsyncMock(return_value=True)) as pushed:
            await admin._announce_agent_takeover(request, 42)

        pushed.assert_not_awaited()
        self.assertEqual(store.flow["step"], "line_waiting_agent")


# ---------------------------------------------------------------------------
# 「模型看得到幾輪對話」——原本是 assertNotIn("limit=8", 原始碼)
#
# 那個寫法守不住它宣稱的事。這一段的程式碼旁邊本來就有註解在解釋
# 「為什麼從 8 輪加到 12 輪」，只要有人把 `limit=8` 這四個字寫進那句解釋
# （而解釋這件事正是我們希望他做的），測試就永遠紅、程式一個字沒改。
# 反過來也一樣壞：有人把上限改成 `limit=SHORT_WINDOW`，字面對不上，
# 測試照樣綠——顧客從此只剩四輪記憶，而沒有任何一條紅燈亮起來。
#
# 現在分兩層：
#   1. 行為：真的跑一次 LINE 的問答路徑，接住倉庫實際被要求的輪數。
#   2. 語法樹：把兩個管道的**每一處**呼叫都掃過，不看字面看節點。
#
# 為什麼還需要第 2 層。這兩支模組總共有五處 `_context_history(...)`，
# 散在五個不同的分支（一般問答、選單、工單狀態、網頁 SSE……）。
# 行為測試一次只跑得到一條分支，剩下四處等於沒人看；而「少數幾條分支
# 悄悄用了比較短的視窗」正好是這件事最可能出錯的方式。
# 語法樹掃描不是退而求其次，是拿來補行為測試蓋不到的面。
# ---------------------------------------------------------------------------

MIN_CONTEXT_TURNS = 12
CONTEXT_MODULES = ("app/channels/line_channel.py", "app/channels/web_channel.py")


def _context_history_limits(module_path: str) -> list[tuple[int, int]]:
    """回傳 [(行號, 實際要求的輪數)]，涵蓋每一處呼叫與函式自己的預設值。

    只看 `ast.Call` 與 `ast.FunctionDef` 節點。註解與 docstring 對 `ast.parse`
    而言不存在，所以寫得再詳細也影響不了這裡的結果——這正是換掉字串比對的理由。

    沒寫 limit 的呼叫端拿到的是函式預設值，所以預設值本身也要一起看：
    只守呼叫端的話，把 `def _context_history(..., limit=4)` 改小就能整批繞過。
    """
    tree = ast.parse(pathlib.Path(module_path).read_text(encoding="utf-8"))
    found: list[tuple[int, int]] = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.AsyncFunctionDef)
                and node.name == "_context_history"):
            for name, default in zip(
                    node.args.args[-len(node.args.defaults):] if node.args.defaults else [],
                    node.args.defaults):
                if name.arg == "limit" and isinstance(default, ast.Constant):
                    found.append((node.lineno, default.value))
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
        if name != "_context_history":
            continue
        for keyword in node.keywords:
            if keyword.arg == "limit" and isinstance(keyword.value, ast.Constant):
                found.append((node.lineno, keyword.value.value))
    return found


class _ContextRecordingStore:
    """只記下「被要求幾輪」的假倉庫。"""

    def __init__(self):
        self.limits: list[int] = []

    async def get_or_create_conversation(self, _tenant_id, _channel, _user_id):
        return {"id": 1, "status": "bot", "preferred_lang": "zh-TW"}

    async def get_handoff_flow(self, _conversation_id):
        return None

    async def set_handoff_flow(self, _conversation_id, _state):
        return None

    async def refresh_conversation_memory(self, _conversation_id):
        return None

    async def get_context_history(self, _conversation_id, limit: int):
        self.limits.append(limit)
        return []

    async def save_message(self, *_a, **_kw):
        return None

    async def set_lang(self, *_a):
        return None

    async def count_recent_low_score(self, *_a):
        return 0

    async def count_recent_casual_replies(self, *_a):
        return 0


class _StubCore:
    def __init__(self):
        self.histories: list[list[dict]] = []

    async def handle(self, _message, _tenant, history=None, **_kw):
        self.histories.append(history or [])
        return SimpleNamespace(
            text="好的。", sources=[], handoff=False, handoff_reason=None,
            top_score=0.9, cited_chunk_ids=None, model_used="fake", latency_ms=1,
            options=None,
        )


class ContextWindowTests(unittest.TestCase):
    def test_a_line_question_asks_the_store_for_twelve_turns(self):
        """真的跑一次問答，看倉庫實際被要求幾輪——不是看原始碼寫了幾。"""
        from app.channels import line_channel

        store = _ContextRecordingStore()
        core = _StubCore()
        app = SimpleNamespace(state=SimpleNamespace(store=store, core=core))
        tenant = a_tenant()
        event = {
            "source": {"userId": "U-customer-1"},
            "message": {"type": "text", "text": "我昨天走路的時候覺得有點卡卡的"},
            "replyToken": "reply-token-1",
        }

        async def noop(*_a, **_kw):
            return None

        with patch.object(line_channel, "reply", noop), \
             patch.object(line_channel, "show_loading", noop), \
             patch.object(line_channel.logger, "exception") as logged:
            asyncio.run(line_channel._handle_event(app, event, tenant, "token"))

        # `_handle_event` 把整段包在 except Exception 裡：假倉庫少一個方法，
        # 錯誤會被吞掉，`limits` 空著看起來就像「這條路沒有取歷史」。
        self.assertEqual(logged.call_args_list, [],
                         "事件處理中有例外被吞掉，下面的數字都不算數")
        self.assertTrue(store.limits, "問答路徑完全沒有向倉庫要對話歷史")
        self.assertTrue(all(n >= MIN_CONTEXT_TURNS for n in store.limits), (
            f"LINE 問答實際只要了 {store.limits} 輪對話，低於 {MIN_CONTEXT_TURNS}。"
            "視窗太短時，顧客講過的需求會在同一通對話裡被忘掉。"))
        self.assertEqual(len(core.histories), 1, "問題沒有進到聊天核心")

    def test_every_call_site_in_both_channels_asks_for_enough_turns(self):
        """兩個管道的每一處呼叫都掃過，一處都不能用比較短的視窗。"""
        for module_path in CONTEXT_MODULES:
            limits = _context_history_limits(module_path)
            self.assertTrue(limits, f"{module_path} 裡找不到任何 _context_history 呼叫，"
                                    "不是掃描壞了就是這條保護已經被整個拆掉")
            too_short = [(line, value) for line, value in limits
                         if not isinstance(value, int) or value < MIN_CONTEXT_TURNS]
            self.assertEqual(too_short, [], (
                f"{module_path} 有呼叫端只要了不足 {MIN_CONTEXT_TURNS} 輪的對話："
                f"{too_short}（格式為 行號, 輪數）。"))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
