"""Meta 家族共用輔助：握手、簽章驗證、Messenger 收訊解析。"""
from __future__ import annotations

import hashlib
import hmac
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.channels._meta_common import (extract_messenger_messages, verify_handshake,  # noqa: E402
                                       verify_signature)


class HandshakeTests(unittest.TestCase):
    def test_correct_token_returns_challenge(self):
        self.assertEqual(verify_handshake("subscribe", "vt", "CHAL", "vt"), "CHAL")

    def test_wrong_token_returns_none(self):
        self.assertIsNone(verify_handshake("subscribe", "bad", "CHAL", "vt"))

    def test_wrong_mode_returns_none(self):
        self.assertIsNone(verify_handshake("unsubscribe", "vt", "CHAL", "vt"))

    def test_empty_expected_returns_none(self):
        self.assertIsNone(verify_handshake("subscribe", "", "CHAL", ""), "未設 verify token 不可放行")


class SignatureTests(unittest.TestCase):
    def test_valid_signature_passes(self):
        body = b'{"x":1}'
        sig = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
        self.assertTrue(verify_signature("secret", body, sig))

    def test_bad_signature_fails(self):
        self.assertFalse(verify_signature("secret", b'{"x":1}', "sha256=deadbeef"))

    def test_missing_header_fails_when_secret_set(self):
        self.assertFalse(verify_signature("secret", b"{}", None))

    def test_no_secret_dev_passthrough(self):
        """⚠️ 未設 app_secret＝開發放行（記 log）。正式站要設；這行證明沒設時不是靜默擋死。"""
        self.assertTrue(verify_signature("", b"{}", None))


class ExtractMessengerTests(unittest.TestCase):
    def test_extract_text(self):
        data = {"entry": [{"messaging": [{"sender": {"id": "u1"}, "message": {"text": "哈囉"}}]}]}
        self.assertEqual(extract_messenger_messages(data), [("u1", "哈囉")])

    def test_echo_skipped(self):
        data = {"entry": [{"messaging": [{"sender": {"id": "p"}, "message": {"text": "x", "is_echo": True}}]}]}
        self.assertEqual(extract_messenger_messages(data), [], "自己送出的回聲不算進站")

    def test_non_text_skipped(self):
        data = {"entry": [{"messaging": [{"sender": {"id": "u1"}, "message": {"attachments": [{}]}}]}]}
        self.assertEqual(extract_messenger_messages(data), [])


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
