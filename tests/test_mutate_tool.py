"""突變工具自己的護欄。

這支工具存在的唯一理由是「不要打到註解」——2026-09-05 有一次驗證因為
字串替換換掉了註解裡的第一個出現位置，真正的呼叫沒被動到，於是
「測試還是綠的」同時符合「護欄是假的」與「突變沒發生」兩種解釋，白跑一輪。

所以這裡最重要的一條是 `test_a_needle_that_lives_in_a_comment_is_never_touched`：
故意寫一份多個位置都有同一個字的假原始碼（註解、docstring、真的呼叫），
確認只有真的呼叫被認出來。其他測試守的是「還原一定發生」與
「報告的數字不能亂講」——驗證工具印錯數字比不印更糟，因為人會拿它當證據。
"""
import ast
import pathlib
import sys
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import mutate

# 這份假原始碼是整個檔案的骨架：`_mask_contact` 出現五次，
# 但只有第 15 行那一次是真的呼叫。
#   第 1 行  模組 docstring 裡
#   第 4 行  一個普通字串常數（不是註解，但也不是呼叫）
#   第 10 行 函式 docstring 裡
#   第 13 行 `#` 註解裡
#   第 15 行 真正的呼叫  ← 只有這個該被動到
FAKE = '''\
"""這個模組會用 _mask_contact 把個資遮起來。"""
import html

MESSAGE = "_mask_contact"


def render(member, value):
    """把聯絡方式印成 HTML。

    完整值不進 HTML，一律先過 _mask_contact 再跳脫。
    """
    # 這裡刻意不呼叫 reveal_contact：完整值要另外送一次請求才拿得到。
    # 遮罩用 _mask_contact，理由見上面那段。
    label = member["contact_phone"]
    return html.escape(_mask_contact(value)) + label


def audit(actor, *, apply=False, reason="EMERGENCY_TOKEN_FORBIDDEN"):
    return record(actor, apply=apply)
'''


# pytest 短摘要區塊的開頭那一行，下面幾條測試共用。
SHORT_SUMMARY = "=" * 27 + " short test summary info " + "=" * 27 + "\n"


class ItLooksAtCodeNotText(unittest.TestCase):
    def test_a_needle_that_lives_in_a_comment_is_never_touched(self):
        """**這是這支工具存在的理由。**

        `_mask_contact` 在假原始碼裡出現五次，前四次分別在模組 docstring、
        一個普通字串常數、函式 docstring、`#` 註解裡。字串替換會先撞上它們；
        AST 只認得出那一次真的呼叫，因為註解根本不在語法樹裡、
        docstring 被明確排除、而那個字串常數不是 Call 節點。
        """
        sites = mutate.find_sites(FAKE, "unwrap-call", target="_mask_contact")
        self.assertEqual([s.lineno for s in sites], [15],
                         "只有第 15 行那個是真的呼叫，其餘幾處是說明文字")
        self.assertEqual(sites[0].before, "_mask_contact(value)")
        self.assertEqual(sites[0].after, "value")

    def test_the_naive_way_would_have_hit_a_comment_first(self):
        """對照組：證明上一條測的不是「剛好只有一處」而是「真的分得出來」。

        沒有這條，上面那條也可能在假原始碼只有一個出現位置時空綠。
        """
        hits = mutate.naive_hits(FAKE, "_mask_contact")
        lines = [line for line, _ in hits]
        self.assertEqual(lines, [1, 4, 10, 13, 15])
        self.assertLess(lines[0], 15, "字串替換的第一擊落在說明文字上")
        self.assertIn(13, [line for line, is_comment in hits if is_comment])

    def test_a_string_that_only_exists_in_a_docstring_is_not_mutable(self):
        # 沒有東西可以改的時候要回空清單，不是「那就改 docstring 吧」。
        sites = mutate.find_sites(FAKE, "set-string",
                                  match="把聯絡方式印成 HTML", to="x",
                                  contains=True)
        self.assertEqual(sites, [])

    def test_a_real_string_constant_is_found_with_its_position(self):
        sites = mutate.find_sites(FAKE, "set-string",
                                  match="EMERGENCY_TOKEN_FORBIDDEN", to="X")
        self.assertEqual(len(sites), 1)
        self.assertEqual(sites[0].lineno, 18)
        self.assertEqual(sites[0].kind, "string")

    def test_it_reports_the_column_not_just_the_line(self):
        # 同一行可能有兩個一樣的呼叫；只報行號的話人分不出改到哪一個。
        site = mutate.find_sites(FAKE, "unwrap-call", target="_mask_contact")[0]
        self.assertEqual(FAKE.splitlines()[14][site.col:site.end_col],
                         "_mask_contact(value)")


