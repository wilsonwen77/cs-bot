from pathlib import Path
import unittest

HTML = (Path(__file__).parents[1] / "web" / "widget.html").read_text(encoding="utf-8")


class WidgetHandoffUITests(unittest.TestCase):
    def test_waiting_messages_and_busy_form_exist(self):
        for text in ("請稍等一下下", "您不用重新說明", "再等一下下", "客服暫時忙線中"):
            self.assertIn(text, HTML)
        self.assertIn("60000", HTML)
        self.assertIn("/api/handoff/contact", HTML)

    def test_contact_form_requires_contact_and_consent(self):
        for name in ("name", "email", "phone", "issue", "preferred_time", "consent"):
            self.assertIn(f'name="{name}"', HTML)
        self.assertIn("Email 或電話擇一", HTML)
        self.assertIn("姓名（選填）", HTML)
        self.assertIn("方便聯絡時間（選填）", HTML)
        self.assertIn("客服小紙條", HTML)
        self.assertIn("不用讓您重講", HTML)
        self.assertIn("安心送出", HTML)
        self.assertNotIn('name="name" required', HTML)

    def test_handoff_offer_has_explicit_confirmation_buttons(self):
        self.assertIn("function showOptions(options)", HTML)
        self.assertIn("確認聯絡客服", HTML)
        self.assertIn("button.textContent = label", HTML)
        self.assertIn("form.requestSubmit()", HTML)
        self.assertIn("showOptions(data.options)", HTML)

    def test_off_hours_does_not_claim_immediate_service(self):
        self.assertIn("現在不在人工服務時間", HTML)
        self.assertIn("目前沒有客服人員在線待命", HTML)
        self.assertIn("agent_online === true", HTML)
        self.assertIn("正在確認客服是否能立即接手", HTML)
        self.assertIn("agent_busy === true", HTML)
        self.assertIn("/api/chat/handoff-status", HTML)
        self.assertIn("客服人員立即服務", HTML)
        self.assertIn("timers.forEach(clearTimeout)", HTML)

    def test_handoff_widget_copy_does_not_regress_to_cold_phrases(self):
        for text in ("已為您轉接真人客服專員", "客服需求還在處理中", "目前尚未建立人工客服工單", "系統忙碌中，請稍後再試"):
            self.assertNotIn(text, HTML)

    def test_api_base_alias_is_defined_for_polling_urls(self):
        self.assertIn("const API_BASE =", HTML)
        self.assertIn("const BASE = API_BASE;", HTML)
        self.assertIn("${BASE}/api/chat/handoff-status", HTML)
        self.assertIn("${BASE}/api/chat/agent-messages", HTML)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
