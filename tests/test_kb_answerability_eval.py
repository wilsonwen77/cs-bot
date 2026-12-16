"""守門：知識庫回答力評測腳本可用、題庫格式正確（切片1 交付的最小保證）。

不連 DB / 不呼叫服務——只驗證腳本能載入、題庫可解析、--self-check 通過。
實際評測是運維動作（需 embed/rerank 服務），不在單元測試內跑。
"""
from __future__ import annotations

import csv
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "eval_kb_baseline.py"
QUESTIONS = ROOT / "scripts" / "eval" / "kb_baseline_questions.csv"


def test_script_and_questions_exist():
    assert SCRIPT.exists(), "評測腳本不見了"
    assert QUESTIONS.exists(), "題庫不見了"


def test_script_forces_utf8_stdout():
    # 報告含中文；少了這段，Windows cp950 主控台 print 會崩（exit 120）。
    src = SCRIPT.read_text(encoding="utf-8")
    assert "reconfigure(encoding=\"utf-8\")" in src, "評測腳本必須自設 stdout utf-8"


def test_questions_have_valid_shape():
    with open(QUESTIONS, encoding="utf-8-sig") as f:
        entries = list(csv.DictReader(f))
    assert entries, "題庫是空的"
    for e in entries:
        assert e.get("tenant_id", "").strip().isdigit(), f"tenant_id 非數字：{e}"
        assert e.get("question", "").strip(), f"question 空白：{e}"
    tenants = {int(e["tenant_id"]) for e in entries}
    assert 21 in tenants and 2 in tenants, "題庫應含 UTTEC(21) 與 fit-notes(2)"


def test_self_check_runs():
    # 子進程強制 utf-8：self-check 會印中文，Windows 下子進程預設非 utf-8 會讓
    # stdout 收集崩潰（stdout 變 None）。pytest 從 cp950 起子進程時就是這樣踩到。
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    out = subprocess.run(
        [sys.executable, str(SCRIPT), "--self-check"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=60, env=env)
    assert out.returncode == 0, f"self-check 失敗：{out.stderr}"
    assert "self-check OK" in (out.stdout or "")
