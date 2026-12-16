"""用系統 python 跑這個 repo 的測試，必須是吵的紅，不能是安靜的 0。

## 兩條啟動路徑，兩個洞

第一個洞（2026-09-06 修掉）：走 pytest。六十幾個測試檔開頭那段 `os.execv`
被當成「幫你換到 .venv 再跑」——寫的人以為換過去之後的輸出與退出碼會接回
呼叫端。實際上 Windows 沒有 exec，呼叫端拿到的是父行程無條件的 0，
子行程的一切都在管線外面。現在由 `tests/conftest.py` 在匯入階段拒絕。

第二個洞（2026-09-07 修掉，就是這一檔多出來的那幾條）：不走 pytest。

    系統python tests/test_brand_voice.py
    → Ran 15 tests in 0.476s / OK / EXIT=0

直接執行不會載入 `conftest.py`，`venv_guard` 從頭到尾沒機會執行。
這個版本比第一個洞更難懷疑：它不是空的，它印了完整的測試報告，還說 OK。
補法是每支測試檔的 `if __name__ == "__main__":` 第一行就呼叫同一支拒絕
（`EveryExecutableTestFileIsGuarded` 用 AST 掃全樹，確保沒有漏網的檔案）。

## 為什麼這裡一定要真的開子行程

因為這個 bug 的成因就是「有人以為自己知道 pytest 會印什麼」。手寫的假輸出
或比對原始碼字串，證的都是「我以為它會怎樣」，剛好就是當初出錯的那一步。
所以這裡花掉幾秒去真的 spawn：唯一要問的是**呼叫端到底拿到什麼**。

## 這一檔的 deny 面在哪

`test_system_python_is_not_a_quiet_zero`（pytest 路徑）與
`test_running_a_test_file_directly_is_refused`（直接執行路徑）是兩根主樑。
它們會失敗的三種樣子剛好是三種病：
  - 退出碼 0     → 又回到「用錯 python 看起來像全綠」
  - 輸出是空的   → 有人擋了，但沒告訴任何人為什麼
  - 沒有 MARKER  → 擋下來的是別的原因（缺套件、collect error），
                   那代表這條測試在為別的理由變綠，等於什麼都沒證明
"""
import ast
import locale
import os
import pathlib
import subprocess
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import venv_guard  # noqa: E402

TESTS_DIR = ROOT / "tests"

# 走 pytest 那條路徑的靶。挑它只因為它便宜：整輪在防線正常時 1.5 秒就結束。
#
# 這裡曾經寫著「刻意挑一支還留著舊 os.execv 區塊的測試檔，這樣通過就同時
# 證明了攔截跑在測試模組匯入之前」。execv 全樹掃掉之後那句話變成假話——
# 測試還是綠的，但它不再證明那件事了，因為已經沒有 execv 可以被搶先。
# 順序那件事本身仍然值得證，所以搬到 RefusalBeatsModuleImport：
# 那裡用一支現做的、模組層就會爆炸的探針當靶，靶沒了就自己造一個。
PYTEST_TARGET = TESTS_DIR / "test_short_links.py"

# 直接執行那條路徑的靶。挑最輕的一支：這一條要跑兩次（拒絕面與放行面），
# 而放行面是真的把它整份跑完（3 條、0.6 秒）。
DIRECT_TARGET = TESTS_DIR / "test_agent_presence.py"

# 子行程的時間上限。防線正常時這一輪只要 1.5 秒；防線壞掉時卻會很久——
# 2026-09-06 的 M2 突變實測到 101 秒：舊的 execv 生出來的孤兒行程繼承了
# capture 的管道，subprocess.run 要等它把整套資料庫測試跑完才收得到 EOF。
# 掛住的測試比紅掉的測試更難處理，所以給它一個明確的上限。
TIMEOUT_SECONDS = 180


def _system_python() -> pathlib.Path | None:
    """找出「不是這個 venv」的那一支直譯器。

    用 sys.base_prefix 而不是 PATH 上的 python：venv 啟動與否會讓 PATH
    指向不同的東西，而 base_prefix 一定是這個 venv 建出來的母體，
    在任何啟動方式下都指向同一支系統直譯器。
    """
    base = pathlib.Path(sys.base_prefix)
    for candidate in (base / "python.exe", base / "bin" / "python3", base / "bin" / "python"):
        if candidate.exists():
            return candidate
    return None


