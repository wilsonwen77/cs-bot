"""M2 品牌端 LINE 自助接線。

客戶原本填得進憑證，卻不知道要把哪個網址貼到 LINE 後台。這組測試守住兩件事：
網址顯示正確且與實際 webhook 路徑一致，以及自檢端點永遠不吐憑證值。
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import admin
from app.tenants import Tenant

SECRET_VALUE = "super-secret-channel-secret"
TOKEN_VALUE = "super-secret-access-token"


class FakeConn:
    def __init__(self, creds):
        self.creds = creds

    async def fetchrow(self, *_args):
        return {"credentials": self.creds}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return self._conn


def _request(creds, *, destination_owner_id=21):
    tenant = Tenant(id=21, slug="uttec", name="尋易")
    tenants = SimpleNamespace(
        all=lambda: [tenant],
        by_line_destination=lambda d: (SimpleNamespace(id=destination_owner_id), {}) if d else None,
    )
    return SimpleNamespace(
        base_url="http://127.0.0.1:8000/",
        app=SimpleNamespace(state=SimpleNamespace(pool=FakePool(FakeConn(creds)), tenants=tenants)),
    )


def _check(creds, **kwargs):
    request = _request(creds, **kwargs)
    with patch.object(admin, "_authed", return_value=True), \
         patch.object(admin, "actor_from_token",
                      return_value=SimpleNamespace(role="admin", tenant_ids={21})), \
         patch.object(admin, "_allowed", return_value=True):
        response = asyncio.run(admin.line_check(21, request, csbot_admin="x"))
    return response, json.loads(response.body.decode("utf-8"))


FULL_CREDS = {"destination": "U123", "channel_secret": SECRET_VALUE, "channel_token": TOKEN_VALUE}


class LineSelfServeTests(unittest.TestCase):
    def test_webhook_url_matches_the_real_route(self):
        source = (ROOT / "app" / "channels" / "line_channel.py").read_text(encoding="utf-8")
        self.assertIn('@router.post("/webhook/line")', source,
                      "實際路徑改了就要同步改 _line_webhook_url，否則客戶會貼到死巷")
        url = admin._line_webhook_url(_request(FULL_CREDS))
        self.assertTrue(url.endswith("/webhook/line"), url)

    def test_check_passes_when_everything_is_configured(self):
        with patch.object(admin.settings, "public_base_url", "https://demo.example.com"):
            response, data = _check(FULL_CREDS)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(all(data["checks"].values()))

    def test_credentials_are_never_echoed_back(self):
        # 這是本模組唯一的實質風險：把憑證印出去。
        with patch.object(admin.settings, "public_base_url", "https://demo.example.com"):
            response, data = _check(FULL_CREDS)
        body = response.body.decode("utf-8")
        self.assertNotIn(SECRET_VALUE, body)
        self.assertNotIn(TOKEN_VALUE, body)
        for value in data["checks"].values():
            self.assertIsInstance(value, bool)

    def test_missing_destination_is_reported_as_not_ok(self):
        # QF-08 要求的蓄意違規證明：拿掉 destination 必須被抓到。
        response, data = _check({"channel_secret": SECRET_VALUE, "channel_token": TOKEN_VALUE})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["destination"])
        self.assertFalse(data["checks"]["destination_resolves_to_this_tenant"])

    def test_destination_pointing_at_another_tenant_is_caught(self):
        # 分流鑰匙填成別人的，訊息會跑到別的品牌——必須擋下。
        with patch.object(admin.settings, "public_base_url", "https://demo.example.com"):
            _, data = _check(FULL_CREDS, destination_owner_id=99)
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["destination_resolves_to_this_tenant"])

    def test_missing_public_base_url_is_flagged_with_a_readable_note(self):
        with patch.object(admin.settings, "public_base_url", ""):
            _, data = _check(FULL_CREDS)
        self.assertFalse(data["checks"]["public_base_url_configured"])
        self.assertIn("PUBLIC_BASE_URL", data["note"])

    def test_unauthenticated_request_is_rejected(self):
        with patch.object(admin, "_authed", return_value=False):
            response = asyncio.run(admin.line_check(21, _request(FULL_CREDS), csbot_admin=None))
        self.assertEqual(response.status_code, 401)

    def test_status_lights_report_state_without_values(self):
        lights = admin._line_status_lights(FULL_CREDS)
        self.assertIn("已設定", lights)
        self.assertNotIn(SECRET_VALUE, lights)
        self.assertNotIn(TOKEN_VALUE, lights)
        empty = admin._line_status_lights({})
        self.assertIn("尚未設定", empty)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
