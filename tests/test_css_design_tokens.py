"""V1+V3 設計代幣：把散落的顏色／字級／間距收攏成一套變數。

設計研究實測診斷：60 行 CSS 裡有 7 種字級、14 種 padding、20 幾個寫死顏色，
而 3 個狀態色要背 5 種語意——客服因此無法一眼看出先處理誰。

這組測試守住兩件事：
既有變數名與值不能變（否則已經在用它們的規則會靜默壞掉），
以及新代幣真的被規則使用，而不是宣告完就沒人理。
"""
from __future__ import annotations

import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.admin import CSS

# 這 5 個在代幣化之前就存在，被 .stat/.ticket/.channel 等規則直接引用。
# 值一旦改變，那些規則會在沒有任何測試失敗的情況下換個樣子。
LEGACY_TOKENS = {
    "--ink": "#0f172a",
    "--muted": "#64748b",
    "--line": "#e2e8f0",
    "--brand": "var(--c-teal-600)",  # 2026-09-03 換業務系統青；下游規則照舊靠 --brand 這個名字
    "--panel": "#fff",
}


def _declared(name: str) -> str | None:
    match = re.search(rf"{re.escape(name)}\s*:\s*([^;}}]+)", CSS)
    return match.group(1).strip() if match else None


class LegacyCompatibilityTests(unittest.TestCase):
    def test_pre_existing_tokens_keep_their_exact_values(self):
        for name, expected in LEGACY_TOKENS.items():
            self.assertEqual(_declared(name), expected,
                             f"{name} 的值被改了，既有規則會靜默變樣")


class TokenSystemTests(unittest.TestCase):
    def test_five_distinct_status_colours_exist(self):
        # 等待／完成／危險／資訊／閒置，各自有專屬語意，不再讓紅色同時代表三件事。
        for token in ("--st-wait", "--st-ok", "--st-danger", "--st-info", "--st-idle"):
            self.assertIsNotNone(_declared(token), token)

    def test_status_colours_are_actually_distinct(self):
        values = {t: _declared(t) for t in
                  ("--st-wait", "--st-ok", "--st-danger", "--st-info", "--st-idle")}
        self.assertEqual(len(set(values.values())), 5,
                         f"狀態色必須互不相同，目前：{values}")

    def test_spacing_scale_is_declared_and_used(self):
        for token in ("--s1", "--s2", "--s3", "--s4", "--s5"):
            self.assertIsNotNone(_declared(token), token)
        self.assertGreater(CSS.count("var(--s"), 30, "間距代幣宣告了卻沒被規則使用")

    def test_type_scale_is_declared_and_used(self):
        for token in ("--fs-xs", "--fs-sm", "--fs-md", "--fs-lg", "--fs-metric"):
            self.assertIsNotNone(_declared(token), token)
        self.assertGreater(CSS.count("var(--fs-"), 15, "字級代幣宣告了卻沒被規則使用")

    def test_rules_no_longer_scatter_hardcoded_colours(self):
        # 代幣宣告區塊允許原始色階；後面的規則區塊不該再散落 hex。
        rules = CSS[CSS.index("body{"):]
        leftovers = re.findall(r"#[0-9a-fA-F]{3,6}", rules)
        self.assertLessEqual(len(leftovers), 6,
                             f"規則裡仍有太多寫死顏色：{leftovers}")


class AccessibilityTests(unittest.TestCase):
    def test_focus_outline_survived_the_refactor(self):
        self.assertIn(":focus-visible", CSS)
        self.assertIn("outline:3px", CSS)

    def test_touch_targets_stay_at_least_44px(self):
        # 手機上客服要用手指點，44px 是可觸控的下限。
        self.assertIn("min-height:44px", CSS)

    def test_reduced_motion_is_respected(self):
        self.assertIn("prefers-reduced-motion", CSS)

    def test_mobile_breakpoint_still_present(self):
        self.assertIn("@media(max-width:720px)", CSS)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