def _decode(raw: bytes) -> str:
    """子行程的 stderr 用的是那台終端機的編碼，不一定是 UTF-8（這台是 gbk）。

    兩種都試，是為了讓這條測試紅掉時附上的實際輸出讀得懂。
    斷言本身只看訊息裡 ASCII 的部分（MARKER 與兩條路徑），
    所以就算兩種都猜錯，判斷結果也不會跟著錯。
    """
    for encoding in ("utf-8", locale.getpreferredencoding(False)):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def _spawn(command, env=None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, cwd=str(ROOT), capture_output=True,
                              timeout=TIMEOUT_SECONDS, env=env)
    except subprocess.TimeoutExpired as expired:
        raise AssertionError(
            f"子行程 {TIMEOUT_SECONDS} 秒還沒結束：{' '.join(command)}\n"
            "超時不是慢，是這一輪什麼都沒證明——照這個 repo 的規矩算失敗。"
        ) from expired


def _run(command) -> tuple[int, str]:
    """跑一個子行程，缺套件時借 venv 的 site-packages 再跑一次。

    第二次嘗試是為了不把這些測試綁死在「這台機器的系統 python 剛好裝了
    pytest / httpx / fastapi」上：借 site-packages 讓它匯入得到那些套件，
    但 sys.prefix 仍然是系統的——被測的那個條件一個字都沒有變鬆。
    """
    result = _spawn(command)
    output = _decode(result.stdout + result.stderr)
    if "No module named" in output and venv_guard.MARKER not in output:
        env = dict(os.environ, PYTHONPATH=str(ROOT / ".venv" / "Lib" / "site-packages"))
        result = _spawn(command, env=env)
        output = _decode(result.stdout + result.stderr)
    return result.returncode, output


def _run_pytest_with(python: pathlib.Path, target: pathlib.Path) -> tuple[int, str]:
    return _run([str(python), "-m", "pytest", str(target), "-q", "-p", "no:cacheprovider"])


def _run_directly_with(python: pathlib.Path, target: pathlib.Path) -> tuple[int, str]:
    """`python tests/test_x.py`——就是文件教了好幾年、而且沒有 conftest 的那條路。"""
    return _run([str(python), str(target)])


def _tail(output: str, lines: int = 20) -> str:
    """附在失敗訊息裡的實際輸出只留最後幾行。

    M2 突變那次，孤兒行程把整套資料庫測試的輸出灌進同一個管道，
    一條斷言的訊息長到四千多行——重點被自己的證據淹掉了。
    """
    kept = output.strip().splitlines()
    if len(kept) <= lines:
        return output.strip()
    return f"…（前 {len(kept) - lines} 行略）\n" + "\n".join(kept[-lines:])


def _require_system_python(case: unittest.TestCase) -> pathlib.Path:
    python = _system_python()
    if python is None:
        case.fail(
            f"在 {sys.base_prefix} 底下找不到系統直譯器，這條測試就證不了任何事。"
            "這裡不 skip：skip 的退出碼是 0，而『安靜的 0』正是本檔要擋的東西。")
    return python


