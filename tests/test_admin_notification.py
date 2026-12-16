from pathlib import Path
import unittest

ADMIN = (Path(__file__).parents[1] / "app" / "admin.py").read_text(encoding="utf-8")


class AdminNotificationTests(unittest.TestCase):
    def test_human_reply_workbench_exists(self):
        self.assertIn('/handoffs/{handoff_id}/reply', ADMIN)
        self.assertIn('save_human_reply', ADMIN)
        self.assertIn('line_push', ADMIN)
        self.assertIn('線上客服工作台', ADMIN)
    def test_voice_speaks_once_per_load_not_three_times(self):
        # 舊版連唸三遍約 6 秒且無法中斷，兩張工單同時進來還會排隊疊加。
        # 現在改成本次載入只唸一次，這個測試釘住的是「不會再唸三遍」。
        self.assertIn("enable-voice", ADMIN)
        self.assertNotIn("for (let i = 0; i < 3; i++)", ADMIN)
        self.assertIn("csbotSpokeOnce", ADMIN)
        self.assertIn("您有一個顧客留言", ADMIN)
        self.assertIn("SpeechSynthesisUtterance", ADMIN)

    def test_alert_tone_is_synthesised_three_short_tones_without_external_asset(self):
        # 後台是伺服器直出 HTML，沒有靜態資源管線，提示音只能用 Web Audio 合成。
        # 三短音（880→660→880）是本輪更清楚但仍短促的提醒。
        self.assertIn("csbotBeep", ADMIN)
        self.assertIn("[[880, 0], [660, 0.22], [880, 0.44]]", ADMIN)
        self.assertIn("exponentialRampToValueAtTime", ADMIN)
        self.assertNotIn("new AudioCtx()", ADMIN)

    def test_poll_is_authenticated_and_announces_on_new_ticket_id(self):
        # 只比未結案總數的話，同一輪結掉一張又進來一張，總數不變、新顧客被靜默漏接。
        # 工單編號只增不減，用它比對才抓得到。
        self.assertIn('/handoffs/open-count', ADMIN)
        self.assertIn("if not _authed(csbot_admin)", ADMIN)
        self.assertNotIn("data.open_count > lastCount", ADMIN)
        self.assertIn("const unseen = maxId > csbotSeenId;", ADMIN)
        self.assertIn("10000", ADMIN)

    def test_presence_heartbeat_and_claim_controls_exist(self):
        for marker in ("/presence/heartbeat", "agent-presence-select", "AGENT_COOKIE",
                       "online", "busy", "offline", "/claim", "HANDOFF_NOT_OWNED"):
            self.assertIn(marker, ADMIN)
        self.assertIn("httponly=True", ADMIN)
        self.assertIn("|| 'offline'", ADMIN)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
