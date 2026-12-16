# -*- coding: utf-8 -*-
"""每日健檢的結論要抵達人，而且「沒跑」不能長得像「沒問題」。

2026-09-07 盤點：健檢排程連續六天報 WARN/CRIT，沒有任何一條被人看到；
09-05 那天它報過「正式站連不上、資料庫拒絕連線」。排程沒壞，壞的是回報迴路。

這一檔守的是那條迴路的最後一段：報告 → 給人看的一段話。
重點在**三種狀態**（正常／有問題／沒在跑），而不是兩種——
只分「有沒有問題」的話，健檢自己死掉會變成畫面上一片安靜。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import health_banner  # noqa: E402

NOW = datetime(2026, 9, 7, 9, 0, tzinfo=timezone.utc)


def _report(status="ok", checks=(), *, when=None, counts=None):
    return {
        "generated_at": (when or (NOW - timedelta(hours=1))).isoformat(),
        "overall": {"status": status, "counts": counts or {}},
        "checks": list(checks),
    }


class SilenceOnlyWhenTrulyFineTests(unittest.TestCase):
    def test_a_fresh_all_green_report_shows_nothing(self):
        """全綠就不要製造噪音——每天一條「一切正常」會訓練人忽略這個位置。"""
        self.assertIsNone(health_banner.summarise(_report("ok"), now=NOW))

    def test_a_missing_report_is_not_silence(self):
        """讀不到報告≠沒問題。這是整支模組存在的理由。

        排程死掉時，如果這裡回 None，畫面上會跟「一切正常」一模一樣——
        而 2026-09-07 的實況正是「健檢在跑但沒人看」，下一步就是「健檢不跑也沒人知道」。
        """
        banner = health_banner.summarise(None, now=NOW)
        self.assertIsNotNone(banner, "讀不到報告卻什麼都不顯示，等於把健檢的死亡藏起來")
        self.assertEqual("stale", banner.level)
        self.assertIn("沒有留下任何報告", banner.headline)

    def test_an_old_report_says_nobody_is_checking(self):
        stale = _report("ok", when=NOW - timedelta(hours=40))
        banner = health_banner.summarise(stale, now=NOW)
        self.assertIsNotNone(banner, "40 小時前的全綠報告被當成現在也全綠")
        self.assertEqual("stale", banner.level)
        self.assertIn("沒有人在檢查", " ".join(banner.lines))

    def test_a_report_with_no_timestamp_is_treated_as_stale(self):
        broken = {"overall": {"status": "ok"}, "checks": []}
        banner = health_banner.summarise(broken, now=NOW)
        self.assertEqual("stale", banner.level,
                         "沒有時間戳的報告無法判斷新舊，不能當成新鮮的全綠")

    def test_a_report_just_inside_the_window_still_counts_as_fresh(self):
        """邊界：35 小時仍算新鮮，36 小時才算沒跑。

        沒有這一條的話，把門檻改成 1 小時也會綠，而那會讓每天一次的排程
        永遠顯示 stale。
        """
        self.assertIsNone(
            health_banner.summarise(_report("ok", when=NOW - timedelta(hours=35)), now=NOW))


class ProblemsReachThePersonTests(unittest.TestCase):
    def test_warnings_are_shown_with_their_own_words(self):
        report = _report("warn", counts={"ok": 13, "warn": 2, "crit": 0}, checks=[
            {"name": "handoff", "status": "warn", "detail": "60 張工單裡只有 1 張被接手（2%）。"},
            {"name": "presence", "status": "warn", "detail": "殭屍 presence 11 筆。"},
        ])
        banner = health_banner.summarise(report, now=NOW)
        self.assertEqual("warn", banner.level)
        joined = " ".join(banner.lines)
        self.assertIn("只有 1 張被接手", joined,
                      "健檢自己寫的那句話被吃掉了，剩下的摘要說不出發生什麼事")
        self.assertIn("殭屍 presence", joined)

    def test_critical_items_come_first(self):
        """嚴重的排前面：看的人只讀第一行時，讀到的要是最壞的那件事。"""
        report = _report("crit", counts={"ok": 1, "warn": 1, "crit": 1}, checks=[
            {"name": "presence", "status": "warn", "detail": "殭屍 presence。"},
            {"name": "site", "status": "crit", "detail": "正式站 /health 連不上。"},
        ])
        banner = health_banner.summarise(report, now=NOW)
        self.assertEqual("crit", banner.level)
        self.assertIn("連不上", banner.lines[0],
                      f"最嚴重的那項沒有排在第一行：{banner.lines}")

    def test_a_bad_report_that_lists_nothing_still_says_so(self):
        """拒絕面：說有問題卻列不出是哪一項時，不能顯示成空白橫幅。"""
        banner = health_banner.summarise(_report("crit", checks=[]), now=NOW)
        self.assertTrue(banner.lines and banner.lines[0].strip(),
                        "橫幅出現了但一個字都沒有，看的人不知道要做什麼")


class ReadingTheFileNeverBreaksThePageTests(unittest.TestCase):
    def test_an_unreadable_report_returns_none_rather_than_raising(self):
        """後台總覽不能因為健檢報告壞掉就打不開。

        但回 None 之後由 summarise 變成 stale 橫幅——**吞掉例外，不吞掉事實**。
        """
        missing = ROOT / ".tmp-health-banner-nonexistent"
        self.assertIsNone(health_banner.read_latest(missing))
        self.assertEqual("stale",
                         health_banner.summarise(health_banner.read_latest(missing),
                                                 now=NOW).level)


class TheProductionCallTakesNoArgumentTests(unittest.TestCase):
    """正式站唯一的呼叫點是 `health_banner.read_latest()`——**不帶任何參數**。

    上面每一條都自己傳路徑，所以 2026-09-07 到 09-18 那條「相對於 cwd」的綁定從來沒有
    被測過：排程寫主樹、正式站的 cwd 是 D:/cs-bot-runtime，橫幅恆亮「沒有任何報告」
    整整 11 天。這一組刻意用正式站的呼叫方式：換到某個目錄當 cwd，然後什麼都不傳。

    「排程寫的那個目錄」＝「正式站 cwd ＋ REPORT_PATH」這半段由
    tests/test_install_health_schedule.py 用兩支 PowerShell 的參數預設值釘住；
    兩半合起來才是完整的綁定。
    """

    def setUp(self):
        self._previous_cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._previous_cwd)
        self._tmp.cleanup()

    def test_no_argument_reads_the_report_under_the_current_directory(self):
        report = pathlib.Path(self._tmp.name) / health_banner.REPORT_PATH
        report.parent.mkdir(parents=True)
        report.write_text(json.dumps(_report("warn", [
            {"key": "handoff_claim_rate", "status": "warn", "detail": "接手率偏低"}])), encoding="utf-8")
        found = health_banner.read_latest()
        self.assertIsNotNone(found, "cwd 底下明明有報告，不帶參數卻讀不到——正式站就是這樣恆亮了 11 天")
        self.assertEqual("warn", found["overall"]["status"])

    def test_no_argument_and_nothing_under_the_current_directory_is_stale_not_silence(self):
        self.assertIsNone(health_banner.read_latest())
        self.assertEqual("stale", health_banner.summarise(health_banner.read_latest(), now=NOW).level)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