class SystemPythonMustBeLoud(unittest.TestCase):
    """真的開子行程，問呼叫端拿到什麼。"""

    def test_system_python_is_not_a_quiet_zero(self):
        """路徑一：走 pytest。"""
        python = _require_system_python(self)

        code, output = _run_pytest_with(python, PYTEST_TARGET)

        self.assertNotEqual(
            0, code,
            f"用 {python} 跑 {PYTEST_TARGET.name} 拿到退出碼 0——"
            "這就是 2026-09-06 騙過三次的那個樣子：什麼都沒跑，看起來卻像全綠。\n"
            f"實際輸出（末段）：\n{_tail(output)}")
        self.assertTrue(
            output.strip(),
            f"退出碼是 {code}，但一個字都沒印。擋下來卻不說為什麼，"
            "下一個人只會以為是環境壞了。")
        self.assertIn(
            "WRONG-PYTHON", output,
            "非零了，但輸出裡沒有 WRONG-PYTHON——代表這一輪是為了別的理由紅的"
            f"（缺套件、collect error…），那這條測試就是在空轉。\n實際輸出（末段）：\n{_tail(output)}")
        self.assertEqual(
            venv_guard.EXIT_CODE, code,
            f"退出碼應該是專用的 {venv_guard.EXIT_CODE}，才分得出「沒開始跑」"
            f"與 pytest 自己的 0~5；實際拿到 {code}。")

    def test_running_a_test_file_directly_is_refused(self):
        """路徑二：`python tests/test_x.py`，不經過 pytest、也就不經過 conftest。

        2026-09-07 實測，補這道拒絕之前這條指令會印出完整的
        `Ran N tests / OK` 再回 0。前一個洞是「空的 0」，這個洞是
        「看起來完全正常的 0」——同一種謊，但更難被懷疑。
        """
        python = _require_system_python(self)

        code, output = _run_directly_with(python, DIRECT_TARGET)

        self.assertIn(
            "WRONG-PYTHON", output,
            f"用 {python} 直接跑 {DIRECT_TARGET.name}，輸出裡沒有 WRONG-PYTHON。\n"
            "如果下面看得到 `Ran N tests` 跟 `OK`，那就是那個洞又開回來了：\n"
            f"{_tail(output)}")
        self.assertEqual(
            venv_guard.EXIT_CODE, code,
            f"直接執行的拒絕要回專用的 {venv_guard.EXIT_CODE}，實際拿到 {code}。\n"
            f"{_tail(output)}")

    def test_the_right_interpreter_still_runs_the_file_directly(self):
        """防線太緊的那一面：用對的 python 直接跑，必須真的跑完。

        少了這一條，把拒絕寫成「無條件中止」也會全綠——那是把測試檔全部
        關掉，不是把防線裝上去。所以這裡不只看退出碼 0，還要看到
        「真的跑了幾條」的字樣：空的 0 正是本檔要擋的東西。
        """
        code, output = _run_directly_with(pathlib.Path(sys.executable), DIRECT_TARGET)
        self.assertEqual(0, code, f"用 .venv 的 python 直接跑反而失敗了：\n{_tail(output)}")
        self.assertIn("Ran ", output, f"退出碼 0，但沒看到跑了幾條：\n{_tail(output)}")
        self.assertIn("OK", output, f"跑了但沒 OK：\n{_tail(output)}")

    def test_the_refusal_says_which_interpreter_to_use(self):
        """紅字要能讓人一步走出去，不然下一個人只會去把防線關掉。"""
        python = _system_python()
        if python is None:
            self.skipTest("上一條已經把找不到系統直譯器當成失敗處理，這裡不重複紅。")
        _code, output = _run_pytest_with(python, PYTEST_TARGET)
        wanted = venv_guard.venv_python()
        self.assertIsNotNone(wanted, "這個 repo 一定有 .venv，沒有的話上面的測試前提就不成立。")
        self.assertIn(str(wanted), output, f"訊息裡沒有寫出該用哪一支：\n{_tail(output)}")
        self.assertIn("scripts/verify.sh", output, f"訊息裡沒有給單一驗證入口：\n{_tail(output)}")


# 模組層就會爆炸的探針。拒絕若沒有搶在測試模組匯入之前，看到的會是這行字
# 而不是 WRONG-PYTHON。字串刻意不含底線與括號，才不會被 test_guard_quality
# 的「像程式碼的針」規則誤判成在拿字串比對原始碼。
PROBE_MARKER = "PROBE-MODULE-WAS-IMPORTED"
PROBE_SOURCE = f"raise RuntimeError({PROBE_MARKER!r})\n"


