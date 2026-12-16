# -*- coding: utf-8 -*-
"""scripts/codex_receipt.py：Codex 結論落收據。守的是：抽最後一段、沒「總評」不落、檔名不能帶路徑逃出 reviews、同名不覆蓋（原子建檔）。"""
from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from scripts import codex_receipt as cr  # noqa: E402

OUT = "exec\nsomething\ncodex\n舊結論\n總評：退修\ntokens used\n12\ncodex\n最後結論\nhook: Stop\n總評：通過\ntokens used\n34\n"


class CodexReceiptTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(self._tmp.name)
        self.reviews = base / "reviews"; self.reviews.mkdir()
        self.out = base / "codex-x.out"; self.out.write_text(OUT, encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_takes_the_last_block_and_drops_hook_noise(self):
        dst = cr.write_receipt(self.out, "r1.md", "題", reviews=self.reviews)
        text = dst.read_text(encoding="utf-8")
        self.assertIn("最後結論", text); self.assertIn("總評：通過", text)
        self.assertNotIn("舊結論", text); self.assertNotIn("hook: Stop", text)

    def test_refuses_an_incomplete_verdict(self):
        self.out.write_text("codex\n只有一半\n", encoding="utf-8")
        with self.assertRaises(SystemExit):
            cr.write_receipt(self.out, "r1.md", "題", reviews=self.reviews)

    def test_refuses_paths_that_escape_reviews(self):
        for bad in ("../r1.md", "sub/r1.md", "..\\r1.md", "r1.txt", ".hidden.md"):
            with self.assertRaises(SystemExit, msg=bad):
                cr.write_receipt(self.out, bad, "題", reviews=self.reviews)
        self.assertEqual([], list(self.reviews.iterdir()))

    def test_never_overwrites_an_existing_receipt(self):
        cr.write_receipt(self.out, "r1.md", "題", reviews=self.reviews)
        before = (self.reviews / "r1.md").read_text(encoding="utf-8")
        with self.assertRaises(SystemExit):
            cr.write_receipt(self.out, "r1.md", "另一題", reviews=self.reviews)
        self.assertEqual(before, (self.reviews / "r1.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
