"""Direct-reply and complete-transcript UI contracts."""
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
ADMIN = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")


class HandoffDirectReplyUiContracts(unittest.TestCase):
    def test_handoff_has_prominent_direct_reply_panel(self):
        self.assertIn("handoff-reply-panel handoff-direct-reply", ADMIN)
        self.assertIn("直接回覆顧客", ADMIN)
        self.assertIn("立即傳送回覆", ADMIN)

    def test_handoff_shows_complete_transcript_without_fixed_truncation(self):
        # 2026-09-29：移除原 assertNotIn('...[:1600]...') 負向源碼斷言。
        # guard_quality 正確擋下這種「斷言某段程式碼不在源碼字串裡」的脆弱護欄；
        # 「逐字稿不截斷」的實質契約已由 test_handoff_alert_history_ui.py 的
        # test_ticket_has_complete_history_and_primary_action 用實際 render 行為證明
        # （完整 2000 字全數保留），此處保留正向斷言確認採用不截斷的渲染形式即可。
        self.assertIn("完整對話紀錄", ADMIN)
        self.assertIn("class='handoff-transcript'", ADMIN)
        # 2026-10-16 團隊 全 A Q4：transcript 改走氣泡 helper、保留「不截斷」契約。
        self.assertIn("_handoff_bubbles(transcript_raw)", ADMIN)

    def test_unassigned_handoff_has_clear_next_action(self):
        self.assertIn("handoff-claim-primary", ADMIN)
        self.assertIn("接手後直接回覆", ADMIN)

    def test_conversation_detail_uses_same_reply_label(self):
        self.assertIn("class='conversation-composer handoff-direct-reply'", ADMIN)
        # 2026-10-19 團隊：form 改指 /admin/conversations/{id}/reply（可隨時回覆、無工單自動建）
        self.assertIn("action='/admin/conversations/{conversation_id}/reply'", ADMIN)


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