class RefusalBeatsModuleImport(unittest.TestCase):
    """拒絕必須跑在測試模組被匯入之前——這是 conftest 匯入階段那個位置的理由。

    原本這件事是靠「挑一支還留著 os.execv 的測試檔當靶」來證的：execv 沒被
    執行，就代表拒絕搶先了。execv 全樹掃掉之後那個靶消失了，而那條測試
    仍然是綠的——**行為還對，但證明力沒了**。所以這裡自己造一個靶：
    一支模組層第一行就 raise 的探針檔。

    檔名不是 test_*.py，所以正常收集不會撿到它；明確指定路徑時 pytest 仍會
    把它當 initpath 收進來（下面的正面控制就是在證這件事）。
    """

    def setUp(self):
        # 檔名帶 pid：全套是 -n 4 併行跑的，兩個 worker 同時進來也不會互相蓋掉。
        self.probe = TESTS_DIR / f"_venv_guard_ordering_probe_{os.getpid()}.py"
        self.probe.write_text(PROBE_SOURCE, encoding="utf-8")

    def tearDown(self):
        self.probe.unlink(missing_ok=True)

    def test_the_refusal_lands_before_the_probe_can_explode(self):
        """正面控制與 deny 面綁在同一條，拆不開。

        正面控制（用對的 python）證明這支探針是真的會爆的——少了它，探針
        若因為沒被收集而安靜地什麼都不做，下面那半條會空虛地全綠：
        「空狀態跟壞掉長得一樣」在這個 repo 已經咬過人。
        """
        control_code, control_output = _run_pytest_with(
            pathlib.Path(sys.executable), self.probe)
        self.assertIn(
            PROBE_MARKER, control_output,
            "用 .venv 的 python 跑探針，卻沒看到它爆炸——那代表 pytest 根本沒有\n"
            "匯入這個檔（收集規則變了？），於是下面的 deny 面會因為「什麼都沒發生」\n"
            f"而假綠。實際輸出（末段）：\n{_tail(control_output)}")
        self.assertNotEqual(0, control_code, "探針爆了卻回 0，那退出碼本身就有問題。")

        python = _require_system_python(self)
        code, output = _run_pytest_with(python, self.probe)

        self.assertIn(
            "WRONG-PYTHON", output,
            f"用系統 python 跑探針，沒看到 WRONG-PYTHON：\n{_tail(output)}")
        # 這裡的 assertNotIn 比對的是子行程的輸出，不是原始碼文字——
        # test_guard_quality 擋的是後者（會被註解騙），前者是行為證據。
        self.assertNotIn(
            PROBE_MARKER, output,
            "拒絕發生了，但探針也炸了——代表測試模組已經被匯入過一次，\n"
            "拒絕跑在它後面。conftest 匯入階段那個位置就是為了避免這件事，\n"
            f"搬到 pytest_configure 或 fixture 都會讓這條紅。實際輸出：\n{_tail(output)}")
        self.assertEqual(venv_guard.EXIT_CODE, code, f"退出碼不是 97：\n{_tail(output)}")


GUARD_FUNCTION = "refuse_foreign_interpreter"


def _calls_the_guard(node: ast.AST) -> bool:
    """這個節點是不是在呼叫那道拒絕（`venv_guard.refuse...` 或裸名字都算）。"""
    for inner in ast.walk(node):
        if not isinstance(inner, ast.Call):
            continue
        func = inner.func
        if isinstance(func, ast.Attribute) and func.attr == GUARD_FUNCTION:
            return True
        if isinstance(func, ast.Name) and func.id == GUARD_FUNCTION:
            return True
    return False


def _module_level_if(tree: ast.Module, wanted: str) -> ast.If | None:
    for node in tree.body:
        if isinstance(node, ast.If):
            try:
                if ast.unparse(node.test) == wanted:
                    return node
            except Exception:  # pragma: no cover - unparse 失敗就當作不是
                continue
    return None


def guard_verdict(source: str) -> str:
    """一支測試檔在「被直接執行」這條路上的狀態。

    回 "ok" / "not-executable" / 一段中文理由。走 AST 而不是搜字串：
    這一檔自己的 docstring 就寫滿了 refuse_foreign_interpreter，
    文字比對會被自己的說明騙成永遠綠。
    """
    tree = ast.parse(source)

    main_block = _module_level_if(tree, "__name__ == '__main__'")
    if main_block is not None:
        for stmt in main_block.body:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                continue  # 只有把 venv_guard 拿進來這件事可以排在拒絕前面
            if _calls_the_guard(stmt):
                return "ok"
            return f"__main__ 區塊第 {stmt.lineno} 行先跑了別的東西，拒絕沒有排在最前面"
        return "__main__ 區塊裡沒有呼叫那道拒絕"

    legacy_block = _module_level_if(tree, "__name__ != '__main__'")
    if legacy_block is not None:
        # 這幾支的正常用法是直接執行（pytest 底下它們整份 skip），
        # 所以拒絕要在模組層、而且排在那個 skip 之前。
        for stmt in tree.body:
            if stmt.lineno >= legacy_block.lineno:
                break
            if _calls_the_guard(stmt):
                return "ok"
        return "直接執行型的腳本，但模組層在 skip 之前沒有呼叫那道拒絕"

    return "not-executable"


