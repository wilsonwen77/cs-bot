"""登入狀態的記憶體快取必須會過期。

原本快取一旦寫入就永久命中，`session_actor()` 直接回傳、不再查資料庫。
於是停用帳號、撤銷 session、調整品牌授權，全都要等行程重啟才生效——
資料庫那邊明明已經寫好 `revoked_at` / `is_active`，卻永遠不會被讀到。
"""
from __future__ import annotations

import pathlib
import sys
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import admin_auth


def _actor(user_id=7, role="agent", tenants=(21,)):
    return admin_auth.Actor(user_id, "someone", "某人", role, frozenset(tenants))


class SessionCacheTtlTests(unittest.TestCase):
    def setUp(self):
        admin_auth._SESSIONS.clear()

    def tearDown(self):
        admin_auth._SESSIONS.clear()

    def test_a_fresh_session_is_served_from_cache(self):
        token = admin_auth.new_session(_actor())
        self.assertIsNotNone(admin_auth.session_actor(token))

    def test_cache_entry_stops_being_served_after_the_ttl(self):
        token = admin_auth.new_session(_actor())
        later = __import__("time").time() + admin_auth.SESSION_CACHE_SECONDS + 1
        with patch.object(admin_auth.time, "time", return_value=later):
            self.assertIsNone(admin_auth.session_actor(token),
                              "過期後必須回 None，才會回資料庫重驗撤銷狀態")

    def test_expired_entry_is_evicted_not_left_to_pile_up(self):
        token = admin_auth.new_session(_actor())
        later = __import__("time").time() + admin_auth.SESSION_CACHE_SECONDS + 1
        with patch.object(admin_auth.time, "time", return_value=later):
            admin_auth.session_actor(token)
        self.assertNotIn(token, admin_auth._SESSIONS)

    def test_ttl_is_short_enough_that_a_revocation_takes_effect_quickly(self):
        # 撤銷權限後還能用一小時，等於沒有撤銷。
        self.assertLessEqual(admin_auth.SESSION_CACHE_SECONDS, 300)

    def test_revoking_a_user_still_clears_every_one_of_their_tokens(self):
        first = admin_auth.new_session(_actor(user_id=7))
        second = admin_auth.new_session(_actor(user_id=7))
        other = admin_auth.new_session(_actor(user_id=9))
        admin_auth.revoke_user(7)
        self.assertIsNone(admin_auth.session_actor(first))
        self.assertIsNone(admin_auth.session_actor(second))
        self.assertIsNotNone(admin_auth.session_actor(other), "不能誤傷其他人的 session")

    def test_logout_drops_the_session_immediately(self):
        token = admin_auth.new_session(_actor())
        admin_auth.drop_session(token)
        self.assertIsNone(admin_auth.session_actor(token))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
