from __future__ import annotations

import importlib
import os
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class LlmConfigEnvTests(unittest.TestCase):
    def test_project_dotenv_is_loaded_for_cli_imports(self):
        if not (ROOT / ".env").exists():
            self.skipTest("project .env is not present")
        env = os.environ.copy()
        for key in ("LLM_API_KEY", "DEEPSEEK_API_KEY", "LLM_BASE_URL"):
            env.pop(key, None)
        code = (
            "from app.config import settings; "
            "assert settings.llm_base_url.startswith('https://api.deepseek.com'); "
            "assert settings.llm_api_key and settings.llm_api_key != 'unset'; "
            "print('DOTENV_LOADED')"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DOTENV_LOADED", result.stdout)

    def test_deepseek_api_key_alias_is_supported(self):
        import app.config as config

        old_llm = os.environ.get("LLM_API_KEY")
        old_deepseek = os.environ.get("DEEPSEEK_API_KEY")
        try:
            os.environ["LLM_API_KEY"] = ""
            os.environ["DEEPSEEK_API_KEY"] = "sk-test-alias-key"
            reloaded = importlib.reload(config)
            self.assertEqual(reloaded.settings.llm_api_key, "sk-test-alias-key")
        finally:
            if old_llm is None:
                os.environ.pop("LLM_API_KEY", None)
            else:
                os.environ["LLM_API_KEY"] = old_llm
            if old_deepseek is None:
                os.environ.pop("DEEPSEEK_API_KEY", None)
            else:
                os.environ["DEEPSEEK_API_KEY"] = old_deepseek
            importlib.reload(config)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
