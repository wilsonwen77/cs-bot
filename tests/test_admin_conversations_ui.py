"""LINE-like conversation inbox/detail UI contracts."""
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
ADMIN = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")


class ConversationUiContracts(unittest.TestCase):
    def test_inbox_has_a_clear_conversation_surface(self):
        self.assertIn("conversation-list-card", ADMIN)
        self.assertIn("對話收件匣", ADMIN)
        self.assertIn("conversation-list-table", ADMIN)
        self.assertIn("aria-label=\"顧客對話收件匣\"", ADMIN)

    def test_detail_uses_role_separated_bubbles(self):
        for marker in ("conversation-thread", "conversation-message", "conversation-bubble",
                       "conversation-content", "conversation-avatar"):
            self.assertIn(marker, ADMIN)
        self.assertIn("role_class = \"customer\"", ADMIN)
        self.assertIn("route == \"human-agent\"", ADMIN)
        self.assertIn("完整顧客／客服對話", ADMIN)

    def test_detail_reply_is_available_anytime_for_logged_in_agent(self):
        """2026-10-19 團隊：對話頁可隨時回覆、無工單自動建、未接手自動接手。
        （前身 test_detail_reply_is_available_only_for_owned_open_handoff
        的「只能回我接手的工單」契約已被 團隊 2026-10-19 推翻）"""
        self.assertIn("latest_handoff", ADMIN)
        self.assertIn("can_reply = bool(current_session)", ADMIN)
        self.assertIn("/admin/conversations/{conversation_id}/reply", ADMIN)
        self.assertIn("人工客服處理中", ADMIN)

    def test_reply_route_covers_conversation_level(self):
        """新 route 包辦建單＋接手＋回覆（舊的 /handoffs/{id}/reply 保留但不是主入口）。"""
        self.assertIn("@router.post(\"/conversations/{conversation_id}/reply\")", ADMIN)
        self.assertIn("@router.post(\"/handoffs/{handoff_id}/reply\")", ADMIN)

    def test_visual_contract_keeps_keyboard_and_mobile_basics(self):
        self.assertIn("min-height:44px", ADMIN)
        self.assertIn("@media(max-width:720px)", ADMIN)
        self.assertIn("conversation-composer", ADMIN)

    def test_line_spacing_contract_keeps_compact_list_and_bubbles(self):
        """2026-10-19 團隊：對話氣泡字小、間距壓窄、不浪費空間。
        （舊的 gap:10px、padding:10px 14px、18px border-radius 已被 團隊 2026-10-19 要求壓窄）"""
        self.assertIn(".conversation-list-table th,.conversation-list-table td{padding:10px 14px}", ADMIN)
        # 新契約：gap 5、padding 6×8、bubble padding 5×10、font-size var(--fs-sm)
        self.assertIn("gap:5px;padding:6px 8px 10px", ADMIN)
        self.assertIn("padding:5px 10px", ADMIN)
        self.assertIn("min-height:72px", ADMIN)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
