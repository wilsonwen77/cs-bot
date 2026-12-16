"""部署前檢查的防線：「查不到」不准變成「通過」。

這組測試守的是 scripts/preflight.py 唯一真正重要的性質。那支腳本的功能
（算 commit 差距、比對遷移、跑測試）都只是查詢；如果查詢失敗時它安靜地
回報綠燈，那它比沒有還糟——它會把「沒人反對」包裝成「驗過了」，
然後有人拿著它去按部署。

這正是這個專案付過學費的形狀：1782 條測試全綠，而後台的 LINE 憑證表單
一次都存不進去，因為測試用的假連線對 SQL 合不合法沒有意見。
所以下面每一條都在問同一個問題的不同角度：**查不到的時候，它會不會說謊。**
"""
from __future__ import annotations

import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from datetime import datetime, timezone

from scripts import preflight


def _payload(*checks):
    return preflight.to_payload(list(checks), datetime.now(timezone.utc))


class UnknownIsNotPass(unittest.TestCase):
    """核心不變量：任何一項「查不到」，整體就不可以是綠燈。"""

    def test_unknown_alone_never_yields_exit_zero(self):
        # 只有一項、而且它是「查不到」——沒有任何一項「未通過」。
        # 最容易寫錯的就是這裡：把「沒有壞消息」當成好消息。
        payload = _payload(preflight._unknown("x", "某項", "資料庫連不上", "先修連線"))
        self.assertEqual(payload["overall"]["exit_code"], 1)
        self.assertNotEqual(payload["overall"]["exit_code"], 0)

    def test_unknown_mixed_with_passes_still_not_green(self):
        # 九項通過加一項查不到，仍然不是綠燈。稀釋不會讓未知變成已知。
        checks = [preflight.Check(f"p{i}", "通過項", preflight.PASS, "好") for i in range(9)]
        checks.append(preflight._unknown("q", "查不到項", "逾時", "重跑"))
        self.assertEqual(_payload(*checks)["overall"]["exit_code"], 1)

    def test_all_pass_is_the_only_way_to_exit_zero(self):
        payload = _payload(preflight.Check("a", "甲", preflight.PASS, "好"),
                           preflight.Check("b", "乙", preflight.PASS, "好"))
        self.assertEqual(payload["overall"]["exit_code"], 0)

    def test_fail_outranks_unknown(self):
        payload = _payload(preflight._unknown("u", "查不到項", "逾時", ""),
                           preflight.Check("f", "壞掉項", preflight.FAIL, "壞"))
        self.assertEqual(payload["overall"]["exit_code"], 2)

    def test_unknown_severity_is_strictly_between_pass_and_fail(self):
        # 把三態的排序寫死成測試，避免有人「簡化」成布林值時
        # 順手把 UNKNOWN 併進 PASS。
        self.assertLess(preflight.SEVERITY[preflight.PASS],
                        preflight.SEVERITY[preflight.UNKNOWN])
        self.assertLess(preflight.SEVERITY[preflight.UNKNOWN],
                        preflight.SEVERITY[preflight.FAIL])

    def test_verdict_text_says_unknown_is_not_a_pass(self):
        # 離開碼給機器看，這句話給半夜被叫起來的人看。兩邊都不能軟化。
        verdict = _payload(preflight._unknown("u", "查不到項", "逾時", ""))["overall"]["verdict"]
        self.assertIn("查不到", verdict)
        self.assertIn("不是通過", verdict)


class MigrationCheckFailsClosed(unittest.TestCase):
    """遷移這一項連不上資料庫時的行為——正式庫現在就是連不上的狀態。"""

    def test_no_dsn_is_unknown_not_pass(self):
        check = preflight.check_migrations(ROOT, None, timeout=1.0)
        self.assertEqual(check.status, preflight.UNKNOWN)

    def test_unreachable_database_is_unknown_not_pass(self):
        # 127.0.0.1:1 沒有東西在聽，等同於現在的正式庫（Docker 壞掉）。
        # 這一條就是在鎖住「連不上時它不會回綠燈」。
        check = preflight.check_migrations(
            ROOT, "postgresql://postgres:postgres@127.0.0.1:1/nope", timeout=2.0)
        self.assertEqual(check.status, preflight.UNKNOWN)
        self.assertIn("連不上", check.detail)

    def test_unparseable_migration_is_indeterminate_not_applied(self):
        # 一支解析不出哨兵的遷移（純資料回填、CREATE FUNCTION……）
        # 必須是「無法判斷」。判成 applied 等於憑空宣稱它套過了。
        result = preflight.evaluate_migration([], {"tables": set(), "columns": set(),
                                                   "indexes": set(), "constraints": set()})
        self.assertEqual(result["state"], "indeterminate")
        self.assertNotEqual(result["state"], "applied")

    def test_indeterminate_migrations_downgrade_whole_check_to_unknown(self):
        # 就算其他遷移都套用了，只要有一支無法判斷，整項就不能報通過。
        empty = {"tables": set(), "columns": set(), "indexes": set(), "constraints": set()}
        with mock.patch.object(preflight, "load_sentinels",
                               return_value={"001-x.sql": [], "002-y.sql": [("table", "t")]}), \
             mock.patch.object(preflight, "fetch_catalogue",
                               new=mock.AsyncMock(return_value={**empty, "tables": {"t"}})):
            check = preflight.check_migrations(ROOT, "postgresql://x/y", timeout=1.0)
        self.assertEqual(check.status, preflight.UNKNOWN)
        self.assertEqual(check.data["indeterminate"], ["001-x.sql"])


