from __future__ import annotations

import tempfile
import unittest
from io import BytesIO
from pathlib import Path
import sys
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / ".venv" / "Lib" / "site-packages"))
sys.path.insert(0, str(ROOT))
from app.media_store import MediaValidationError, resolve_private_image, save_private_image, validate_image


class MediaManagementTests(unittest.TestCase):
    def test_allow_jpeg_png_webp_and_opaque_name(self):
        samples = []
        for image_format, mime, suffix in (("JPEG", "image/jpeg", ".jpg"),
                                            ("PNG", "image/png", ".png"),
                                            ("WEBP", "image/webp", ".webp")):
            buffer = BytesIO()
            Image.new("RGB", (2, 2), "white").save(buffer, format=image_format)
            samples.append((buffer.getvalue(), mime, suffix))
        with tempfile.TemporaryDirectory() as folder, patch("app.media_store.settings.media_storage_dir", folder):
            for data, mime, suffix in samples:
                key, size = save_private_image(21, data, mime)
                self.assertRegex(key, rf"^21/[0-9a-f]{{32}}\{suffix}$")
                self.assertEqual(size, len(data))
                self.assertEqual(resolve_private_image(21, key).read_bytes(), data)

    def test_deny_type_signature_empty_and_oversize(self):
        cases = [
            (b"GIF89a", "image/gif", "MEDIA_TYPE_DENIED"),
            (b"not-jpeg", "image/jpeg", "MEDIA_SIGNATURE_INVALID"),
            (b"\x89PNG\r\n\x1a\n" + b"x" * 20, "image/png", "MEDIA_SIGNATURE_INVALID"),
            (b"", "image/png", "MEDIA_EMPTY"),
        ]
        for data, mime, code in cases:
            with self.assertRaises(MediaValidationError) as raised:
                validate_image(data, mime)
            self.assertEqual(raised.exception.code, code)
        with patch("app.media_store.settings.media_max_bytes", 4):
            with self.assertRaises(MediaValidationError) as raised:
                validate_image(b"\xff\xd8\xffxx", "image/jpeg")
            self.assertEqual(raised.exception.code, "MEDIA_TOO_LARGE")

    def test_path_traversal_is_blocked(self):
        with tempfile.TemporaryDirectory() as folder, patch("app.media_store.settings.media_storage_dir", folder):
            outside = Path(folder).parent / "outside.jpg"
            outside.write_bytes(b"x")
            try:
                with self.assertRaises(MediaValidationError) as raised:
                    resolve_private_image(21, "../outside.jpg")
                self.assertEqual(raised.exception.code, "MEDIA_TENANT_PATH_DENIED")
            finally:
                outside.unlink(missing_ok=True)

    def test_cross_tenant_storage_key_is_blocked(self):
        with tempfile.TemporaryDirectory() as folder, patch("app.media_store.settings.media_storage_dir", folder):
            buffer = BytesIO(); Image.new("RGB", (1, 1)).save(buffer, format="PNG")
            key, _ = save_private_image(22, buffer.getvalue(), "image/png")
            with self.assertRaises(MediaValidationError) as raised:
                resolve_private_image(21, key)
            self.assertEqual(raised.exception.code, "MEDIA_TENANT_PATH_DENIED")

    def test_pixel_limit_is_a_hard_error(self):
        class HugeImage:
            format = "PNG"; width = 5001; height = 5000
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def verify(self): raise AssertionError("pixel gate must run before decode verify")
        with patch("app.media_store.Image.open", return_value=HugeImage()):
            with self.assertRaises(MediaValidationError) as raised:
                validate_image(b"not-used", "image/png")
        self.assertEqual(raised.exception.code, "MEDIA_PIXELS_TOO_LARGE")

    def test_schema_and_admin_are_tenant_bound(self):
        root = Path(__file__).parents[1]
        schema = (root / "sql/008-media-management.sql").read_text(encoding="utf-8")
        admin = (root / "app/admin.py").read_text(encoding="utf-8")
        self.assertIn("tenant_id", schema)
        self.assertIn("_allowed(actor, row[\"tenant_id\"])", admin)
        self.assertIn("Cache-Control\": \"private, no-store", admin)
        self.assertIn("status IN ('stored','failed')", admin)
        widget = (root / "web/widget.html").read_text(encoding="utf-8")
        self.assertIn("請勿上傳身分證、醫療紀錄等敏感個資", widget)
        main = (root / "app/main.py").read_text(encoding="utf-8")
        self.assertIn("MEDIA_REQUEST_TOO_LARGE", main)
        self.assertIn("MEDIA_LENGTH_REQUIRED", main)
        media = (root / "app/media_store.py").read_text(encoding="utf-8")
        self.assertIn("status='failed' OR (status='received'", media)
        self.assertIn("INTERVAL '2 minutes'", media)
        line = (root / "app/channels/line_channel.py").read_text(encoding="utf-8")
        self.assertIn("LINE_MEDIA_CANCELLED_RETRYABLE", line)
        self.assertIn("asyncio.to_thread", line)


