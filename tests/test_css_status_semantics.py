"""V2 狀態色語意：一個顏色只代表一件事。

設計研究抓到的核心問題：3 個顏色扛 5 種語意，而且互相矛盾——
同一張工單，左框琥珀說「等待中」、卡內標籤卻是紅色說「出事了」；
紅色同時代表真故障（沒設 ADMIN_TOKEN）與中性提醒（尚未建立保存期限）；
綠色又被拿去表示「你在這一頁」。結果顏色失去掃視價值，
客服必須逐字讀才知道先處理誰——這就是 團隊 說「不夠人性化」的技術根源。

這組測試把「哪個字該配哪個顏色」變成機器可驗的規則。
"""
from __future__ import annotations

import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ADMIN_SOURCE = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")

# 紅色（warn）只留給「真的出事了、需要人介入修」的情況。
# 中性提醒、等待中、選中狀態都不該用紅色，否則紅色會失去警示力。
RED_IS_ONLY_FOR = (
    "全部過期", "心跳中斷", "尚未設定 ADMIN_TOKEN",
    "產生失敗", "失敗", "錯誤", "無法",
)

# 這些字眼曾經被錯配成紅色，屬於「等待」或「中性事實」，不是故障。
MUST_NOT_BE_RED = (
    "件待處理", "等待客服接手", "曾轉人工",
    "尚未建立自動保存期限", "尚未保存供應商回傳的 Token 用量",
)


def _pill_spans():
    """抓出所有 pill 標籤與它的 class 與文字。"""
    pattern = re.compile(r"""class=['"]pill([^'"]*)['"][^>]*>([^<]{1,60})""")
    return [(m.group(1).strip(), m.group(2).strip()) for m in pattern.finditer(ADMIN_SOURCE)]


class StatusColourSemanticsTests(unittest.TestCase):
    def test_red_is_not_used_for_waiting_or_neutral_facts(self):
        offenders = []
        for classes, text in _pill_spans():
            if "warn" not in classes:
                continue
            for phrase in MUST_NOT_BE_RED:
                if phrase in text:
                    offenders.append((phrase, text[:40]))
        self.assertEqual(
            offenders, [],
            "紅色只該代表真的出事了。這些是等待或中性事實，配紅色會讓客服看不出"
            f"真正該緊張的是哪一件：{offenders}",
        )

    def test_waiting_states_use_the_amber_waiting_colour(self):
        # 「等待接手」是本系統最重要的待辦訊號，必須有專屬顏色。
        waiting = [text for classes, text in _pill_spans()
                   if "wait" in classes and "等待客服接手" in text]
        self.assertTrue(waiting, "『等待客服接手』必須用等待色，那是客服最該先看的狀態")

    def test_selection_does_not_borrow_a_status_colour(self):
        # 「你在這一頁」不是工單狀態。它若佔用綠色，綠色就同時代表
        # 「已完成」和「你在這裡」，掃視立刻失效。
        self.assertIn(".pill.sel{", ADMIN_SOURCE, "選中狀態需要自己的樣式")
        selected_using_ok = re.search(
            r"""if key == (?:period|range_key) else""", ADMIN_SOURCE)
        self.assertIsNotNone(selected_using_ok)
        tab_lines = [line for line in ADMIN_SOURCE.splitlines()
                     if "if key ==" in line and "pill" in line]
        for line in tab_lines:
            self.assertNotIn('pill ok', line,
                             f"分頁選中狀態不可borrow綠色（已完成）：{line.strip()[:80]}")

    def test_in_progress_is_distinguishable_from_completed(self):
        # 「我正在服務」與「已處理」若同色，客服分不出還要不要回。
        in_progress = [classes for classes, text in _pill_spans() if "我正在服務" in text]
        completed = [classes for classes, text in _pill_spans() if "已處理" in text]
        self.assertTrue(in_progress and completed)
        self.assertTrue(
            all("ok" not in c for c in in_progress),
            "『我正在服務』不可與『已處理』同為綠色——一個還要回、一個不用",
        )

    def test_every_status_colour_class_exists_in_css(self):
        from app.admin import CSS
        used = {c.strip() for classes, _ in _pill_spans()
                for c in classes.split() if c.strip()
                # 排除 f-string 佔位符（例如 JS 模板裡的 ${pill}），那不是 class 名
                and not c.startswith("{") and not c.startswith("$")}
        self.assertTrue(used, "掃不到任何 pill class，掃描邏輯可能失效了")
        for cls in used:
            self.assertIn(f".{cls}", CSS, f"用了 pill {cls} 但 CSS 沒有定義它")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
