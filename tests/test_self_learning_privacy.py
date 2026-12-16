import json
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.self_learning import ConversationTurn, analyze_turns, build_provider_payload, redact_for_external_model


class SelfLearningPrivacyTests(unittest.TestCase):
    def test_external_redaction_blocks_contact_url_line_id_and_order_like_numbers(self):
        text = (
            "測試客 0912-345-678 test@example.com "
            "U1234567890abcdef1234567890abcdef "
            "https://demo.example.com/admin 訂單 20260828123456"
        )

        redacted = redact_for_external_model(text)

        self.assertIn("[PHONE]", redacted)
        self.assertIn("[EMAIL]", redacted)
        self.assertIn("[LINE_USER_ID]", redacted)
        self.assertIn("[URL]", redacted)
        self.assertIn("[NUMBER]", redacted)
        self.assertNotIn("0912-345-678", redacted)
        self.assertNotIn("test@example.com", redacted)
        self.assertNotIn("U1234567890abcdef1234567890abcdef", redacted)
        self.assertNotIn("https://demo.example.com/admin", redacted)
        self.assertNotIn("20260828123456", redacted)

    def test_provider_payload_never_contains_raw_pii(self):
        turn = ConversationTurn(
            conversation_id="privacy",
            tenant="uttec",
            customer_text="我的電話是0912345678，Email test@example.com，訂單20260828123456",
            assistant_text="請留下電話或 Email，我們會協助。",
            latency_ms=9000,
        )

        payload = build_provider_payload(analyze_turns([turn]))
        serialized = json.dumps(payload, ensure_ascii=False)

        self.assertNotIn("0912345678", serialized)
        self.assertNotIn("test@example.com", serialized)
        self.assertNotIn("20260828123456", serialized)
        self.assertIn("[PHONE]", serialized)
        self.assertIn("[EMAIL]", serialized)
        self.assertIn("[NUMBER]", serialized)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
