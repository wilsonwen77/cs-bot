from __future__ import annotations

import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "bin" / "start-ut-cs-bot.ps1"


class StartupRuntimeNormalizationTests(unittest.TestCase):
    def test_startup_defaults_to_clean_runtime_worktree(self) -> None:
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn('[string]$ProjectRoot = "D:\\cs-bot-runtime"', text)
        self.assertIn('[string]$VenvRoot = "D:\\cs-bot"', text)
        self.assertIn('Join-Path $VenvRoot ".venv\\Scripts\\python.exe"', text)
        self.assertIn("-WorkingDirectory $ProjectRoot", text)

    def test_startup_guards_runtime_and_secret_handling(self) -> None:
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("RUNTIME_ROOT_NOT_FOUND", text)
        self.assertIn("ENV_NOT_FOUND", text)
        self.assertIn("SymbolicLink", text)
        self.assertNotIn("Get-Content", text)
        self.assertNotIn("LINE_CHANNEL", text)
        self.assertNotIn("DEEPSEEK", text)

    def test_startup_keeps_existing_listener_safe(self) -> None:
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("PORT_${Port}_ALREADY_LISTENING", text)
        self.assertIn("no action taken", text)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
