"""測試檔不准自己換直譯器：`os.execv` 在 Windows 上會把退出碼變成謊話。

## 這條測試在擋什麼

2026-09-06 之前，這個 repo 六十幾個測試檔開頭都有一段「好意」：

    VENV_PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
    if VENV_PYTHON.exists() and ...:
        os.execv(str(VENV_PYTHON), [str(VENV_PYTHON), *sys.argv])

寫的人以為那是「幫你換到 .venv 再跑」。但 Windows 沒有真正的 exec：
`os.execv` 走 CRT 的 `_execv`，**父行程立刻以退出碼 0 結束**，新行程
另外活著、跟呼叫端的管線完全脫鉤。於是呼叫端拿到的是「還沒發生的那次
執行」的 0，子行程跑了幾條、有沒有紅，沒有任何人看得到。

實測長這樣（見 commit af2a718 與 tests/venv_guard.py 的說明）：

    python -m pytest tests/test_customer_card_qwen.py
    → stdout 完全是空的，退出碼 0

**用錯 python 跑測試，跟全綠長得一模一樣。** 當天有三個這樣的空 exit 0
被當成「通過」寫進回報。

現在正確的做法是 `tests/venv_guard.py`：直譯器不對就當場以 97 中止並印出
中文訊息，由 `tests/conftest.py` 在匯入階段呼叫。**拒絕，不是偷偷換掉。**

## 為什麼還需要這一條

那段 execv 已經走不到了（conftest 一定比測試模組早載入），但「走不到的
防線」比沒有防線更糟——它看起來像有在保護，實際上什麼都不擋，而且會被
複製：2026-09-06 當天新建的 `test_inflight_shutdown.py` 就又帶了一份。
`scripts/verify.sh` 的註解早就罵過同一種東西（失效的 `--ignore`）。

所以這裡不是清潔癖，是防複製：下一個人開新測試檔時多半是複製一支現有的
檔案開頭，只要樹裡還留著一份，它就會一直繁殖。

## 為什麼走 AST，不比對原始碼字串

因為這一份檔案本身就是反例：上面的 docstring 裡出現了四次 `os.execv`。
`assertNotIn("os.execv", source)` 這種寫法會被註解與 docstring 騙成
永遠紅或永遠綠——這個 repo 的記憶裡「比對原始碼字串的護欄不可靠」是
一天內咬過兩個人的教訓。AST 只看真正的 `ast.Call`，文字裡怎麼寫都無所謂，
而 `_the_detector_ignores_prose` 那一條就是拿這件事當斷言在證。
"""
import ast
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TESTS_DIR = ROOT / "tests"

# exec 家族全收。舊那段用的是 execv，但 execve / execvp / execl… 有同一個
# 病：在 Windows 上一律不取代行程。只擋一個拼法等於留著五個後門。
EXEC_FUNCTIONS = frozenset({
    "execl", "execle", "execlp", "execlpe",
    "execv", "execve", "execvp", "execvpe",
})


def _os_aliases(tree: ast.AST) -> set[str]:
    """這份原始碼裡，哪些名字其實是 os 模組。

    多半是 `import os`，但 `import os as _os` 也要認得——不然改個別名就
    繞過去了，而繞過去的那一刀不會有人發現，因為它長得跟合法程式一樣。
    """
    aliases = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "os":
                    aliases.add(alias.asname or "os")
    return aliases


def _bare_exec_names(tree: ast.AST) -> set[str]:
    """`from os import execv` 之後，`execv(...)` 是裸名字呼叫，沒有 `os.` 可看。"""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                if alias.name in EXEC_FUNCTIONS:
                    names.add(alias.asname or alias.name)
    return names


def find_reexec_calls(source: str) -> list[tuple[int, str]]:
    """回傳 [(行號, 被呼叫的東西)]；找的是真的 ast.Call，不是文字。

    這個函式故意獨立出來、吃字串而不吃路徑：底下的正反面測試才餵得進
    合成的原始碼，證明它「該抓的抓得到、該放的不會誤殺」。
    """
    tree = ast.parse(source)
    aliases = _os_aliases(tree)
    bare = _bare_exec_names(tree)
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in EXEC_FUNCTIONS \
                and isinstance(func.value, ast.Name) and func.value.id in aliases:
            hits.append((node.lineno, f"{func.value.id}.{func.attr}"))
        elif isinstance(func, ast.Name) and func.id in bare:
            hits.append((node.lineno, func.id))
    return sorted(hits)


