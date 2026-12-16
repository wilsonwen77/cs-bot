"""scripts/mt_run.sh 跑測試檔時，「一條沒跑」不准看起來像綠燈。

2026-09-18 實測：`bash scripts/mt_run.sh tests/test_greetings.py` → exit 0、0 位元組輸出；
那個檔有 5 條測試，但沒有 `if __name__ == "__main__":`，所以 python 只把類別定義完就結束。
全域閘門的 requiredChecks 用 mt_run 跑，這種登記會拿到空的綠。

這裡在一個臨時的假 repo 裡跑**真的** scripts/mt_run.sh（逐位元組複製過去），
python 是一支轉呼叫本 venv 直譯器的小殼（放在 .venv/bin/python，mt_run 的第二個候選位置），
所以不會碰到本 repo 的 tests/，也不會建任何連結。

「有入口的檔行為不變」的對照組是 mt_run 改前的定義本身：用同一個直譯器、同一組環境變數、
同一個工作目錄直接 `python <檔> [args]`，stdout、stderr、exit 三者都要逐位元組相同。
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
MT_RUN = REPO / "scripts" / "mt_run.sh"
BASH = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else "bash"

PASSING_PYTEST = "def test_one_passes():\n    assert 1 + 1 == 2\n"
FAILING_PYTEST = "def test_one_fails():\n    assert 1 + 1 == 3\n"
NO_TESTS = "VALUE = 1\n"
UNITTEST_WITH_ENTRY = (
    "import unittest\n\n\n"
    "class T(unittest.TestCase):\n"
    "    def test_a(self):\n"
    "        print('inside test_a')\n"
    "        self.assertTrue(True)\n\n\n"
    "if __name__ == \"__main__\":\n"
    "    unittest.main()\n"
)
# 「__main__」只出現在註解、docstring 與一般字串裡：沒有真入口。
MAIN_ONLY_IN_TEXT = (
    '"""Run me with: if __name__ == "__main__": unittest.main()"""\n'
    "# if __name__ == \"__main__\":\n"
    "#     unittest.main()\n"
    "NOTE = 'if __name__ == \"__main__\": pass'\n\n\n"
    "def test_still_runs():\n"
    "    assert NOTE\n"
)
REVERSED_ENTRY = (
    "import sys\n\n\n"
    "def test_never_collected_here():\n"
    "    assert False\n\n\n"
    "if \"__main__\" == __name__:\n"
    "    print('custom entry ran')\n"
    "    sys.exit(3)\n"
)
SCRIPT_STYLE_ENTRY = (
    "import sys\n\n\n"
    "def main():\n"
    "    print('script style', sys.argv[1:])\n"
    "    return 4\n\n\n"
    "if __name__ == \"__main__\":\n"
    "    raise SystemExit(main())\n"
)
# tests/test_cache.py、test_offline.py、test_service_hours_admin_live.py、test_smalltalk.py、test_tenant_isolation.py 的形狀：
# 在 pytest 底下跳過自己、直接執行才跑本體。它們走 pytest 會是「1 skipped、exit 0」＝新的空綠。
SKIP_UNDER_PYTEST_SMOKE = (
    "import sys\n"
    "import unittest\n\n"
    "if __name__ != \"__main__\":\n"
    "    raise unittest.SkipTest(\"legacy executable smoke; run directly\")\n\n"
    "print('legacy smoke body ran')\n"
    "sys.exit(6)\n"
)
SYNTAX_ERROR = "def broken(:\n    pass\n"
SCRIPT_WITHOUT_ENTRY = "print('plain script body ran')\n"


@pytest.fixture
def fake_repo(tmp_path: pathlib.Path) -> pathlib.Path:
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "scripts" / "mt_run.sh").write_bytes(MT_RUN.read_bytes())
    shim = root / ".venv" / "bin" / "python"
    shim.parent.mkdir(parents=True)
    interpreter = pathlib.Path(sys.executable).as_posix()
    shim.write_bytes(f'#!/usr/bin/env bash\nexec "{interpreter}" "$@"\n'.encode("utf-8"))
    shim.chmod(0o755)
    return root


def _put(root: pathlib.Path, rel: str, body: str) -> str:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return rel


def _mt_run(root: pathlib.Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run([BASH, str(root / "scripts" / "mt_run.sh"), *args],
                          cwd=root, capture_output=True, timeout=180)


def _plain_python(root: pathlib.Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    """mt_run 改前的定義：exec python <檔> [args]，同一組環境變數與工作目錄。"""
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(root)}
    return subprocess.run([sys.executable, *args], cwd=root, env=env, capture_output=True, timeout=180)


def _text(proc: subprocess.CompletedProcess[bytes]) -> str:
    return (proc.stdout + proc.stderr).decode("utf-8", errors="replace")


class TestEntryLessTestFilesActuallyRun:
    def test_an_entry_less_passing_test_is_run_and_reported(self, fake_repo: pathlib.Path):
        rel = _put(fake_repo, "tests/test_fake_pass.py", PASSING_PYTEST)
        proc = _mt_run(fake_repo, rel)
        assert proc.returncode == 0, _text(proc)
        assert "1 passed" in _text(proc)

    def test_an_entry_less_file_with_no_tests_fails(self, fake_repo: pathlib.Path):
        rel = _put(fake_repo, "tests/test_fake_empty.py", NO_TESTS)
        proc = _mt_run(fake_repo, rel)
        assert proc.returncode != 0, "zero tests collected must not look green"
        assert proc.returncode == 5, _text(proc)

    def test_an_entry_less_failing_test_fails(self, fake_repo: pathlib.Path):
        rel = _put(fake_repo, "tests/test_fake_fail.py", FAILING_PYTEST)
        proc = _mt_run(fake_repo, rel)
        assert proc.returncode != 0
        assert "1 failed" in _text(proc)

    def test_main_in_comments_docstrings_and_strings_is_not_an_entry(self, fake_repo: pathlib.Path):
        rel = _put(fake_repo, "tests/test_fake_text_only.py", MAIN_ONLY_IN_TEXT)
        proc = _mt_run(fake_repo, rel)
        assert proc.returncode == 0, _text(proc)
        assert "1 passed" in _text(proc), "a '__main__' that exists only as text must not count as an entry"

    def test_extra_arguments_reach_pytest(self, fake_repo: pathlib.Path):
        _put(fake_repo, "tests/test_fake_two.py", PASSING_PYTEST + FAILING_PYTEST)
        proc = _mt_run(fake_repo, "tests/test_fake_two.py", "-k", "passes")
        assert proc.returncode == 0, _text(proc)
        assert "1 passed" in _text(proc) and "1 deselected" in _text(proc)


class TestEverythingElseIsByteIdentical:
    @pytest.mark.parametrize("rel, body, args", [
        ("tests/test_fake_unittest_entry.py", UNITTEST_WITH_ENTRY, ()),
        ("tests/test_fake_unittest_entry_args.py", UNITTEST_WITH_ENTRY, ("-v",)),
        ("tests/test_fake_reversed_entry.py", REVERSED_ENTRY, ()),
        ("tests/test_fake_script_entry.py", SCRIPT_STYLE_ENTRY, ("alpha", "beta")),
        ("tests/test_fake_skip_under_pytest_smoke.py", SKIP_UNDER_PYTEST_SMOKE, ()),
        ("tests/test_fake_syntax_error.py", SYNTAX_ERROR, ()),
        ("scripts/fake_tool_without_entry.py", SCRIPT_WITHOUT_ENTRY, ()),
        ("scripts/fake_tool_with_entry.py", SCRIPT_STYLE_ENTRY, ("gamma",)),
    ], ids=["unittest-entry", "unittest-entry-args", "reversed-entry", "script-entry", "skip-under-pytest-smoke",
            "syntax-error", "scripts-without-entry", "scripts-with-entry"])
    def test_same_stdout_stderr_and_exit_as_plain_python(self, fake_repo: pathlib.Path, rel, body, args):
        _put(fake_repo, rel, body)
        new = _mt_run(fake_repo, rel, *args)
        old = _plain_python(fake_repo, rel, *args)
        assert new.returncode == old.returncode, (_text(new), _text(old))
        assert new.stdout == old.stdout
        assert _normalise_timing(new.stderr) == _normalise_timing(old.stderr)

    def test_the_reference_is_not_empty(self, fake_repo: pathlib.Path):
        """對照組自己要有內容；兩邊都空的逐位元組相同什麼都沒證明。"""
        rel = _put(fake_repo, "tests/test_fake_script_entry.py", SCRIPT_STYLE_ENTRY)
        proc = _mt_run(fake_repo, rel, "alpha")
        assert proc.returncode == 4
        assert b"script style ['alpha']" in proc.stdout


class TestExistingRefusalsStillHold:
    @pytest.mark.parametrize("arg, code", [
        ("/abs/tests/test_x.py", 2),
        ("C:/abs/tests/test_x.py", 2),
        ("tests/../tests/test_x.py", 2),
        ("tests/test_does_not_exist.py", 2),
    ], ids=["absolute", "drive", "dotdot", "missing"])
    def test_refused_before_anything_runs(self, fake_repo: pathlib.Path, arg, code):
        assert _mt_run(fake_repo, arg).returncode == code


def _normalise_timing(stderr: bytes) -> bytes:
    """unittest 在 stderr 印「Ran N tests in 0.001s」；只把秒數遮掉，其餘逐位元組比。"""
    import re
    return re.sub(rb"in \d+\.\d+s", b"in <t>s", stderr)
