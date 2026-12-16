from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).parents[1]))
from app.admin_auth import Actor, drop_session, hash_password, new_invite_token, new_session, session_actor, token_hash, verify_password


class AdminAuthTests(unittest.TestCase):
    def test_password_is_salted_and_constant_contract_verifies(self):
        encoded_a = hash_password("correct horse battery")
        encoded_b = hash_password("correct horse battery")
        self.assertNotEqual(encoded_a, encoded_b)
        self.assertNotIn("correct horse battery", encoded_a)
        self.assertTrue(verify_password("correct horse battery", encoded_a))
        self.assertFalse(verify_password("wrong password value", encoded_a))

    def test_short_password_is_denied(self):
        with self.assertRaisesRegex(ValueError, "PASSWORD_TOO_SHORT"):
            hash_password("short")

    def test_opaque_session_maps_to_actor_and_can_be_revoked(self):
        actor = Actor(7, "amy", "Amy", "agent", frozenset({21}))
        token = new_session(actor)
        self.assertGreaterEqual(len(token), 40)
        self.assertEqual(session_actor(token), actor)
        drop_session(token)
        self.assertIsNone(session_actor(token))

    def test_invite_token_is_opaque_and_hashable(self):
        token = new_invite_token()
        self.assertGreaterEqual(len(token), 40)
        hashed = token_hash(token)
        self.assertEqual(len(hashed), 64)
        self.assertNotIn(token, hashed)
        self.assertNotEqual(token_hash(new_invite_token()), hashed)

    def test_actor_can_carry_forced_password_change_state(self):
        actor = Actor(8, "new.user", "新同仁", "agent", frozenset({21}), must_change_password=True)
        token = new_session(actor)
        self.assertTrue(session_actor(token).must_change_password)
        drop_session(token)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