class MigrationSentinelsSeeWhatColumnsCannot(unittest.TestCase):
    """遷移哨兵要看得見「拿掉約束」這種只看表和欄位永遠看不見的改動。"""

    def test_dropped_constraint_becomes_an_absent_sentinel(self):
        # sql/026 的事故：它拿掉了 tenant_channels 的唯一約束，後台從此
        # 存不進 LINE 憑證。026 加的欄位與索引都在，只看「表／欄位在不在」
        # 會判成完全套用。這條鎖住「那一刀本身」有被當成可查的哨兵。
        sentinels = preflight.parse_sentinels(
            (ROOT / "sql" / "026-multi-oa.sql").read_text(encoding="utf-8"))
        self.assertIn(("absent_constraint", "tenant_channels_tenant_id_kind_key"), sentinels)
        self.assertIn(("absent_constraint", "members_tenant_id_channel_external_user_id_key"),
                      sentinels)

    def test_still_present_dropped_constraint_marks_migration_unapplied(self):
        # 反面：那條舊約束還在，就代表 026 沒落地。這是唯一查得出來的線索。
        catalogue = {"tables": {"tenant_channels"}, "columns": {"tenant_channels.label"},
                     "indexes": set(), "constraints": {"tenant_channels_tenant_id_kind_key"}}
        result = preflight.evaluate_migration(
            [("table", "tenant_channels"), ("column", "tenant_channels.label"),
             ("absent_constraint", "tenant_channels_tenant_id_kind_key")], catalogue)
        self.assertEqual(result["state"], "partial")
        self.assertIn("absent_constraint:tenant_channels_tenant_id_kind_key",
                      result["unsatisfied"])

    def test_check_constraint_inside_do_block_is_parsed(self):
        # sql/036 的 CHECK 包在 DO $$ 區塊裡。解析時若把 $$ 區塊整段丟掉，
        # 這條約束就會從哨兵裡消失，而它正是 036 唯一擋得住髒生日的東西。
        sentinels = preflight.parse_sentinels(
            (ROOT / "sql" / "036-member-birthday.sql").read_text(encoding="utf-8"))
        self.assertIn(("constraint", "members_birthday_month_day_check"), sentinels)

    def test_comments_do_not_become_sentinels(self):
        # 這個專案的遷移註解會整段引用欄位名與約束名（026 的抬頭就是）。
        # 沒把 -- 註解剝掉的話，解析出來的哨兵有一半是註解裡提到的東西。
        sentinels = preflight.parse_sentinels(
            "-- ALTER TABLE members ADD COLUMN IF NOT EXISTS 這是註解裡提到的欄位\n"
            "CREATE TABLE IF NOT EXISTS real_table (id INT);\n")
        self.assertEqual(sentinels, [("table", "real_table")])

    def test_empty_database_reports_missing_not_partial(self):
        # 一個什麼都還沒有的庫上，「那條舊約束不存在」自動成立。
        # 若把它算進判定，每一支有 DROP CONSTRAINT 的遷移都會被報成
        # 「只套用一半」——而「只套用一半」是要叫人半夜起來查的警報。
        empty = {"tables": set(), "columns": set(), "indexes": set(), "constraints": set()}
        result = preflight.evaluate_migration(
            [("table", "members"), ("absent_constraint", "old_key")], empty)
        self.assertEqual(result["state"], "missing")

    def test_every_shipped_migration_yields_at_least_one_sentinel(self):
        # 若哪天新增的遷移解析不出哨兵，這條會紅——提醒作者那支遷移
        # 在部署檢查裡是盲區，需要人工確認，而不是預設放行。
        for name, sentinels in preflight.load_sentinels(ROOT / "sql").items():
            with self.subTest(migration=name):
                self.assertTrue(sentinels, f"{name} 解析不出任何可查的哨兵")