def _raw_image_post(body: bytes, declared: int) -> dict:
    """用真的 ASGI app（含全部 middleware）送原始訊息——不經過會幫忙補 Content-Length 的客戶端。"""
    import asyncio
    from app import main as app_main
    chunks = [body[i:i + 65536] for i in range(0, len(body), 65536)] or [b""]
    state = {"i": 0}

    async def receive():
        i = state["i"]
        state["i"] += 1
        if i < len(chunks):
            return {"type": "http.request", "body": chunks[i], "more_body": i + 1 < len(chunks)}
        return {"type": "http.disconnect"}

    out = {"body": b""}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")

    scope = {"type": "http", "method": "POST", "path": "/api/chat/image",
             "raw_path": b"/api/chat/image", "query_string": b"", "root_path": "",
             "headers": [(b"content-type", b"multipart/form-data; boundary=B"),
                         (b"content-length", str(declared).encode())],
             "client": ("127.0.0.1", 1), "server": ("t", 80), "scheme": "http",
             "http_version": "1.1"}
    asyncio.run(app_main.app(scope, receive, send))
    return out


def _multipart(size: int) -> bytes:
    return (b"--B\r\nContent-Disposition: form-data; name=\"image\"; filename=\"a.png\"\r\n"
            b"Content-Type: image/png\r\n\r\n" + b"x" * size + b"\r\n--B--\r\n")


class LyingContentLengthTests(unittest.TestCase):
    """宣告很小、實際一直送的上傳，要回 413，跟「老實宣告很大」同一個代碼。

    上面那條 `test_schema_and_admin_are_tenant_bound` 只檢查 main.py 裡**有沒有**
    "MEDIA_REQUEST_TOO_LARGE" 這個字——2026-09-10 Codex 異質審查指出、本機重現：
    實際送出去回的是 400「There was an error parsing the body」（例外在 anyio TaskGroup
    裡被包成 ExceptionGroup，FastAPI 解析層認不出來），而那條字串檢查一直是綠的。
    """

    def setUp(self):
        from app.config import settings
        self.limit = settings.media_max_bytes + 65536

    def test_small_declaration_big_body_is_413(self):
        out = _raw_image_post(_multipart(self.limit + 10), declared=100)
        self.assertEqual(413, out["status"], out["body"][:200])
        self.assertIn(b"MEDIA_REQUEST_TOO_LARGE", out["body"])

    def test_same_answer_as_the_honest_big_declaration(self):
        honest = _raw_image_post(b"", declared=self.limit + 1)
        lying = _raw_image_post(_multipart(self.limit + 10), declared=100)
        self.assertEqual((honest["status"], honest["body"]), (lying["status"], lying["body"]))

    def test_a_small_upload_is_not_mistaken_for_a_big_one(self):
        body = _multipart(1024)
        self.assertNotEqual(413, _raw_image_post(body, declared=len(body))["status"])


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
