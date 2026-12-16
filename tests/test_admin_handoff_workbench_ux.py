from pathlib import Path
import unittest


ADMIN = (Path(__file__).parents[1] / "app" / "admin.py").read_text(encoding="utf-8")


class AdminHandoffWorkbenchUXTests(unittest.TestCase):
    def test_workbench_has_visible_status_and_service_posture(self):
        for text in (
            "等待接手",
            "我正在處理",
            "尚未結案",
            "服務姿態",
            "在線：",
            "忙碌：",
            "離線：",
            "不要承諾立即服務",
        ):
            self.assertIn(text, ADMIN)

    def test_new_handoff_notification_is_not_audio_only(self):
        self.assertIn("handoff-live-alert", ADMIN)
        self.assertIn('role="status"', ADMIN)
        self.assertIn('aria-live="polite"', ADMIN)
        self.assertIn("啟用蜂鳴與語音通知", ADMIN)
        self.assertIn("您有一個顧客留言", ADMIN)
        self.assertIn("有新的顧客留言進來", ADMIN)

    def test_reply_panel_guides_human_agent_and_can_return_to_bot(self):
        for text in (
            "回覆節奏",
            "先安撫，再回答",
            "資料不足時一次只問一件事",
            "已接手",
            "追問需求",
            "忙線留言",
            # 2026-09-22 起送出鈕文案改為「立即傳送回覆」（直接回覆顧客）。
            "立即傳送回覆",
            "結案並切回智能客服",
        ):
            self.assertIn(text, ADMIN)
        self.assertIn("data-template=", ADMIN)
        self.assertIn("textarea[name=\"message\"]", ADMIN)

    def test_workbench_keeps_accessible_mobile_layout_hooks(self):
        for css in (
            ".workbench-hero",
            ".workbench-alert",
            ".quick-reply",
            ".reply-guidance",
            ".ticket.mine",
            # 2026-09-03 總覽的 overview-grid 加入同一條 1100px 堆疊規則；
            # 這裡盯「工作台兩格線仍會堆疊」，選擇器清單允許擴充
            # （語意驗證在 test_workbench_layout.py::TabletBandTests）。
            ".support-grid,.workbench-hero,.overview-grid{grid-template-columns:1fr}",
        ):
            self.assertIn(css, ADMIN)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
