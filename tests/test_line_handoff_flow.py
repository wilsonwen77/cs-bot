import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(ROOT))

from app.handoff_flow import USER_REQUEST_OFFER_VARIANTS, advance, contact_summary, offer
from app.channels.line_channel import _text_message
from app.prompts import handoff_message


class LineHandoffFlowTests(unittest.TestCase):
    def test_offer_requires_confirmation(self):
        result = offer("low_confidence")
        self.assertEqual(result.state["step"], "confirm")
        # 斷言「意圖」而非特定字句：低信心時要先跟顧客對齊方向，
        # 並同時給出「續留智能客服」與「轉真人」兩條路。綁死文案會讓
        # 每次語氣優化都變成假紅燈（2026-09-01 C-1 改文案時實際發生）。
        self.assertIn("智能客服", result.text)
        self.assertTrue(any(term in result.text for term in ("客服人員", "人工客服")), result.text)
        self.assertIn("繼續問智能客服", result.options)
        self.assertIn("確認聯絡客服", result.options)
        self.assertFalse(result.complete)

    def test_cancel_keeps_bot_available(self):
        result = advance(offer().state, "繼續問智能客服")
        self.assertTrue(result.cancelled)
        self.assertEqual(result.state["step"], "idle")

    def test_full_line_native_form(self):
        state = offer().state
        for answer, expected in [
            ("確認聯絡客服", "contact_bundle"),
            ("0912345678 想了解家庭照護方案", "consent"),
        ]:
            result = advance(state, answer); state = result.state
            self.assertEqual(state["step"], expected)
            self.assertFalse(result.complete)
        result = advance(state, "同意並送出")
        self.assertTrue(result.complete)
        summary = contact_summary(result.state)
        self.assertIn("姓名：未提供", summary)
        self.assertIn("0912345678", summary)
        self.assertIn("家庭照護方案", summary)
        self.assertIn("使用場景：家庭照護", summary)
        self.assertIn("聯絡同意：是", summary)

    def test_consent_accepts_customer_synonyms(self):
        for text in ("確認送出", "送出", "確認", "同意", "可以", "好", "資料正確"):
            with self.subTest(text=text):
                state = offer().state
                state = advance(state, "確認聯絡客服").state
                state = advance(state, "0912345678 想了解日照導入").state
                result = advance(state, text)
                self.assertTrue(result.complete)
                self.assertIn("完成", result.text)
                self.assertIn("不用再重打", result.text)

    def test_the_direct_ask_is_short_and_still_warm(self):
        """明確要求真人的人，第一屏要短——但短不等於冷。

        2026-09-09：`user_request`／`contact_start` 改成跳過 confirm
        （實測 183 人停在那一問、100% 之後再也沒說話）。
        Codex 審查同時指出原本那段文案資訊負荷過高，所以第一屏縮成兩句。

        **這條測的是「縮短之後沒有變成冷冰冰的路由機器」**：
        要有承接（幫您轉給客服人員）、要說清楚要什麼、要留退路。
        缺的欄位由 `_contact_prompt(missing)` 在下一輪問，不塞進第一屏。
        """
        for reason in ("user_request", "contact_start"):
            with self.subTest(reason=reason):
                result = offer(reason)
                self.assertEqual("contact_bundle", result.state["step"],
                                 "明確要求真人的人不該再停在 confirm")
                self.assertIn("客服人員", result.text, "沒有承接語，像被丟給表單")
                self.assertIn("電話或 Email", result.text)
                self.assertIn("想被協助的事", result.text)
                self.assertIn("取消留言", result.options, "第一屏沒有退路")
                self.assertLessEqual(len(result.text.splitlines()), 3,
                                     f"第一屏超過三行，又回到資訊過載：{result.text}")

    def test_a_reason_that_still_asks_keeps_the_warm_full_prompt(self):
        """反面：其餘 reason 仍走 confirm，那一關的完整文案不可以被順手改掉。

        少了這一條，把 `_contact_prompt()` 的溫度整個拿掉也不會有人發現——
        上一條只看新的短文案。
        """
        proposal = offer("medical_device")
        self.assertEqual("confirm", proposal.state["step"])
        prompt = advance(proposal.state, "確認聯絡客服")
        self.assertIn("小紙條", prompt.text)
        self.assertIn("稱呼", prompt.text)
        self.assertIn("使用場景", prompt.text)

    def test_contact_copy_is_warm_and_care_oriented(self):
        prompt = advance(offer("medical_device").state, "確認聯絡客服")
        for text in USER_REQUEST_OFFER_VARIANTS:
            with self.subTest(text=text):
                self.assertIn("陪您", text)
                self.assertIn("客服小紙條", text)
                self.assertTrue(any(term in text for term in ("小格子", "兩格")), text)
                self.assertIn("電話或 Email", text)
                self.assertIn("想被協助的事", text)
        self.assertIn("小紙條", prompt.text)
        self.assertIn("稱呼", prompt.text)
        self.assertIn("使用場景", prompt.text)
        self.assertIn("想被協助的事", prompt.text)
        pending = advance(prompt.state, "0933726474 規劃")
        self.assertIn("客服接手會比較快", pending.text)
        self.assertIn("小紙條", pending.text)
        self.assertIn("使用場景", pending.text)

    def test_guard_handoff_message_does_not_claim_transfer_before_confirmation(self):
        for reason in ("low_confidence", "high_risk", "user_request", "repeated", "error"):
            with self.subTest(reason=reason):
                text = handoff_message(reason, "zh-TW")
                self.assertNotIn("已為您轉接", text)
                self.assertNotIn("稍後會有同仁", text)
                self.assertTrue(any(term in text for term in ("整理", "客服人員", "聯絡方式", "再問我一次")), text)
        low = handoff_message("low_confidence", "zh-TW")
        self.assertIn("智能客服", low)
        self.assertTrue(any(term in low for term in ("客服人員", "人工客服")), low)

    def test_optional_name_and_use_scene_can_be_added_before_consent(self):
        prompt = advance(offer("user_request").state, "聯絡客服人員")
        pending = advance(prompt.state, "0933726474 想了解報價")
        enriched = advance(pending.state, "我是林小姐，用在日照中心")
        self.assertEqual(enriched.state["step"], "consent")
        self.assertIn("林小姐", enriched.text)
        self.assertIn("日照中心", enriched.text)
        done = advance(enriched.state, "同意並送出")
        self.assertTrue(done.complete)
        summary = contact_summary(done.state)
        self.assertIn("姓名：林小姐", summary)
        self.assertIn("使用場景：日照中心", summary)

    def test_completed_flow_fallback_is_not_cold(self):
        result = advance({"step": "complete"}, "你今天早上吃什麼")
        self.assertEqual(result.state["step"], "idle")
        self.assertIn("留言已經收好", result.text)
        self.assertNotIn("流程已結束", result.text)

    def test_invalid_contact_is_denied(self):
        state = {"step": "contact", "name": "王小姐"}
        for value in ("123", "鞋墊怎麼用", "我想問產品"):
            result = advance(state, value)
            self.assertEqual(result.state["step"], "contact", value)

    def test_valid_email_and_phone_are_allowed(self):
        state = {"step": "contact", "name": "王小姐"}
        for value in ("service@example.com", "0912-345-678"):
            result = advance(state, value)
            self.assertEqual(result.state["step"], "category", value)

    def test_quick_reply_payload_is_line_compatible(self):
        message = _text_message("請選擇", ["繼續問智能客服", "確認聯絡客服"])
        self.assertEqual(message["type"], "text")
        self.assertEqual(len(message["quickReply"]["items"]), 2)
        self.assertEqual(message["quickReply"]["items"][0]["action"]["type"], "message")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
