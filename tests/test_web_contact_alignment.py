from pathlib import Path
import unittest

ROOT = Path(__file__).parents[1]
WEB = (ROOT / "app" / "channels" / "web_channel.py").read_text(encoding="utf-8")
WIDGET = (ROOT / "web" / "widget.html").read_text(encoding="utf-8")


class WebContactAlignmentTests(unittest.TestCase):
    def test_name_is_optional_but_contact_issue_and_consent_are_enforced(self):
        self.assertIn('name: str = ""', WEB)
        self.assertIn('detail="Email 或電話至少填一項"', WEB)
        self.assertIn('detail="請簡單說明希望客服協助的問題"', WEB)
        self.assertIn('detail="請先同意客服聯絡"', WEB)
        self.assertNotIn('!payload.name ||', WIDGET)

    def test_transcript_has_normalized_summary_fields(self):
        self.assertIn('f"姓名：{req.name.strip() or \'未填\'}"', WEB)
        self.assertIn('f"聯絡方式：{req.email.strip() or req.phone.strip()}"', WEB)
        self.assertIn('f"問題：{req.issue.strip()}"', WEB)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