WHY_GUARD = """
tests/ 底下有測試檔可以被直接執行，卻沒有補上那道「用錯 python 就 97」的拒絕。

直接跑 `python tests/test_x.py` 不會載入 conftest.py，venv_guard 從頭到尾
沒有機會執行。2026-09-07 實測，系統 python 跑 tests/test_brand_voice.py 會印出
`Ran 15 tests in 0.476s` 與 `OK`，退出碼 0——一份完整、好看、而且是假的報告。

修法是在 `if __name__ == "__main__":` 的最前面兩行補上：

    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()

不要自己另寫一段判斷或訊息：兩套訊息會各自漂移，而漂移的那天沒有人會發現。
""".strip()


class EveryExecutableTestFileIsGuarded(unittest.TestCase):
    """上面那兩條只證了一支檔案。這一條問的是：**全樹都補上了嗎**。"""

    def test_every_directly_runnable_test_file_refuses_first(self):
        offenders = []
        for path in sorted(TESTS_DIR.glob("test_*.py")):
            verdict = guard_verdict(path.read_bytes().decode("utf-8"))
            if verdict not in ("ok", "not-executable"):
                offenders.append(f"  {path.name}：{verdict}")
        self.assertEqual(
            [], offenders,
            "\n" + WHY_GUARD + "\n\n這幾支還沒補：\n" + "\n".join(offenders))

    def test_the_scan_actually_sees_most_of_the_tree(self):
        """防「掃描器變成空轉」。

        `guard_verdict` 若因為某個改動一律回 not-executable，上面那條會全綠
        而且掃不到任何東西。所以這裡釘一個下限：這棵樹裡絕大多數測試檔都是
        可以被直接執行的，數字掉到兩位數就代表掃描本身壞了，不是樹變乾淨了。
        """
        ok = sum(1 for path in TESTS_DIR.glob("test_*.py")
                 if guard_verdict(path.read_bytes().decode("utf-8")) == "ok")
        self.assertGreater(
            ok, 150,
            f"只有 {ok} 支測試檔被認定為「已補上拒絕」。這棵樹有兩百多支可直接執行的"
            "測試檔，數字這麼低通常是掃描器壞了，而壞掉的掃描器是安靜的全綠。")


