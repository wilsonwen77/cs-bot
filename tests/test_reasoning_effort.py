"""不要讓模型把力氣花在沒人看得到的地方。

2026-09-02 查用量台帳：92 次 DeepSeek 呼叫**全部**有 reasoning token，零例外。

    llm_chitchat   輸出 204 tok，其中思考 180（88%）  2,874ms
    llm_main flash 輸出 350 tok，其中思考 271（77%）  3,804ms
    llm_main pro   輸出 563 tok，其中思考 448（80%）  10,300ms
    llm_rewrite    輸出 608 tok，其中思考 509（84%）  7,627ms

而顧客實際看到的回答中位數只有 43～46 字。回一句「您好，我在」也花 88% 在內部思考。
`_metered_create()` 從來沒傳過任何相關參數，供應商預設是開啟且強度 high。

實測哪個參數真的有用（四種寫法各問同一題）：

    thinking={"type":"disabled"}       SDK 直接 TypeError
    reasoning_effort="minimal"         思考仍有 89 tok，1,912ms — 沒關掉
    extra_body enable_thinking=False   思考仍有 54 tok，1,644ms — 沒關掉
    reasoning_effort="none"            思考 0 tok，890ms（基準 3,230ms）— 有效

走正式 llm.complete_json()、7 題 × 3 輪的 A/B：

    中位 1,898ms → 1,094ms（省 42%）
    p95  2,936ms → 1,317ms（省 55%）
    JSON 解析 21/21 → 21/21   欄位齊全 21/21 → 21/21
    偽造引用 0 → 0            超出範圍正確拒答 6/6 → 6/6

品質在量得到的每個面向都沒有下降。（單輪測試曾出現「關掉之後更正確」的一次觀察，
21 題那輪沒有重現，所以不宣稱品質提升。）
"""
from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import settings  # noqa: E402

LLM_SOURCE = (ROOT / "app" / "llm.py").read_text(encoding="utf-8")
CONFIG_SOURCE = (ROOT / "app" / "config.py").read_text(encoding="utf-8")


class SettingTests(unittest.TestCase):
    def test_the_default_disables_thinking(self):
        self.assertEqual(settings.llm_reasoning_effort, "none")

    def test_it_can_be_turned_back_off_from_the_environment(self):
        """出問題時的唯一退路：設成空值就完全不傳，回到供應商預設。"""
        self.assertIn('_env("LLM_REASONING_EFFORT", "none")', CONFIG_SOURCE)

    def test_an_empty_setting_sends_nothing(self):
        """空字串必須是『不傳這個參數』，不是『傳空字串』——後者會被供應商拒絕。"""
        self.assertIn("if settings.llm_reasoning_effort:", LLM_SOURCE)


class WiringTests(unittest.TestCase):
    def test_the_parameter_reaches_the_provider_call(self):
        start = LLM_SOURCE.index("async def _metered_create")
        block = LLM_SOURCE[start:start + 1800]
        self.assertIn("reasoning_effort", block)
        self.assertIn("_client.chat.completions.create", block)

    def test_an_explicit_caller_value_wins(self):
        """用 setdefault：呼叫端若自己指定強度，設定不該蓋掉它。"""
        self.assertIn('kwargs.setdefault("reasoning_effort"', LLM_SOURCE)

    def test_the_ineffective_spellings_are_written_down(self):
        """三種無效寫法要留在註解裡，否則下一個人會再試一次。"""
        self.assertIn('reasoning_effort="minimal"', LLM_SOURCE)
        self.assertIn("enable_thinking=False", LLM_SOURCE)


class BehaviourTests(unittest.TestCase):
    def test_the_setting_actually_changes_the_outgoing_payload(self):
        """行為驗證：攔住送出去的參數，看設定有沒有真的生效。"""
        import asyncio
        from unittest.mock import AsyncMock, patch
        from uuid import uuid4
        from types import SimpleNamespace
        from app import llm
        from app.usage_ledger import UsageContext

        captured = {}

        async def fake_create(**kwargs):
            captured.clear()
            captured.update(kwargs)
            return SimpleNamespace(
                id="x", model="deepseek-v4-flash", usage=None,
                choices=[SimpleNamespace(finish_reason="stop",
                                         message=SimpleNamespace(content="{}"))])

        usage = UsageContext(object(), 1, uuid4(), subject_kind="admin_preview",
                             subject_id=str(uuid4()))
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))

        for value, expected in (("none", "none"), ("", None)):
            with self.subTest(setting=value or "(空)"):
                with patch.object(llm.settings, "llm_reasoning_effort", value), \
                     patch.object(llm, "_client", fake_client), \
                     patch.object(llm, "begin", AsyncMock(return_value=uuid4())), \
                     patch.object(llm, "mark_dispatched", AsyncMock(return_value=True)), \
                     patch.object(llm, "succeed", AsyncMock(return_value=True)):
                    asyncio.run(llm._metered_create(
                        usage, "llm_main", "deepseek-v4-flash",
                        messages=[{"role": "user", "content": "x"}]))
                self.assertEqual(captured.get("reasoning_effort"), expected)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