class MutationsProduceValidCode(unittest.TestCase):
    def test_unwrapping_leaves_the_rest_of_the_line_alone(self):
        sites = mutate.find_sites(FAKE, "unwrap-call", target="_mask_contact")
        mutated = mutate.apply_sites(FAKE, sites)
        self.assertIn("return html.escape(value) + label", mutated)
        ast.parse(mutated)  # 突變後仍要是合法 Python，否則紅的是語法不是護欄

    def test_renaming_a_call_keeps_the_arguments(self):
        sites = mutate.find_sites(FAKE, "rename-call", target="escape", to="str")
        mutated = mutate.apply_sites(FAKE, sites)
        self.assertIn("str(_mask_contact(value))", mutated)
        ast.parse(mutated)

    def test_a_keyword_argument_can_be_flipped(self):
        sites = mutate.find_sites(FAKE, "set-kwarg", target="record",
                                  kwarg="apply", to="True")
        self.assertEqual([s.lineno for s in sites], [19])
        self.assertIn("record(actor, apply=True)", mutate.apply_sites(FAKE, sites))

    def test_a_positional_argument_can_be_swapped(self):
        sites = mutate.find_sites(FAKE, "set-arg", target="record", arg=1,
                                  to="None")
        self.assertIn("record(None, apply=apply)", mutate.apply_sites(FAKE, sites))

    def test_byte_offsets_survive_chinese_text_on_the_same_line(self):
        """col_offset 是 UTF-8 位元組位移，不是字元位移。

        這個 repo 的每一行都可能有中文行尾註解。用字元位移切會整條錯位，
        而錯位的突變會產生語法錯誤——那種紅會被誤讀成「護欄有效」。
        """
        source = 'x = 1\ny = foo(bar)  # 這裡的中文註解比程式碼還長很多很多\n'
        sites = mutate.find_sites(source, "unwrap-call", target="foo")
        mutated = mutate.apply_sites(source, sites)
        self.assertEqual(
            mutated,
            'x = 1\ny = bar  # 這裡的中文註解比程式碼還長很多很多\n')
        ast.parse(mutated)

    def test_several_sites_on_one_line_do_not_shift_each_other(self):
        source = "z = a(1) + a(22222)\n"
        sites = mutate.find_sites(source, "unwrap-call", target="a")
        self.assertEqual(mutate.apply_sites(source, sites), "z = 1 + 22222\n")


