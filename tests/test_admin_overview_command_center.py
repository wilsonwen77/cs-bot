"""總覽＝指揮中心：回答「今天要處理什麼」，不是「系統裡有幾個品牌」。

2026-09-03 對齊業務系統 DashboardPage 的節奏（Codex 四軸評審退修後採納版）：
問候頭 → 顧客摘要薄卡 → 行動型 KPI（皆可點）→ 預警中心＋快捷動作。
權限（Codex Major）：總覽放進營運數字後必須套 tenant 範圍，
基礎設施級訊號（provider）只給全域 admin。
"""
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.admin import _overview_alerts

ADMIN = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")


def _alerts(**kw):
    base = dict(pending=0, oldest_open_hours=0.0, agents_online=1, service_open=True,
                pending_reviews=0, provider_failed=0, provider_stuck=0,
                broken_channels=0, today_conversations=5, week_conversations=50,
                local_hour=14, infra_visible=True)
    base.update(kw)
    return _overview_alerts(**base)


class OverviewAlertTests(unittest.TestCase):
    def test_quiet_day_has_no_alerts(self):
        self.assertEqual(_alerts(), [])

    def test_fresh_pending_ticket_is_amber(self):
        rows = _alerts(pending=2, oldest_open_hours=3.0)
        self.assertEqual(rows[0][0], "amber")
        self.assertEqual(rows[0][3], "/admin/handoffs")

    def test_day_old_ticket_turns_red(self):
        self.assertEqual(_alerts(pending=1, oldest_open_hours=25.0)[0][0], "red")

    def test_no_agent_during_service_hours_is_red(self):
        rows = _alerts(agents_online=0)
        self.assertTrue(any(r[0] == "red" and "沒有任何客服在線" in r[1] for r in rows))

    def test_no_agent_outside_service_hours_is_fine(self):
        self.assertEqual(_alerts(agents_online=0, service_open=False), [])

    def test_silent_afternoon_with_history_flags_the_entrance(self):
        rows = _alerts(today_conversations=0, week_conversations=50, local_hour=13)
        self.assertTrue(any("入口可能壞了" in r[1] for r in rows))

    def test_silent_morning_is_not_yet_a_problem(self):
        self.assertEqual(_alerts(today_conversations=0, local_hour=9), [])

    def test_provider_trouble_is_hidden_from_non_admin(self):
        # 基礎設施數字是跨品牌的；非全域角色看不到（Codex 權限評審）。
        self.assertEqual(_alerts(provider_failed=3, infra_visible=False), [])
        self.assertEqual(len(_alerts(provider_failed=3, infra_visible=True)), 1)

    def test_red_rows_sort_before_amber(self):
        rows = _alerts(pending=1, oldest_open_hours=2.0, agents_online=0)
        self.assertEqual([r[0] for r in rows], ["red", "amber"])


class OverviewSourceTests(unittest.TestCase):
    def test_the_page_reads_in_command_center_order(self):
        # 2026-10-05 首頁改版後的閱讀順序：
        # 問候頭 → KPI → 警示帶(系統狀態/營運待辦兩區) → 今日顧客薄卡 → 預警中心 → 快捷動作 → 設定區(折疊)。
        # 只掃總覽頁主體：CSS 區塊裡同名 class 的宣告順序不代表閱讀順序。
        body = ADMIN[ADMIN.index('return _page("總覽"'):]
        order = ["hero-head", "stats kpi-row", "band_html", "slim-link",
                 "預警中心", "快捷動作", "設定區"]
        idx = [body.index(m) for m in order]
        self.assertEqual(idx, sorted(idx), "指揮中心的閱讀順序被打亂了")

    def test_every_kpi_is_a_link(self):
        for href in ["/admin/conversations", "/admin/handoffs", "/admin/knowledge", "/admin/gaps"]:
            self.assertIn(f"'{href}')", ADMIN)
        self.assertIn("class='stat kpi'", ADMIN)

    def test_dashboard_queries_are_tenant_scoped(self):
        # Codex Major：非全域 admin 不能看到別家品牌的彙總數字。
        self.assertIn('scope = None if actor.role == "admin" else sorted(actor.tenant_ids)', ADMIN)
        self.assertGreaterEqual(ADMIN.count("$1::int[] IS NULL OR"), 8)

    def test_true_gap_kpi_reuses_the_noise_filter(self):
        self.assertIn("NOT (g.handoff_reason = ANY($2))", ADMIN)

    def test_channel_check_covers_secret_and_token(self):
        self.assertIn("(c.credentials ? 'channel_secret') AND (c.credentials ? 'channel_token')", ADMIN)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