class TheScanItself(unittest.TestCase):
    """掃描器壞掉會安靜地永遠綠，所以先證它會動。餵合成原始碼，不碰真檔案。"""

    def test_the_shape_we_actually_inserted_passes(self):
        source = ("import unittest\n"
                  "if __name__ == '__main__':\n"
                  "    import venv_guard\n"
                  "    venv_guard.refuse_foreign_interpreter()\n"
                  "    unittest.main()\n")
        self.assertEqual("ok", guard_verdict(source))

    def test_a_main_block_without_the_guard_is_caught(self):
        source = "import unittest\nif __name__ == '__main__':\n    unittest.main()\n"
        self.assertNotEqual("ok", guard_verdict(source))
        self.assertNotEqual("not-executable", guard_verdict(source))

    def test_the_guard_must_come_first(self):
        """排在 `unittest.main()` 後面的拒絕等於沒有：測試已經跑完了。"""
        source = ("import unittest\n"
                  "if __name__ == '__main__':\n"
                  "    unittest.main()\n"
                  "    import venv_guard\n"
                  "    venv_guard.refuse_foreign_interpreter()\n")
        self.assertIn("沒有排在最前面", guard_verdict(source))

    def test_a_prose_mention_does_not_count(self):
        """反面控制：docstring 裡寫滿 refuse_foreign_interpreter 不算數。

        這一條是本檔最重要的一條——`assertIn("refuse_foreign_interpreter", src)`
        那種寫法會被說明文字騙成永遠綠，而這個 repo 一天內被騙過兩次。
        """
        source = ('"""這支檔案該呼叫 venv_guard.refuse_foreign_interpreter()。"""\n'
                  "import unittest\n"
                  "# TODO: 補上 venv_guard.refuse_foreign_interpreter()\n"
                  "if __name__ == '__main__':\n"
                  "    unittest.main()\n")
        self.assertNotEqual("ok", guard_verdict(source))

    def test_a_legacy_script_guarded_before_its_skip_passes(self):
        source = ("import unittest\n"
                  "import venv_guard\n"
                  "venv_guard.refuse_foreign_interpreter()\n"
                  "if __name__ != '__main__':\n"
                  "    raise unittest.SkipTest('legacy')\n")
        self.assertEqual("ok", guard_verdict(source))

    def test_a_legacy_script_guarded_too_late_is_caught(self):
        source = ("import unittest\n"
                  "if __name__ != '__main__':\n"
                  "    raise unittest.SkipTest('legacy')\n"
                  "import venv_guard\n"
                  "venv_guard.refuse_foreign_interpreter()\n")
        self.assertIn("沒有呼叫那道拒絕", guard_verdict(source))

    def test_a_module_that_runs_nothing_when_executed_is_not_a_finding(self):
        """只有 pytest 函式、沒有任何進入點的檔案，直接執行本來就什麼都不做。

        這一條防的是「防線太緊」那一面：把它們也判成違規的話，唯一的修法是
        幫它們加一個本來不存在的 `__main__` 區塊——那是為了讓測試變綠而改壞程式。
        """
        source = "def test_one():\n    assert True\n"
        self.assertEqual("not-executable", guard_verdict(source))


class InterpreterDecision(unittest.TestCase):
    """判斷本身的 allow / deny / 無意見三面，不必每次都付子行程的時間。"""

    def test_this_venv_is_allowed(self):
        self.assertIsNone(venv_guard.wrong_interpreter(prefix=str(venv_guard.VENV_DIR)))

    def test_running_interpreter_is_allowed(self):
        """全套是用 .venv 跑的，所以真實的 sys.prefix 必須放行。

        這一條是防「防線太緊」的那一面：條件寫反的話它會立刻紅。
        """
        self.assertIsNone(venv_guard.wrong_interpreter())

    def test_a_foreign_prefix_is_refused(self):
        message = venv_guard.wrong_interpreter(prefix=str(pathlib.Path(sys.base_prefix)))
        self.assertIsNotNone(message)
        self.assertIn(venv_guard.MARKER, message)

    def test_no_venv_means_no_opinion(self):
        """容器與 CI 映像檔沒有 .venv，用系統直譯器是合法的，不能擋。"""
        absent = ROOT / ".venv-does-not-exist"
        self.assertFalse(absent.exists())
        self.assertIsNone(
            venv_guard.wrong_interpreter(prefix=sys.base_prefix, venv_dir=absent))

    def test_refusal_raises_with_the_dedicated_exit_code(self):
        with mock.patch.object(sys, "prefix", str(pathlib.Path(sys.base_prefix))):
            with self.assertRaises(SystemExit) as caught:
                venv_guard.refuse_foreign_interpreter()
        self.assertEqual(venv_guard.EXIT_CODE, caught.exception.code)

    def test_marker_is_the_string_people_actually_grep(self):
        """定位字串寫死在這裡，不從 venv_guard 借。

        借過來就變成「自己跟自己比對」：改掉常數的那一刀會連測試的期望值
        一起改走，於是永遠綠。這裡釘死字面值，順便釘死它是純 ASCII——
        訊息裡的中文在窄編碼的主控台會變亂碼，亂碼的字人跟 grep 都認不出來，
        至少要有一段在任何編碼下都還在。
        """
        self.assertEqual("WRONG-PYTHON", venv_guard.MARKER)
        self.assertEqual(venv_guard.MARKER, venv_guard.MARKER.encode("ascii").decode("ascii"))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