class RestorationIsGuaranteed(unittest.TestCase):
    def _fixture(self) -> pathlib.Path:
        import tempfile
        path = pathlib.Path(tempfile.mkdtemp()) / "target.py"
        path.write_text(FAKE, encoding="utf-8", newline="")
        return path

    def test_the_file_comes_back_even_when_the_test_run_explodes(self):
        """還原走 finally。測試中途炸掉是常態，不是例外。"""
        path = self._fixture()
        before = path.read_bytes()
        sites = mutate.find_sites(FAKE, "unwrap-call", target="_mask_contact")
        with self.assertRaises(RuntimeError):
            with mutate.Mutation(path, sites):
                self.assertNotEqual(path.read_bytes(), before, "突變根本沒寫進去")
                raise RuntimeError("假裝 pytest 中途爆炸")
        self.assertEqual(path.read_bytes(), before)

    def test_the_backup_copy_is_cleaned_up_on_a_clean_exit(self):
        path = self._fixture()
        sites = mutate.find_sites(FAKE, "unwrap-call", target="_mask_contact")
        with mutate.Mutation(path, sites) as mutation:
            self.assertTrue(mutation.backup.exists(), "突變期間備份必須在")
        self.assertFalse(mutation.backup.exists())

    def test_an_interruption_still_restores_through_the_emergency_path(self):
        """Ctrl-C 不會走 finally 以外的路，但程序被砍掉時 atexit 也未必跑完。

        所以另外留一份 `_PENDING`，訊號處理與 atexit 都從它還原。
        這裡直接驗那條路：手動登記，呼叫緊急還原，檔案要回來。
        """
        path = self._fixture()
        before = path.read_bytes()
        path.write_text("# 被突變改壞的內容\n", encoding="utf-8")
        mutate._PENDING[path] = before
        mutate._restore_all()
        self.assertEqual(path.read_bytes(), before)
        self.assertNotIn(path, mutate._PENDING)


class TheReportMustNotLie(unittest.TestCase):
    def test_the_tally_only_trusts_pytest_s_own_summary_line(self):
        """實案回歸：第一版把警告區裡的「4 failed」當成結算印出去。

        報告於是自打嘴巴——結算說 4 條紅，紅名單只有 1 條。
        驗證工具印錯數字比不印更糟，因為人會拿那個數字當證據。
        """
        output = (
            "tests/test_x.py .....\n"
            "  DeprecationWarning: 4 failed to resolve\n"
            "FAILED tests/test_x.py::T::test_one - AssertionError\n"
            "1 failed, 50 passed, 714 warnings in 202.45s (0:03:22)\n")
        self.assertEqual(mutate.parse_tally(output),
                         {"failed": 1, "passed": 50})

    def test_an_unparseable_run_reports_nothing_rather_than_guessing(self):
        self.assertEqual(mutate.parse_tally("ImportError: no such module\n"), {})

    def test_every_failing_test_id_is_collected(self):
        output = (SHORT_SUMMARY
                  + "FAILED tests/a.py::T::test_one - x\n"
                  + "ERROR tests/b.py::T::test_two\n"
                  + "SUBFAILED(raw='0912345678') tests/c.py::T::test_three\n"
                  + "3 failed in 1.00s\n")
        failed, rows, unknown = mutate.parse_summary(output)
        self.assertEqual(failed, {"tests/a.py::T::test_one",
                                  "tests/b.py::T::test_two",
                                  "tests/c.py::T::test_three"})
        self.assertEqual((rows, unknown), (3, []))

    def test_it_refuses_to_guess_which_of_several_sites_you_meant(self):
        """猜錯位置＝改到別的地方，然後把那裡的紅當成這裡的護欄。

        寧可停下來要人指定，也不要默默挑第一個。
        """
        source = "z = a(1) + a(2)\n"
        sites = mutate.find_sites(source, "unwrap-call", target="a")
        args = mutate.build_parser().parse_args(
            ["run", "--file", "x.py", "--op", "unwrap-call",
             "--target", "a", "--test", "tests/x.py"])
        with self.assertRaises(SystemExit) as caught:
            mutate._select(sites, args)
        self.assertIn("--occurrence", str(caught.exception))

    def test_line_and_occurrence_narrow_it_down(self):
        source = "z = a(1) + a(2)\n"
        sites = mutate.find_sites(source, "unwrap-call", target="a")
        args = mutate.build_parser().parse_args(
            ["run", "--file", "x.py", "--op", "unwrap-call", "--target", "a",
             "--test", "tests/x.py", "--occurrence", "2"])
        self.assertEqual(mutate._select(sites, args)[0].before, "a(2)")


