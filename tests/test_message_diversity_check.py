"""偵測「有機器在打顧客端點」。

2026-08-26 到 09-01，隧道守門狗每分鐘打一次顧客聊天端點來證明隧道還活著，
每打一次就生一段對話。累積下來：

    「選單」重複 8,723 次，佔全部顧客訊息的 84%
    全庫 12,835 段對話裡有 9,382 段是它產生的（73%）
    每小時整整 60 筆，時間戳規律到不可能是人

代價不是硬碟空間，是**所有統計都失真**——今日對話量、轉真人比例、
知識缺口排行，每個數字都被稀釋。而且整整六天沒有任何地方會叫。

守門狗已改成打 /health/tunnel（commit 28b6db4，2026-09-01 13:16，
最後一筆污染是 13:12）。這組測試守的不是那支腳本，是下一支：
任何人再把監控指向顧客端點，隔天的健康檢查就會叫。
"""
from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from daily_health_check import CRIT, OK, WARN, judge_message_diversity  # noqa: E402

WATCHDOG = (ROOT / "scripts" / "ut-tunnel-watchdog.ps1").read_text(encoding="utf-8")


class DiversityJudgementTests(unittest.TestCase):
    def test_the_real_incident_would_have_been_caught(self):
        """拿當時的真實數字餵進去：8,723 / 10,345 = 84%。"""
        check = judge_message_diversity("選單", 8723, 10345)
        self.assertEqual(check.status, CRIT)
        self.assertIn("84%", check.detail)
        self.assertIn("選單", check.detail)

    def test_it_says_what_to_do_not_just_that_something_is_wrong(self):
        check = judge_message_diversity("選單", 8723, 10345)
        self.assertIn("/health/tunnel", check.advice)
        self.assertIn("清掉", check.advice)

    def test_normal_traffic_passes(self):
        """清乾淨之後最常見的是「產品」86 次，佔比個位數。"""
        check = judge_message_diversity("產品", 86, 3900)
        self.assertEqual(check.status, OK)

    def test_a_concentrated_but_plausible_day_only_warns(self):
        # 活動導流可能讓一句話衝到兩成，那值得看一眼但不是壞掉。
        check = judge_message_diversity("報名活動", 250, 1000)
        self.assertEqual(check.status, WARN)

    def test_a_quiet_day_is_not_judged(self):
        """訊息太少時，一句佔一半是正常的，不該叫。"""
        check = judge_message_diversity("你好", 20, 30)
        self.assertEqual(check.status, OK)
        self.assertIn("樣本太少", check.detail)

    def test_zero_messages_does_not_divide_by_zero(self):
        check = judge_message_diversity("", 0, 0)
        self.assertEqual(check.status, OK)


class WatchdogMustNotUseAConversationEndpointTests(unittest.TestCase):
    """守門狗只能打健康檢查端點，不能打會產生對話的端點。"""

    def test_the_probe_targets_the_health_endpoint(self):
        self.assertIn("/health/tunnel", WATCHDOG)

    def test_the_probe_does_not_post_to_the_chat_api(self):
        for forbidden in ("/api/chat", "/chat/quick", "選單"):
            self.assertNotIn(forbidden, WATCHDOG,
                             f"守門狗又指向 {forbidden}——健康檢查不該產生對話紀錄")

    def test_the_reason_is_written_down_where_the_next_person_will_look(self):
        # 沒有理由的話，下一個人會覺得「打聊天端點才是真的端到端」而改回去。
        self.assertIn("not a health probe", WATCHDOG)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
