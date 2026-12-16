"""驗證那道閘門本身：沒有資料庫時到底會紅還是會安靜過去。

這組測試不需要資料庫，任何環境都跑得到——
它保護的正是「保護會不會消失」這件事，所以不能跟資料庫綁在一起。
"""
from __future__ import annotations

import contextlib
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import db_guard


class FakeCase(unittest.TestCase):
    """借一個真的 TestCase 來當受測對象，這樣 fail()/skipTest() 的行為就是真的。"""

    def runTest(self):  # pragma: no cover - 只是為了讓 TestCase 可以實例化
        pass


def _case():
    return FakeCase()


class NoDatabaseIsAFailureTests(unittest.TestCase):
    def test_missing_url_without_declaration_fails_loudly(self):
        # 這是這次修的核心：沒有 DATABASE_URL、也沒宣告 → 必須是 failure，不是 skip。
        with mock.patch.object(db_guard, "database_url", return_value=None), \
             mock.patch.dict("os.environ", {db_guard.OPT_OUT_ENV: ""}, clear=False):
            with self.assertRaises(AssertionError) as caught:
                db_guard.require_database(_case(), "工作台排序，")
        message = str(caught.exception)
        # 訊息要能讓第一次 clone 的人自己走出去，不然他只會把測試關掉。
        self.assertIn("DATABASE_URL", message)
        self.assertIn(db_guard.OPT_OUT_ENV, message)
        self.assertIn("verify.sh --fast", message)
        self.assertIn("工作台排序，", message)

    def test_connection_failure_without_declaration_also_fails(self):
        # URL 有、但連不上，一樣是「保護沒跑到」，處置必須相同。
        with mock.patch.dict("os.environ", {db_guard.OPT_OUT_ENV: ""}, clear=False):
            with self.assertRaises(AssertionError) as caught:
                db_guard.database_unavailable(_case(), "連不上資料庫：timeout", "工作台排序，")
        self.assertIn("連不上資料庫：timeout", str(caught.exception))


class DeclaredAbsenceTests(unittest.TestCase):
    def setUp(self):
        self._saved = list(db_guard.DECLARED_ABSENCES)
        db_guard.DECLARED_ABSENCES.clear()

    def tearDown(self):
        db_guard.DECLARED_ABSENCES[:] = self._saved

    def test_declaration_turns_failure_into_skip_and_leaves_a_record(self):
        with mock.patch.object(db_guard, "database_url", return_value=None), \
             mock.patch.dict("os.environ", {db_guard.OPT_OUT_ENV: "1"}, clear=False):
            with self.assertRaises(unittest.SkipTest):
                db_guard.require_database(_case(), "工作台排序，")
        # 有紀錄，conftest 結尾才印得出「哪一項沒跑到」；沒紀錄就又變成安靜跳過了。
        self.assertEqual(len(db_guard.DECLARED_ABSENCES), 1)
        self.assertIn("FakeCase", db_guard.DECLARED_ABSENCES[0])

    def test_declaration_does_not_disable_tests_when_a_database_exists(self):
        # 防「設一次就永久瞎掉」：資料庫還在的時候，宣告不該讓測試被跳過。
        with mock.patch.object(db_guard, "database_url",
                               return_value="postgresql://x/y"), \
             mock.patch.dict("os.environ", {db_guard.OPT_OUT_ENV: "1"}, clear=False):
            self.assertEqual(db_guard.require_database(_case()), "postgresql://x/y")
        self.assertEqual(db_guard.DECLARED_ABSENCES, [])


class OptOutParsingTests(unittest.TestCase):
    def test_empty_and_falsy_values_are_not_a_declaration(self):
        # 「不小心留了個空變數」不算宣告，否則逃生門會被誤觸。
        for value in ("", "0", "false", "no", "  "):
            with mock.patch.dict("os.environ", {db_guard.OPT_OUT_ENV: value}, clear=False):
                self.assertFalse(db_guard.opt_out_declared(), value)

    def test_truthy_values_are_a_declaration(self):
        for value in ("1", "true", "yes", "declared"):
            with mock.patch.dict("os.environ", {db_guard.OPT_OUT_ENV: value}, clear=False):
                self.assertTrue(db_guard.opt_out_declared(), value)