class DirtyWorktreeIsRefused(unittest.TestCase):
    """還原若失敗會毀掉別人未提交的工作，所以預設不碰髒檔。"""

    def _args(self, *extra):
        return mutate.build_parser().parse_args(
            ["run", "--file", "tests/test_mutate_tool.py",
             "--op", "set-string", "--match", "不存在的字串", "--to", "x",
             "--test", "tests/x.py", *extra])

    def test_a_dirty_target_file_stops_the_run(self):
        with patch.object(mutate, "worktree_state",
                          return_value=(True, [" M app/admin.py"])), \
             patch.object(mutate, "find_sites",
                          return_value=[mutate.Site("string", "d", 1, 0, 1, 1,
                                                    "a", "b")]):
            self.assertEqual(mutate.cmd_run(self._args()), 3)

    def test_allow_dirty_lets_it_through_after_saying_so_out_loud(self):
        # 放行時要留下明確一句，不能安靜地照做——沉默的放行等於沒有閘門。
        with patch.object(mutate, "worktree_state",
                          return_value=(True, [" M app/admin.py"])), \
             patch.object(mutate, "find_sites",
                          return_value=[mutate.Site("string", "d", 1, 0, 1, 1,
                                                    "a", "b")]), \
             patch.object(mutate, "Mutation") as fake, \
             patch.object(mutate, "run_tests",
                          return_value=mutate.TestRun([], 0, set(),
                                                      {"passed": 1})):
            self.assertNotEqual(mutate.cmd_run(self._args("--allow-dirty")), 3)
            fake.assert_called_once()


class RedThatTheToolCannotSeeLooksExactlyLikeNoRed(unittest.TestCase):
    """2026-09-06 實案回歸，而且是這支工具最糟的一種壞法。

    它用正則抓短摘要裡 `FAILED` 開頭的行。unittest 的 `subTest` 失敗，
    pytest 印的卻是 `SUBFAILED(raw='...') <nodeid>`；而 `-rf` 只叫 pytest
    印 failed，蒐集或 fixture 出事的那幾條連一行短摘要都沒有。兩種形狀都
    讓紅名單空著，於是報告寫「新增變紅 0 條、結論：假綠」——**跟一條真的
    沒反應的護欄印出來一模一樣**。當天兩個代理各撞一次：一個去查才發現是
    工具瞎了，另一個沒查就會據此宣布一條好護欄是裝飾品。

    這裡刻意真的去跑一次 pytest，而不是餵手寫的假輸出。假輸出會跟著
    「我以為 pytest 印什麼」漂移，而漂移的方向正好就是這個 bug 的成因。
    """

    def _run_case(self, body: str) -> mutate.TestRun:
        """把臨時測試檔寫在 repo 底下，不寫在系統暫存目錄。

        **2026-09-06：原本用 `tempfile.mkdtemp()`，單獨跑全綠，整套跑必紅。**
        底下那次 pytest 的收場是：

            ERROR collecting test session
            FileNotFoundError: [WinError 2] 系統找不到指定的檔案。:
              'C:\\Users\\Administrator\\AppData\\Local\\Temp\\verify-shared-host-health-st-G0xATJ'

        那個目錄不是我們建的，是這台機器上另一個工具留下的，而它在子行程
        走訪 `%TEMP%` 的那一瞬間被刪掉了。整套跑的時候 `%TEMP%` 正在被
        pytest 自己的暫存回收（滿螢幕的 `rm_rf error removing garbage-*`）
        和其他行程翻攪，所以這個競態幾乎必中。

        實測三種放法（同一份案例、同一支子行程）：

            %TEMP%/tmpXXXX               exit 2，蒐集就死
            %TEMP%/自己的子目錄/uuid      exit 2，一樣死——深度沒有用
            repo/.tmp-mutate-cases/uuid  exit 0，1 passed

        所以放進 repo（`.tmp-*/` 已經在 .gitignore 上）。沒有人跟我們共用
        這個目錄，也就沒有人能在我們走訪它的時候把東西刪掉。

        為什麼這件事值得寫這麼長：這條測試存在的理由是「工具不該把紅看成
        綠」，而它自己曾經是「單獨跑綠、混著跑紅」——同一種病的另一面。
        """
        import shutil
        import textwrap
        import uuid
        workdir = ROOT / ".tmp-mutate-cases" / uuid.uuid4().hex
        workdir.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, workdir, ignore_errors=True)
        case = workdir / "test_case.py"
        case.write_text(textwrap.dedent(body), encoding="utf-8")
        return mutate.run_tests([str(case)])

    def test_a_failing_subtest_lands_in_the_red_list(self):
        run = self._run_case('''
            import unittest


            class Guard(unittest.TestCase):
                def test_masked(self):
                    for raw in ["0912345678", "A123456789"]:
                        with self.subTest(raw=raw):
                            self.fail("護欄該擋而沒擋")
        ''')
        self.assertEqual(len(run.failed), 1,
                         f"subTest 的紅不見了，報告會說 0 條：\n{run.tail}")
        self.assertTrue(next(iter(run.failed)).endswith("::Guard::test_masked"))
        self.assertEqual(run.problems(), [], f"帳要對得起來：\n{run.tail}")

    def test_a_fixture_error_lands_in_the_red_list_too(self):
        """fixture 爆掉 pytest 記成 error 不是 failed。舊版給 `-rf`，
        於是那一條連短摘要都沒有——正則寫得再對也抓不到不存在的行。"""
        run = self._run_case('''
            import pytest


            @pytest.fixture
            def broken():
                raise RuntimeError("護欄失效")


            def test_needs_it(broken):
                assert broken
        ''')
        self.assertEqual(len(run.failed), 1,
                         f"error 形狀的紅不見了：\n{run.tail}")
        self.assertEqual(run.problems(), [])

    def test_it_asks_pytest_to_print_the_errors_at_all(self):
        run = self._run_case("def test_ok():\n    assert True\n")
        self.assertIn("-rfE", run.command,
                      "只給 -rf 的話 error 那幾條一行都不會印")


