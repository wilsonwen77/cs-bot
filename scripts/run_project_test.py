"""Run one explicit project test file with the checked-in virtualenv dependencies."""
from __future__ import annotations

from pathlib import Path
import runpy
import site
import sys

ROOT = Path(__file__).resolve().parents[1]
VENV_SITE = ROOT / ".venv" / "Lib" / "site-packages"

if len(sys.argv) not in (2, 3) or (len(sys.argv) == 3 and sys.argv[2] != "--intentional-violation"):
    raise SystemExit("PROJECT_TEST_PATH_REQUIRED")
target = (ROOT / sys.argv[1]).resolve()
tests_root = (ROOT / "tests").resolve()
if target.parent != tests_root or target.suffix != ".py" or not target.is_file():
    raise SystemExit("PROJECT_TEST_PATH_FORBIDDEN")
if not VENV_SITE.is_dir():
    raise SystemExit("PROJECT_VENV_DEPENDENCY_REQUIRED")

site.addsitedir(str(VENV_SITE))
sys.path.insert(0, str(ROOT))
# 測試檔的 __main__ 區塊會 `import venv_guard` 補上那道「用錯 python 就 97」的
# 拒絕。直接跑 `python tests/x.py` 時 tests/ 自動是 sys.path[0]，但走 runpy
# 進來的時候 sys.path[0] 是 scripts/——不補這一行，那個 import 會在這條路徑上
# 變成 ImportError，等於用一個假失敗換掉一道真防線。
sys.path.insert(0, str(tests_root))
sys.argv = [str(target), *sys.argv[2:]]
runpy.run_path(str(target), run_name="__main__")