class TestDatabaseOnlyTests(unittest.TestCase):
    """鐵規：database_url() 在任何情況下都不准交出庫名不是 *_test 的連線字串。

    2026-09-02 事故（測試靜默寫進正式庫 public.tenants 176 次）之後立的閘門。
    這幾條測試就是那道閘門的守門員：改壞改寫邏輯、或拿掉終端鎖，這裡會當場紅。
    """

    PROD = "postgresql://user:secret@127.0.0.1:15432/csbot"

    @contextlib.contextmanager
    def _clean_env(self, **extra):
        """把所有來源都清乾淨，不只是環境變數。

        原本只清環境變數就夠，因為那時只有兩個來源。加了 .env.test 之後
        「環境變數是空的」不再等於「沒有設定」——而這台機器上那個檔案是存在的，
        所以下面每一條 mock 掉環境變數的測試都會意外讀到真實的臨時測試庫，
        測的東西悄悄變成別的。清單漏一個來源，測的就不是原本那件事。
        """
        env = {db_guard.TEST_DB_ENV: "", "DATABASE_URL": ""}
        env.update(extra)
        with mock.patch.dict("os.environ", env, clear=False), \
                mock.patch.object(db_guard, "_test_url_from_file", return_value=None):
            yield

    def test_database_url_rewrites_prod_name_to_test(self):
        with self._clean_env(DATABASE_URL=self.PROD):
            self.assertEqual(db_guard.database_url(),
                             "postgresql://user:secret@127.0.0.1:15432/csbot_test")

    def test_rewrite_preserves_query_string_and_does_not_double_suffix(self):
        with self._clean_env(DATABASE_URL=self.PROD + "_test?sslmode=disable"):
            self.assertEqual(db_guard.database_url(),
                             "postgresql://user:secret@127.0.0.1:15432/csbot_test?sslmode=disable")

    def test_explicit_test_env_wins_over_database_url(self):
        explicit = "postgresql://user:secret@127.0.0.1:15432/other_test"
        with self._clean_env(DATABASE_URL=self.PROD,
                             **{db_guard.TEST_DB_ENV: explicit}):
            self.assertEqual(db_guard.database_url(), explicit)

    def test_explicit_env_pointing_at_prod_is_refused_not_rewritten(self):
        # 明確指定的測試庫必須本來就叫 *_test。指到正式庫是設定錯誤，
        # 這裡要炸給人看，而不是好心幫忙改寫、把錯誤藏起來。
        with self._clean_env(**{db_guard.TEST_DB_ENV: self.PROD}):
            with self.assertRaises(db_guard.ProductionDatabaseRefused) as caught:
                db_guard.database_url()
        self.assertIn("csbot", str(caught.exception))

    def test_sabotaged_rewrite_still_cannot_leak_prod_url(self):
        # 反向證明的核心：就算改寫函式被改壞成原樣放行，
        # 終端鎖 _assert_test_url 也必須擋下來——兩道鎖互相獨立。
        with self._clean_env(DATABASE_URL=self.PROD), \
             mock.patch.object(db_guard, "_rewrite_to_test", side_effect=lambda url: url):
            with self.assertRaises(db_guard.ProductionDatabaseRefused):
                db_guard.database_url()

    def test_url_without_database_name_is_refused(self):
        with self._clean_env(DATABASE_URL="postgresql://user:secret@127.0.0.1:15432"):
            with self.assertRaises(db_guard.ProductionDatabaseRefused):
                db_guard.database_url()

    def test_nothing_configured_still_returns_none(self):
        # 改寫不改變「兩邊都沒有就回 None」的既有約定，fail-closed 交給 require_database。
        with self._clean_env(), \
             mock.patch.object(db_guard, "_raw_database_url", return_value=None):
            self.assertIsNone(db_guard.database_url())

    def test_the_file_is_read_when_the_environment_variable_is_absent(self):
        """環境變數活不過 hook，檔案活得過。

        2026-09-05 的實況：我在自己的 shell export 了變數，測試全綠；
        pre-commit 掛鉤是另一個行程，看不到那個變數，照著 .env 去連已經
        死掉的正式庫，500 條資料庫測試全紅、提交被擋下。兩邊測的是同一份
        程式，只是看到的環境不同。
        """
        from_file = "postgresql://postgres:postgres@127.0.0.1:15433/csbot_test"
        with mock.patch.dict("os.environ",
                             {db_guard.TEST_DB_ENV: "", "DATABASE_URL": self.PROD},
                             clear=False), \
                mock.patch.object(db_guard, "_test_url_from_file",
                                  return_value=from_file):
            self.assertEqual(db_guard.database_url(), from_file)

    def test_the_environment_variable_still_wins_over_the_file(self):
        # 檔案記的是「這台機器現在的狀況」，環境變數是「這一次我要跑哪裡」。
        # 後者更具體，所以後者贏——不然臨時想跑別的庫就得先去改檔案。
        explicit = "postgresql://user:secret@127.0.0.1:15432/other_test"
        with mock.patch.dict("os.environ",
                             {db_guard.TEST_DB_ENV: explicit}, clear=False), \
                mock.patch.object(db_guard, "_test_url_from_file",
                                  return_value="postgresql://x@h/ignored_test"):
            self.assertEqual(db_guard.database_url(), explicit)

    def test_the_file_cannot_be_used_to_reach_production(self):
        """新來源不是新後門。

        檔案沒進版控、改起來沒人看得到，所以它更需要那道終端鎖。
        指向正式庫時必須跟環境變數走同一條路：當場炸，不是好心幫忙改寫。
        """
        with mock.patch.dict("os.environ",
                             {db_guard.TEST_DB_ENV: "", "DATABASE_URL": ""},
                             clear=False), \
                mock.patch.object(db_guard, "_test_url_from_file",
                                  return_value=self.PROD):
            with self.assertRaises(db_guard.ProductionDatabaseRefused) as caught:
                db_guard.database_url()
        self.assertIn("csbot", str(caught.exception))

    def test_a_missing_file_changes_nothing(self):
        # 這個檔案是這台機器的臨時狀況，不是專案的一部分。
        # 別台機器沒有它，行為必須跟以前一模一樣。
        with mock.patch.object(db_guard, "ROOT",
                               pathlib.Path("D:/no-such-directory-for-tests")):
            self.assertIsNone(db_guard._test_url_from_file())

    def test_real_environment_never_resolves_to_a_non_test_database(self):
        # 不加任何 mock，用這台機器的真實設定跑一次：
        # 結果要嘛是 None（沒設定），要嘛庫名以 _test 結尾。沒有第三種。
        url = db_guard.database_url()
        if url is not None:
            self.assertTrue(db_guard._database_name(url).endswith(db_guard.TEST_DB_SUFFIX),
                            f"database_url() 交出了非測試庫：{url!r}")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
