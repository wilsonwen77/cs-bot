# -*- coding: utf-8 -*-
"""scripts/ 的正式庫防呆：寫入要宣告、唯讀要出聲、沙盒直接過。

六刀計畫之③（Codex 設計、主線落地）。同日事故背景：測試曾靜默寫進
public.tenants 176 次——這道守門把「腳本打正式庫」從無聲預設變成明確宣告。
"""
import os
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.script_db_guard import PROD_OK_ENV, database_name, guard_script_database


PROD = "postgresql://u:p@host:5432/csbot"
SANDBOX = "postgresql://u:p@host:5432/csbot_test"


class DatabaseNameTests(unittest.TestCase):
    def test_extracts_the_database_name(self):
        self.assertEqual(database_name(PROD), "csbot")
        self.assertEqual(database_name(SANDBOX), "csbot_test")

    def test_prod_name_is_reported_not_rewritten(self):
        # 反向語意：這道守門「說實話並攔」，不像 tests/db_guard 那樣代改庫名。
        self.assertEqual(database_name(PROD), "csbot")


class GuardTests(unittest.TestCase):
    def setUp(self):
        os.environ.pop(PROD_OK_ENV, None)

    def test_sandbox_database_passes_silently_for_writers(self):
        guard_script_database(SANDBOX, script="ingest.py", writes=True)

    def test_readonly_script_on_prod_warns_but_proceeds(self):
        # 每日健檢要能無人值守：唯讀＋正式庫＝出聲不擋。
        guard_script_database(PROD, script="daily_health_check.py", writes=False)

    def test_writer_on_prod_without_declaration_is_refused(self):
        with self.assertRaises(SystemExit) as caught:
            guard_script_database(PROD, script="ingest.py", writes=True)
        self.assertIn("拒絕執行", str(caught.exception))
        self.assertIn(PROD_OK_ENV, str(caught.exception),
                      "拒絕訊息要告訴人正路是什麼，不是只說不行")

    def test_writer_on_prod_with_declaration_is_allowed(self):
        with mock.patch.dict(os.environ, {PROD_OK_ENV: "1"}):
            guard_script_database(PROD, script="ingest.py", writes=True)

    def test_declaration_must_be_exactly_one(self):
        # "true"/"yes" 不算數——宣告只有一種寫法，避免「以為宣告了其實沒有」。
        with mock.patch.dict(os.environ, {PROD_OK_ENV: "true"}):
            with self.assertRaises(SystemExit):
                guard_script_database(PROD, script="ingest.py", writes=True)


class EveryDbScriptIsWiredTests(unittest.TestCase):
    """守門要是有腳本沒接上，就等於沒有守門——逐支點名。"""

    WIRED = [
        "warm_cache.py", "ingest.py", "ingest_wordpress.py", "ingest_60b.py",
        "ingest_qa.py", "evaluate.py", "diagnose-recall.py",
        "run_self_learning.py", "learn_slow_phrases.py",
        "daily_health_check.py", "cleanup_stale_presence.py",
    ]

    def test_every_database_script_calls_the_guard(self):
        for name in self.WIRED:
            src = (ROOT / "scripts" / name).read_text(encoding="utf-8")
            self.assertIn("guard_script_database(", src,
                          f"{name} 連資料庫卻沒接守門")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