class TheSummaryParserReadsOnlyTheSummary(unittest.TestCase):
    def test_subtest_parameters_may_contain_spaces_and_brackets(self):
        """括號裡是使用者寫的參數，不是格式的一部分。用正則找右括號會在
        `subTest(msg="f(x)")` 斷掉——然後又是一條看不見的紅。"""
        output = (SHORT_SUMMARY
                  + "SUBFAILED(msg='f(x) 與 g(y)') tests/a.py::T::test_one\n"
                  + "1 failed in 1.00s\n")
        failed, rows, _ = mutate.parse_summary(output)
        self.assertEqual((failed, rows), ({"tests/a.py::T::test_one"}, 1))

    def test_a_test_that_prints_the_word_FAILED_does_not_become_a_red(self):
        """憑空長出來的紅會把假綠說成護欄有效——反向結論的另一個方向，
        一樣要擋。所以只讀短摘要區塊，不掃整份輸出。"""
        output = ("FAILED tests/ghost.py::T::test_zero\n"
                  + SHORT_SUMMARY
                  + "FAILED tests/a.py::T::test_one\n"
                  + "1 failed in 1.00s\n")
        failed, rows, _ = mutate.parse_summary(output)
        self.assertEqual((failed, rows), ({"tests/a.py::T::test_one"}, 1))

    def test_a_reason_that_mentions_seconds_does_not_end_the_section(self):
        """結算行靠「in 12.34s」認出來，但失敗原因裡也可能有那個字。
        先判結算就會把它後面的紅整段吃掉——又是一條看不見的紅。"""
        output = (SHORT_SUMMARY
                  + "FAILED tests/a.py::T::test_one - Timeout: gave up in 30s\n"
                  + "FAILED tests/a.py::T::test_two - AssertionError\n"
                  + "2 failed in 1.00s\n")
        self.assertEqual(mutate.parse_summary(output)[1], 2)

    def test_an_outcome_word_it_does_not_know_is_neither_red_nor_green(self):
        # 不認得就不當紅（免得憑空長紅），但要留紀錄讓整份報告拒絕下判決。
        output = (SHORT_SUMMARY + "WOBBLE tests/a.py::T::test_one\n"
                  + "1 failed in 1.00s\n")
        failed, rows, unknown = mutate.parse_summary(output)
        self.assertEqual((failed, rows), (set(), 0))
        self.assertEqual(len(unknown), 1)


