import json
import pathlib
import sys
import unittest
import asyncio
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.channels.web_channel import ChatRequest, web_chat  # noqa: E402
from app.chat_core import Reply  # noqa: E402


class FakeStore:
    def __init__(self):
        self.flow = None
        self.created = 0
        self.messages = []

    async def get_or_create_conversation(self, *_):
        return {"id": 7, "status": "bot", "preferred_lang": "zh-TW"}

    async def get_handoff_flow(self, _): return self.flow
    async def set_handoff_flow(self, _, state): self.flow = state
    async def save_message(self, *args, **kwargs): self.messages.append((args, kwargs))
    async def create_handoff(self, *args, **kwargs): self.created += 1
    async def append_handoff_contact(self, *args, **kwargs): return True
    async def get_history(self, *_, **__): return []
    async def count_recent_low_score(self, *_): return 0
    async def count_recent_casual_replies(self, *_): return 0
    async def set_lang(self, *_): return None


class FakeCore:
    async def handle(self, *_args, **_kwargs):
        return Reply(text="準備轉客服", handoff=True, handoff_reason="user_request")


class WebHandoffConfirmationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = FakeStore()
        tenant = SimpleNamespace(id=21, slug="uttec", relevance_threshold=0.5)
        tenants = SimpleNamespace(by_slug=lambda slug: tenant if slug == "uttec" else None)
        state = SimpleNamespace(store=self.store, core=FakeCore(), tenants=tenants)
        self.request = SimpleNamespace(app=SimpleNamespace(state=state))

    async def _send(self, message):
        response = await web_chat(ChatRequest(session_id="confirm-test", message=message, tenant="uttec"), self.request)
        if hasattr(response, "body") and not hasattr(response, "body_iterator"):
            await asyncio.sleep(0)
            return response.body.decode() if isinstance(response.body, bytes) else response.body
        body = ""
        async for chunk in response.body_iterator:
            body += chunk.decode() if isinstance(chunk, bytes) else chunk
        await asyncio.sleep(0)
        return body

    @staticmethod
    def _event(body, name):
        blocks = [block for block in body.split("\n\n") if block.startswith(f"event: {name}\n")]
        return json.loads(blocks[-1].split("data: ", 1)[1]) if blocks else None

    async def test_ticket_requires_contact_need_and_consent(self):
        """明說要找人的顧客，不再被問一次「你確定嗎」。

        2026-09-09：`offer()` 對 `contact_start`／`user_request` 改成直接進
        contact_bundle。原本這裡先出一頁「繼續問智能客服／確認聯絡客服」，
        顧客已經說要找人了還要再按一次確認，多一步就多一個放棄的機會。
        票還是要三樣才成立：聯絡方式、想被協助的事、同意送出——那三道沒有變。
        """
        contact_prompt = self._event(await self._send("轉客服人員"), "answer")
        self.assertEqual(self.store.created, 0)
        self.assertIn("電話或 Email", contact_prompt["text"])
        self.assertEqual(contact_prompt["options"], ["取消留言"],
                         "已經明說要找人，不該再問一次要不要找人")

        missing_need = self._event(await self._send("0912-345-678"), "answer")
        self.assertIn("想被協助的事", missing_need["text"])
        self.assertEqual(self.store.created, 0)

        summary = self._event(await self._send("想了解家庭照護方案"), "answer")
        self.assertIn("聯絡方式", summary["text"])
        self.assertIn("想被協助的事", summary["text"])
        self.assertEqual(self.store.created, 0)

        completed = self._event(await self._send("同意並送出"), "handoff")
        self.assertIsNotNone(completed)
        self.assertEqual(self.store.created, 1)

    async def test_continue_cancels_without_ticket(self):
        await self._send("轉客服人員")
        continued = self._event(await self._send("繼續問智能客服"), "answer")
        self.assertIn("留在智能客服", continued["text"])
        self.assertEqual(self.store.created, 0)

    async def test_a_product_question_mid_flow_is_answered_without_losing_the_form(self):
        """流程中插一句產品問題：要回答他，而且**不能把他填到一半的表單丟掉**。

        2026-09-09 改。舊行為是把流程整個清成 idle——顧客問完一句，
        剛剛留的資料就沒了，而畫面上沒有任何地方告訴他這件事。
        現在改成答完再提醒「剛才那格還在等您」，狀態原地保留。
        """
        await self._send("轉客服人員")
        answered = self._event(await self._send("鞋墊怎麼用"), "answer")
        self.assertIn("4 步驟", answered["text"], "插問沒有被回答")
        self.assertEqual(self.store.flow["step"], "contact_bundle",
                         "插一句話就把顧客填到一半的留言流程清掉了")
        self.assertIn("還在等您", answered["text"], "沒有告訴顧客流程還在進行")
        self.assertEqual(self.store.created, 0)

    async def test_contact_start_shows_soft_offer_before_collecting(self):
        """按「聯絡客服人員」＝contact_start kind 先軟引導、不立刻收資料。

        團隊 2026-10-14 R1：95% 問題智能客服處理、客服是最後手段。
        contact_start 不再直進 bundle；給顧客一次「可以留言，也可直接問」的選擇。
        顧客點按鈕觸發 HUMAN_REQUEST_KEYWORDS 匹配、下輪才真正進 bundle。
        `low_confidence` 另一條路（test_low_confidence_offer_asks_customer_to_choose）
        依然用自己的 soft 文案，兩條不混。
        醫療器材高風險（medical_device）仍直進 bundle，另案測。
        """
        offered = self._event(await self._send("聯絡客服人員"), "answer")
        # 軟引導文案（line_menu.contact_start response）：告知可轉+提下一步會問什麼。
        self.assertIn("協助您聯絡客服", offered["text"])
        self.assertIn("送出前會再確認", offered["text"])
        # 不是舊的 handoff_flow.offer_contact bundle banner（下面兩句舊字樣）
        self.assertNotIn("好，我幫您轉給客服人員", offered["text"])
        self.assertNotIn("我就把重點交給他們", offered["text"])
        # 保留「聯絡客服人員」按鈕讓顧客下輪真轉
        self.assertIn("聯絡客服人員", offered["options"])
        # flow state 不被設成 contact_bundle（跟舊行為最大差異、new path 完全不碰 flow）
        if self.store.flow is not None:
            self.assertNotEqual(self.store.flow.get("step"), "contact_bundle")
        self.assertEqual(self.store.created, 0)

    async def test_low_confidence_offer_asks_customer_to_choose(self):
        class LowConfidenceCore:
            async def handle(self, *_args, **_kwargs):
                return Reply(text="低信心", handoff=True, handoff_reason="low_confidence")

        self.request.app.state.core = LowConfidenceCore()
        offered = self._event(await self._send("我問一個你不知道的問題"), "answer")
        # 斷言意圖而非字句：低信心必須先請顧客選方向，且兩條路都要在。
        self.assertIn("智能客服", offered["text"])
        self.assertTrue(any(term in offered["text"] for term in ("客服人員", "人工客服")),
                        offered["text"])
        self.assertNotIn("怕答得不夠準", offered["text"])
        self.assertEqual(offered["options"], ["繼續問智能客服", "確認聯絡客服"])
        self.assertEqual(self.store.created, 0)

    async def test_direct_contact_and_need_at_confirm_is_preserved(self):
        await self._send("轉客服人員")
        summary = self._event(await self._send("0912-345-678，想了解家庭方案"), "answer")
        self.assertIn("0912-345-678", summary["text"])
        self.assertIn("想了解家庭方案", summary["text"])
        self.assertEqual(self.store.flow["step"], "consent")
        self.assertEqual(self.store.created, 0)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
