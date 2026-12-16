import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import itertools

from app import line_menu, smalltalk
from app.tenants import Tenant
from app.handoff_flow import with_started_at as _with_started_at  # noqa: E402
from app.line_menu import detect, detect_contextual, response


class LineRealFeelPredeployScenarioTests(unittest.IsolatedAsyncioTestCase):
    """部署前顧客感受驗收：不是只測能不能回，而是測是否像客服在理解。"""

    def setUp(self):
        """重置變體輪播，讓本檔的斷言不受執行順序影響。

        回答變體是模組層的 itertools.cycle（line_menu.py 的 _VOICE_LIKE_CYCLES、
        smalltalk.py 的 _ZH_SCENARIO_CYCLES）。任何先跑的測試都會推進游標，
        於是本檔在單獨跑時綠、在全套裡紅——2026-09-01 就這樣誤判過一次。
        """
        line_menu._VOICE_LIKE_CYCLES = {
            kind: itertools.cycle(texts)
            for kind, texts in line_menu.VOICE_LIKE_VARIANTS.items()
        }
        smalltalk._ZH_SCENARIO_CYCLES = {
            kind: itertools.cycle(replies)
            for kind, replies in smalltalk.ZH_SCENARIO_VARIANTS.items()
        }

    def test_twenty_common_customer_openings_have_precise_warm_routes(self):
        cases = [
            ("我像知道你們的商品", "product", ("AI 智慧定位鞋墊", "Ultra Tag")),
            ("請介紹一下商品", "product", ("官網", "家庭照護")),
            ("想知道你們的方案", "plan_discovery", ("家庭照護", "日照")),
            ("可以報價嗎", "quote", ("報價", "不亂猜")),
            ("長照3.0可以免費買嗎", "care_plan", ("長照 3.0", "並非每位使用者都能免費取得")),
            ("家裡有失智症可以用嗎", "care_fit", ("安心", "固定穿")),
            ("老人家走失怎麼辦", "wandering_emergency", ("報警", "定位鞋墊")),
            ("家屬想看定位", "family_plan", ("家庭照護", "請問")),
            ("日照想導入", "institution_detail", ("日照／長照", "電話或 Email")),
            ("醫療／長照機構", "partner_institution", ("長照", "電話或 Email")),
            ("外出安全怎麼管", "daycare_outdoor", ("外出安全", "外出管理")),
            ("物流定位可以嗎", "logistics_detail", ("物流", "倉儲")),
            ("倉儲定位", "logistics_detail", ("倉儲", "物流")),
            ("代理商合作", "partner_agent_detail", ("代理", "合作")),
            ("藥局可以合作嗎", "partner_retail_detail", ("藥局", "合作")),
            ("APP去哪下載", "app_download", ("iOS", "Android")),
            ("哪邊安裝", "install_clarify", ("鞋墊", "Ultra Tag")),
            ("尺寸有哪些", "spec", ("S", "L")),
            ("弄濕怎麼辦", "water_resistance", ("防潑水", "柔性棉布")),
            ("這是醫療器材嗎", "medical_device", ("醫療器材", "客服人員")),
        ]
        self.assertGreaterEqual(len(cases), 20)
        for question, expected_kind, markers in cases:
            with self.subTest(question=question):
                kind = detect(question)
                self.assertEqual(kind, expected_kind)
                text, options = response(kind)
                self.assertTrue(text)
                self.assertLessEqual(len(text), 350, text)
                self.assertLessEqual(text.count("請問"), 1, text)
                self.assertNotIn("這題我還差一點點資料", text)
                self.assertNotIn("抓您的語氣", text)
                for marker in markers:
                    self.assertIn(marker, text)
                if options:
                    self.assertLessEqual(len(options), 4)

    def test_institution_context_memory_reaches_ready_to_handoff_without_extra_questionnaire(self):
        history = [
            {"role": "user", "content": "醫療／長照機構"},
            {"role": "assistant", "content": response("partner_institution")[0]},
            {"role": "user", "content": "外出安全"},
            {"role": "assistant", "content": response("daycare_outdoor")[0]},
        ]
        kind = detect_contextual("都有", history)
        self.assertEqual(kind, "institution_service_ready")
        text, options = response(kind)
        self.assertIn("外出安全", text)
        self.assertIn("導入與報價", text)
        self.assertIn("電話或 Email", text)
        self.assertNotIn("您是醫療", text)
        self.assertNotIn("機構類型", text)
        self.assertNotIn("大約人數", text)
        self.assertIn("聯絡客服人員", options)

    class FakeStore:
        def __init__(self):
            self.flow = None
            self.status = "bot"
            self.saved = []
            self.created = []
            self.appended = []

        async def get_or_create_conversation(self, *_args):
            return {"id": 7, "status": self.status, "preferred_lang": "zh-TW"}

        async def get_handoff_flow(self, _conversation_id):
            return self.flow

        async def set_handoff_flow(self, _conversation_id, state):
            # 真的 Store 會補 started_at（app/store.py:445）。替身不補的話，
            # 它產生的是真實系統不會出現的形狀，加上 TTL 之後會被判成已放棄。
            self.flow = _with_started_at(state)

        async def get_history(self, *_args, **_kwargs):
            return []

        async def count_recent_low_score(self, *_args, **_kwargs):
            return 0

        async def count_recent_casual_replies(self, *_args, **_kwargs):
            return 0

        async def save_message(self, *args, **kwargs):
            self.saved.append((args, kwargs))

        async def create_handoff(self, *args, **kwargs):
            self.created.append((args, kwargs))

        async def append_handoff_contact(self, *args):
            self.appended.append(args)
            return True

    async def test_line_customer_service_button_waits_then_collects_two_field_note(self):
        from app.channels import line_channel

        store = self.FakeStore()
        app = SimpleNamespace(state=SimpleNamespace(store=store, core=None))
        tenant = Tenant(id=21, slug="uttec", name="UTTEC 有創科技")
        event = {"source": {"userId": "U1"}, "message": {"text": "👩‍💼 聯絡客服"}, "replyToken": "R1"}

        async def no_background_wait(*_args, **_kwargs):
            return None

        with patch.object(line_channel, "_line_handoff_waiting_nudges", new=no_background_wait), \
             patch.object(line_channel, "service_status",
                          new=AsyncMock(return_value={"agent_online": True})), \
             patch.object(line_channel, "reply", new=AsyncMock(return_value=None)) as sent:
            await line_channel._handle_event(app, event, tenant, "token")

        self.assertEqual(store.flow["step"], line_channel.LINE_WAITING_AGENT_STEP)
        self.assertEqual(store.created, [])
        waiting_text = sent.await_args.args[1]
        waiting_options = sent.await_args.args[3]
        self.assertIn("0/30 秒", waiting_text)
        self.assertIn("兩個小格子", waiting_text)
        self.assertIn("先留下資料", waiting_options)

        contact_event = {"source": {"userId": "U1"}, "message": {"text": "0933726474 規劃日照外出安全導入"}, "replyToken": "R2"}
        with patch.object(line_channel, "reply", new=AsyncMock(return_value=None)) as sent:
            await line_channel._handle_event(app, contact_event, tenant, "token")

        confirm_text = sent.await_args.args[1]
        confirm_options = sent.await_args.args[3]
        self.assertEqual(store.flow["step"], "consent")
        self.assertIn("0933726474", confirm_text)
        self.assertIn("日照外出安全導入", confirm_text)
        self.assertIn("同意並送出", confirm_options)

        consent_event = {"source": {"userId": "U1"}, "message": {"text": "同意並送出"}, "replyToken": "R3"}
        with patch.object(line_channel, "reply", new=AsyncMock(return_value=None)) as sent:
            await line_channel._handle_event(app, consent_event, tenant, "token")

        done_text = sent.await_args.args[1]
        self.assertIn("完成", done_text)
        self.assertEqual(len(store.created), 1)
        self.assertEqual(len(store.appended), 1)
        self.assertIn("日照外出安全導入", store.appended[0][1])


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