class ItRefusesToJudgeWhatItCannotRead(unittest.TestCase):
    """列舉結果字永遠補不完——誰知道下一版 pytest、下一個外掛印什麼。

    所以真正的防線不是那份字典，是對帳：短摘要裡認出來的紅行數要對得上
    pytest 自己的結算，對不上就不給紅綠判決。這條不需要預知形狀。
    """

    def _run(self, **kw) -> mutate.TestRun:
        base = dict(command=[], exit_code=1, failed=set(),
                    tally={"failed": 3, "passed": 1}, tail="", red_rows=3)
        base.update(kw)
        return mutate.TestRun(**base)

    def test_a_run_whose_books_balance_has_nothing_to_complain_about(self):
        self.assertEqual(self._run().problems(), [])

    def test_an_unseen_red_shape_leaves_the_books_unbalanced(self):
        problems = self._run(red_rows=0).problems()
        self.assertTrue(problems, "3 條紅、認出 0 行，這必須被抓到")
        self.assertIn("3", problems[0])

    def test_no_summary_line_means_no_verdict(self):
        self.assertTrue(self._run(tally={}).problems())

    def test_pytest_not_finishing_is_not_the_same_as_nothing_went_red(self):
        # exit 2/3/4/5 = 中斷／內部錯誤／參數錯誤／一條都沒收到。
        self.assertTrue(self._run(exit_code=5, tally={}).problems())

    def test_an_unknown_outcome_word_is_reported_not_silently_dropped(self):
        self.assertTrue(self._run(unknown_rows=["WOBBLE a.py::T::t"]).problems())

    def test_the_verdict_is_undecided_rather_than_a_false_green(self):
        """正回歸：工具看不見紅的時候，舊版會印「新增變紅 0 條、假綠」，
        把一條好護欄冤枉成裝飾品。現在要停在「無法判定」（exit 4）。"""
        healthy = mutate.TestRun([], 0, set(), {"passed": 4}, "", 0)
        blind = mutate.TestRun([], 1, set(), {"failed": 3, "passed": 1}, "", 0)
        args = mutate.build_parser().parse_args(
            ["run", "--file", "tests/test_mutate_tool.py",
             "--op", "set-string", "--match", "x", "--to", "y",
             "--test", "tests/x.py", "--expect", "test_the_guard"])
        with patch.object(mutate, "worktree_state", return_value=(False, [])), \
             patch.object(mutate, "find_sites",
                          return_value=[mutate.Site("string", "d", 1, 0, 1, 1,
                                                    "a", "b")]), \
             patch.object(mutate, "Mutation"), \
             patch.object(mutate, "run_tests", side_effect=[healthy, blind]):
            self.assertEqual(mutate.cmd_run(args), 4)

    def test_a_baseline_it_cannot_read_stops_before_the_file_is_touched(self):
        """基準線讀不懂的話，突變後的「差異」也沒有意義。而且此時還沒動檔案，
        停在這裡比動完再說看不懂安全——這個 repo 是多寫者的。"""
        blind = mutate.TestRun([], 3, set(), {}, "INTERNALERROR", 0)
        args = mutate.build_parser().parse_args(
            ["run", "--file", "tests/test_mutate_tool.py",
             "--op", "set-string", "--match", "x", "--to", "y",
             "--test", "tests/x.py", "--expect", "test_the_guard"])
        with patch.object(mutate, "worktree_state", return_value=(False, [])), \
             patch.object(mutate, "find_sites",
                          return_value=[mutate.Site("string", "d", 1, 0, 1, 1,
                                                    "a", "b")]), \
             patch.object(mutate, "Mutation") as never, \
             patch.object(mutate, "run_tests", return_value=blind):
            self.assertEqual(mutate.cmd_run(args), 4)
            never.assert_not_called()


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