class TestSuiteCheckDoesNotTrustBareGreen(unittest.TestCase):
    """pytest 回 0 不一定等於驗過了。"""

    def test_green_with_db_opt_out_is_unknown_not_pass(self):
        # CSBOT_TESTS_WITHOUT_DB 是合法的逃生門，但走了逃生門，
        # 需要真資料庫的保護就沒跑到，那個 0 只代表「其他測試過了」。
        done = mock.Mock(returncode=0, stdout="120 passed, 34 skipped")
        with mock.patch.object(preflight.subprocess, "run", return_value=done), \
             mock.patch.dict(preflight.os.environ, {"CSBOT_TESTS_WITHOUT_DB": "1"}, clear=False):
            check = preflight.check_tests(ROOT, timeout=5.0, skip=False)
        self.assertEqual(check.status, preflight.UNKNOWN)

    def test_green_with_real_database_is_pass(self):
        done = mock.Mock(returncode=0, stdout="1782 passed")
        env = {k: v for k, v in preflight.os.environ.items() if k != "CSBOT_TESTS_WITHOUT_DB"}
        with mock.patch.object(preflight.subprocess, "run", return_value=done), \
             mock.patch.dict(preflight.os.environ, env, clear=True):
            check = preflight.check_tests(ROOT, timeout=5.0, skip=False)
        self.assertEqual(check.status, preflight.PASS)

    def test_red_suite_is_fail(self):
        done = mock.Mock(returncode=1, stdout="3 failed")
        with mock.patch.object(preflight.subprocess, "run", return_value=done):
            check = preflight.check_tests(ROOT, timeout=5.0, skip=False)
        self.assertEqual(check.status, preflight.FAIL)

    def test_timeout_is_unknown_not_pass(self):
        # 逾時是基礎設施故障，不是通過——這是憲法 QF-14 的原話，
        # 也是這個專案被 xdist 崩潰假紅咬過兩次之後的結論。
        with mock.patch.object(preflight.subprocess, "run",
                               side_effect=preflight.subprocess.TimeoutExpired("pytest", 5)):
            check = preflight.check_tests(ROOT, timeout=5.0, skip=False)
        self.assertEqual(check.status, preflight.UNKNOWN)

    def test_skipped_suite_is_unknown_not_pass(self):
        check = preflight.check_tests(ROOT, timeout=5.0, skip=True)
        self.assertEqual(check.status, preflight.UNKNOWN)


class ScriptStaysReadOnly(unittest.TestCase):
    """這支腳本是「準備」不是「執行」，不可以有任何寫入能力。"""

    def test_git_helper_refuses_mutating_subcommands(self):
        for bad in ("add", "commit", "checkout", "stash", "push", "reset"):
            with self.subTest(subcommand=bad):
                with self.assertRaises(ValueError):
                    preflight.git_read(ROOT, bad, "--all")

    def test_git_helper_allows_read_only_subcommands(self):
        self.assertIsNotNone(preflight.git_read(ROOT, "rev-parse", "HEAD"))

    def test_no_mutating_sql_reaches_the_database(self):
        # 只看真正被送進 conn.execute()/fetch() 的字串，不看整份原始碼的文字。
        #
        # 第一版這條測試是掃所有字串常數，結果它自己紅了——因為
        # parse_sentinels 的 docstring 裡有「DROP CONSTRAINT」四個字。
        # 那正是這個專案記過兩次的教訓：比對原始碼字串的護欄不可靠，
        # 註解與 docstring 會把它騙成永遠綠或永遠紅。留著這段說明，
        # 是因為下一個想「簡化」這條測試的人會想走回那條路。
        import ast
        source = (ROOT / "scripts" / "preflight.py").read_text(encoding="utf-8")
        db_calls = {"execute", "fetch", "fetchrow", "fetchval"}
        sent_to_db = []
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Call):
                continue
            if not (isinstance(node.func, ast.Attribute) and node.func.attr in db_calls):
                continue
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    sent_to_db.append(arg.value)

        self.assertTrue(sent_to_db, "找不到任何送往資料庫的 SQL，這條測試等於沒在看")
        forbidden = ("INSERT INTO", "UPDATE ", "DELETE FROM", "DROP ", "ALTER TABLE",
                     "CREATE TABLE", "TRUNCATE", "GRANT ")
        for text in sent_to_db:
            upper = text.upper()
            if "DEFAULT_TRANSACTION_READ_ONLY" in upper:
                continue  # 唯讀鎖本身是防止寫入的那道門，要放行
            for verb in forbidden:
                with self.subTest(verb=verb, sql=text[:60]):
                    self.assertNotIn(verb, upper)

    def test_read_only_lock_is_issued_before_any_query(self):
        source = (ROOT / "scripts" / "preflight.py").read_text(encoding="utf-8")
        self.assertIn("SET default_transaction_read_only = on", source)


class LedgerCheckIsHonest(unittest.TestCase):
    """第 ③ 項報告的是這個 repo 的真實狀態。"""

    def test_reports_missing_ledger_and_does_not_detect_itself(self):
        # preflight.py 自己為了說明「沒有版本表」而列出了 schema_migrations
        # 等名字。不排掉自己的話，這項檢查會讀到自己的文字然後回報「找到了」——
        # 一個只因為描述了問題就宣稱問題不存在的檢查。
        check = preflight.check_migration_ledger(ROOT)
        self.assertEqual(check.status, preflight.FAIL)
        self.assertNotIn("preflight.py", str(check.data.get("found", "")))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