WHY = """
tests/ 底下有測試檔在呼叫 os.exec* 換直譯器。這在 Windows 上是會說謊的：

  os.execv 不會取代行程。父行程**立刻以退出碼 0 結束**，新行程跟呼叫端的
  管線脫鉤，於是「用錯 python 跑測試」看起來會跟「全部通過」一模一樣
  （stdout 全空、exit 0）。2026-09-06 有三個這樣的空 0 被當成通過回報過。

看到這條紅燈時，正確的動作不是把這條測試改綠，是把那段 re-exec 刪掉：

  1. 刪掉 `VENV_PYTHON = ...` 與那個 `if ...: os.execv(...)` 區塊，
     保留 `ROOT = ...` 與 `sys.path.insert(0, str(ROOT))`（那兩行有用）。
  2. 如果該檔沒別的地方用到 os，順手刪掉 `import os`。
  3. 不必自己補防線：tests/conftest.py 已經在匯入階段呼叫
     tests/venv_guard.py，用錯直譯器會當場以退出碼 97 中止並說明原因。

換句話說——換直譯器這件事已經有人做了，而且是用「拒絕」而不是「偷偷換」
的方式做的。測試檔自己再做一次，只會把那個退出碼重新變成謊話。
""".strip()


class TestsMustNotReExecThemselves(unittest.TestCase):

    def test_no_test_file_calls_os_exec(self):
        """整個 tests/ 樹掃一遍。這是 deny 面，也是這一檔存在的理由。"""
        offenders = []
        for path in sorted(TESTS_DIR.rglob("*.py")):
            source = path.read_bytes().decode("utf-8")
            for lineno, called in find_reexec_calls(source):
                offenders.append(f"  {path.relative_to(ROOT).as_posix()}:{lineno}  {called}(…)")
        self.assertEqual(
            [], offenders,
            "\n" + WHY + "\n\n找到這些呼叫：\n" + "\n".join(offenders))


class DetectorItself(unittest.TestCase):
    """上面那條掃描器要是壞了，它會安靜地永遠綠。所以這裡先證它會動。"""

    def test_the_detector_catches_the_shape_that_actually_shipped(self):
        """正面控制：餵當初真的存在過的那段程式碼，必須抓得到。"""
        source = (
            "import os\n"
            "import pathlib\n"
            "import sys\n"
            "ROOT = pathlib.Path(__file__).resolve().parents[1]\n"
            "VENV_PYTHON = ROOT / '.venv' / 'Scripts' / 'python.exe'\n"
            "if VENV_PYTHON.exists() and pathlib.Path(sys.executable).resolve() "
            "!= VENV_PYTHON.resolve():\n"
            "    os.execv(str(VENV_PYTHON), [str(VENV_PYTHON), *sys.argv])\n"
        )
        self.assertEqual([(7, "os.execv")], find_reexec_calls(source))

    def test_the_detector_ignores_prose(self):
        """反面控制，也是本檔最重要的一條：註解與 docstring 不算數。

        這個 repo 剛拆掉一批「比對原始碼字串」的假護欄——那種寫法會被
        文字騙成永遠紅（像這一份檔案自己的 docstring）或永遠綠。
        下面這段原始碼四處提到 os.execv，卻一次都沒有真的呼叫它。
        """
        source = (
            '"""這一檔曾經有 os.execv(str(VENV_PYTHON), ...) 那段換直譯器的程式。"""\n'
            "import os\n"
            "# 舊版寫的是 os.execv，2026-09-06 拿掉了，理由見 venv_guard。\n"
            "MESSAGE = 'os.execv 在 Windows 上不會取代行程'\n"
            "print(MESSAGE, os.getpid())\n"
        )
        self.assertEqual([], find_reexec_calls(source))

    def test_an_alias_does_not_get_a_free_pass(self):
        """`import os as _os` 與 `from os import execv` 是同一個病的兩種拼法。"""
        aliased = "import os as _os\n_os.execve('/bin/sh', [], {})\n"
        self.assertEqual([(2, "_os.execve")], find_reexec_calls(aliased))
        imported = "from os import execvp\nexecvp('python', ['python'])\n"
        self.assertEqual([(2, "execvp")], find_reexec_calls(imported))

    def test_a_local_function_named_execv_is_not_the_os_one(self):
        """不能一看到 execv 三個字就紅：自己定義的同名函式與 os 無關。

        這一條防的是「防線太緊」那一面。條件寫成只比對名字的話它會立刻紅，
        而一條會誤殺的護欄，下一個人的處理方式通常是把它整條停用。
        """
        source = "def execv(target):\n    return target\nexecv('noop')\n"
        self.assertEqual([], find_reexec_calls(source))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
