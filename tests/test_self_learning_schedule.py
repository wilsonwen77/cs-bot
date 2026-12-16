# -*- coding: utf-8 -*-
"""智慧學習排程：一天跑一次、防重存檔、迴圈炸了要活著。

照 app/opening_summary.py / tests/test_opening_summary.py 的形狀：
假 pool、時間注入、狀態檔進 tmp_path。

蓄意違規（2026-09-08 已實測，不是預測）：
  把 app/self_learning.py 的 run_self_learning_once 裡
  `if ran.get(day_key): return None` 整段拿掉，再跑本檔——
  會紅的是**兩條**：`test_same_day_does_not_produce_twice`（行為）
  與 `test_once_still_has_same_day_guard`（AST 錨點），其餘仍綠。

  這裡本來寫「只有一條會紅」，而實測時也真的只紅了一條——**但那是錯的綠**：
  當時的錨點比對的是原始碼字串，被同一個函式的註解餵飽了，刪掉真的那兩行
  它照樣通過。改成 AST 之後它才真的看得見。
  教訓：預測與觀測一致，不代表理由對。
"""
from __future__ import annotations

import ast
import asyncio
import json
import logging
import pathlib
import sys
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import self_learning
from app.service_hours import TAIPEI

TENANT = SimpleNamespace(id=21, slug="uttec", name="UT 尋易", settings={})
FIXED_NOW = datetime(2026, 9, 8, 10, 0, tzinfo=TAIPEI)

# 冷罐頭標記會觸發 cold_canned_reply，假 pool 一筆就能產候選。
_COLD_ASSISTANT = "抓您的語氣，這是標準問法"


class _Pool:
    def __init__(self, rows=None):
        self.rows = rows if rows is not None else [{
            "conversation_id": "c-1",
            "tenant": "uttec",
            "customer_text": "哈囉有人在嗎",
            "assistant_text": _COLD_ASSISTANT,
            "latency_ms": 1200,
            "model_used": "test",
            "top_score": 0.1,
            "conversation_status": "bot",
            "created_at": "2026-09-08T01:00:00+08:00",
            "previous_customer_text": "",
        }]
        self.fetch_calls = 0

    def acquire(self):
        outer = self

        class _Conn:
            async def fetch(self, sql, tenant, limit, hours):
                outer.fetch_calls += 1
                return list(outer.rows)

        class _Ctx:
            async def __aenter__(self):
                return _Conn()

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


def _app(pool=None):
    class _Tenants:
        def all(self):
            return [TENANT]

    return SimpleNamespace(state=SimpleNamespace(
        pool=pool or _Pool(), tenants=_Tenants()))


class RunOnceTests(unittest.IsolatedAsyncioTestCase):
    async def test_once_produces_candidates(self):
        """跑一次會產生候選（假 pool + 真實分析器）。"""
        pool = _Pool()
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = pathlib.Path(tmp_dir)
            state_path = tmp / "state.json"
            report_path = tmp / "report.json"
            report = await self_learning.run_self_learning_once(
                _app(pool), now=FIXED_NOW,
                state_path=state_path, report_path=report_path)
            self.assertIsNotNone(report)
            self.assertGreater(report["total_candidates"], 0)
            self.assertTrue(report_path.exists())
            saved = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertGreater(saved["total_candidates"], 0)
            self.assertEqual(pool.fetch_calls, 1)

    async def test_same_day_does_not_produce_twice(self):
        """同一天跑第二次不會重複產生（防重狀態有效）。

        蓄意違規：拿掉 run_self_learning_once 的 day_key 早退，這一條必須紅。
        """
        pool = _Pool()
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = pathlib.Path(tmp_dir)
            state_path = tmp / "state.json"
            report_path = tmp / "report.json"
            app = _app(pool)
            first = await self_learning.run_self_learning_once(
                app, now=FIXED_NOW,
                state_path=state_path, report_path=report_path)
            second = await self_learning.run_self_learning_once(
                app, now=FIXED_NOW,
                state_path=state_path, report_path=report_path)
            self.assertIsNotNone(first)
            self.assertIsNone(second, "同一天第二次必須跳過，不可再寫報告")
            self.assertEqual(pool.fetch_calls, 1, "防重生效時不該再打資料庫")


class LoopSurvivalTests(unittest.IsolatedAsyncioTestCase):
    async def test_loop_survives_a_crashing_round_and_logs(self):
        """單次失敗時 loop 不會死，而且有 log。"""
        boom = AsyncMock(side_effect=[RuntimeError("db down"), None])
        sleeps = {"n": 0}

        async def fake_sleep(_):
            sleeps["n"] += 1
            if sleeps["n"] >= 2:
                raise asyncio.CancelledError

        with patch.object(self_learning, "run_self_learning_once", new=boom), \
             patch.object(self_learning.asyncio, "sleep",
                          new=AsyncMock(side_effect=fake_sleep)), \
             self.assertLogs(self_learning.logger, level=logging.ERROR) as logged:
            with self.assertRaises(asyncio.CancelledError):
                await self_learning.self_learning_loop(_app())
        self.assertEqual(boom.await_count, 2, "炸一輪之後迴圈要活著再呼叫一次")
        self.assertTrue(
            any("智慧學習背景迴圈失敗" in line for line in logged.output),
            f"失敗必須記 log，實際={logged.output}")


class DedupSourceAnchorTests(unittest.TestCase):
    """原始碼側錨點：防重早退還在，蓄意違規才有東西可拿掉。

    **這一條第一版是比對原始碼字串的，而它永遠是綠的。**2026-09-08 實測：
    把 `run_self_learning_once` 裡真正的那兩行整段刪掉，這一條仍然通過——
    因為同一個函式的註解裡寫著「拿掉下面 `if ran.get(day_key): return None`」，
    那句說明本身就餵飽了兩個 assertIn。**護欄被它自己的說明文件免疫了。**

    所以改成走 AST：找的是真的 `if` 節點與它底下真的 `return None`，
    註解與 docstring 在語法樹裡根本不存在，騙不到它。
    """

    def _dedup_guard_nodes(self):
        tree = ast.parse((ROOT / "app" / "self_learning.py").read_text(encoding="utf-8"))
        func = next((n for n in ast.walk(tree)
                     if isinstance(n, ast.AsyncFunctionDef)
                     and n.name == "run_self_learning_once"), None)
        self.assertIsNotNone(func, "run_self_learning_once 不見了，這條錨點量錯對象了")
        found = []
        for node in ast.walk(func):
            if not isinstance(node, ast.If):
                continue
            test = node.test
            if not (isinstance(test, ast.Call)
                    and isinstance(test.func, ast.Attribute)
                    and test.func.attr == "get"
                    and isinstance(test.func.value, ast.Name)
                    and test.func.value.id == "ran"):
                continue
            if any(isinstance(b, ast.Return)
                   and isinstance(b.value, ast.Constant) and b.value.value is None
                   for b in node.body):
                found.append(node)
        return found

    def test_once_still_has_same_day_guard(self):
        self.assertEqual(
            1, len(self._dedup_guard_nodes()),
            "run_self_learning_once 裡找不到「ran.get(...) 為真就 return None」"
            "這個早退——同日防重沒了，或它被改成別的寫法而這條錨點沒跟上")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
