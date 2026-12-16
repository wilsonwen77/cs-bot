"""接手為什麼沒人按：前提條件要講清楚，失敗要說人話。

2026-09-01 實測：60 筆轉真人工單、44 筆未結案，`assigned_at` 全部是 NULL——
上線至今沒有任何一筆被接手過。而 agent_presence 有紀錄，代表有人開過工作台。

根因不是功能壞了：接手需要「選好服務品牌」＋「狀態切成在線」兩個前提，
畫面沒講，失敗時只丟一個像 AGENT_NOT_ACTIVE 的代碼給人看。
"""
from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import admin

ADMIN_SOURCE = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
GUIDE = ROOT / "docs" / "客服工作台操作指引.md"


class ClaimFailureMessageTests(unittest.TestCase):
    def test_every_failure_code_has_a_human_explanation(self):
        # store.claim_handoff 會回這幾種代碼，每一種都要有對應的人話。
        for code in ("AGENT_NOT_ACTIVE", "HANDOFF_ALREADY_CLAIMED", "HANDOFF_UNAVAILABLE"):
            self.assertIn(code, admin.CLAIM_FAILURE_HELP, f"{code} 沒有人話版本")

    def test_explanations_say_what_to_do_not_just_what_went_wrong(self):
        for code, text in admin.CLAIM_FAILURE_HELP.items():
            self.assertGreater(len(text), 25, f"{code} 的說明太短，等於沒解釋")
            has_next_step = any(word in text for word in ("請", "可以", "換一位"))
            self.assertTrue(has_next_step, f"{code} 只說了失敗，沒告訴人下一步：{text}")

    def test_the_not_online_message_names_both_preconditions(self):
        # 這是最常見的失敗，兩個前提都要點名，少講一個就等於沒講。
        text = admin.CLAIM_FAILURE_HELP["AGENT_NOT_ACTIVE"]
        self.assertIn("服務品牌", text)
        self.assertIn("在線", text)

    def test_raw_codes_are_no_longer_thrown_at_the_reader(self):
        start = ADMIN_SOURCE.index("async def claim_handoff")
        body = ADMIN_SOURCE[start:start + 900]
        self.assertNotIn("detail=result", body,
                         "不要把原始錯誤代碼直接丟給客服看")
        self.assertIn("CLAIM_FAILURE_HELP", body)


class ClaimHintTests(unittest.TestCase):
    def test_the_workbench_explains_the_preconditions_in_place(self):
        self.assertIn("claim-precondition", ADMIN_SOURCE)
        self.assertIn("要先切成「在線」才能接手顧客", ADMIN_SOURCE)

    def test_the_hint_hides_itself_once_the_agent_is_online(self):
        # 永遠掛著的提示會變成沒人看的雜訊。
        self.assertIn("function csbotClaimHint", ADMIN_SOURCE)
        self.assertIn("csbotClaimHint(value === 'online')", ADMIN_SOURCE)

    def test_the_hint_starts_hidden_and_is_revealed_by_the_heartbeat(self):
        # 一進頁面就閃一下再消失很吵；預設隱藏，由心跳決定要不要顯示。
        self.assertIn('id="claim-precondition" hidden', ADMIN_SOURCE)


def _claim_button_segment() -> str:
    # 找的是「按鈕」那一段（class='handoff-claim-primary'），不是同名的 CSS 規則
    # （.handoff-claim-primary{...} 先出現在樣式區）。
    i = ADMIN_SOURCE.index("class='handoff-claim-primary'")
    return ADMIN_SOURCE[i:ADMIN_SOURCE.index(">", i) + 1]


class ClaimGateButtonTests(unittest.TestCase):
    """2026-09-24 團隊 核准樣板：接手前提做成跳不過的一步——未上線時按鈕停用，
    不再讓「接手」靜默送出、才在後端 409/401。刻意只看「按鈕那一段」，
    整檔搜字串會被註解或別處的字騙過（D-6／D-13）。"""

    def test_claim_button_is_marked_as_needing_online(self):
        self.assertIn("data-needs-online", _claim_button_segment(),
                      "接手按鈕沒有 data-needs-online，JS 鎖不到它")

    def test_claim_hint_toggles_the_button_disabled_state(self):
        # 只看 csbotClaimHint 這一個函式（起點到下一個「function 」宣告為止）——
        # 2026-10-10：原本取固定 700 字，函式加了 toast 收合邏輯後 button 被擠出視窗而假紅；
        # 改成抓整個函式，既不被別處的字騙到、也不會因函式長大就脆裂。
        start = ADMIN_SOURCE.index("function csbotClaimHint")
        body = ADMIN_SOURCE[start:ADMIN_SOURCE.index("function ", start + 10)]
        self.assertIn("button[data-needs-online]", body, "csbotClaimHint 沒有選到接手按鈕")
        self.assertIn("b.disabled = !ready", body, "csbotClaimHint 沒依上線狀態切換 disabled")

    def test_button_is_not_hardcoded_disabled_in_html(self):
        # 預設 HTML 不寫死 disabled：JS 掛掉時降級成可點、得人話說明，而不是永遠按不了。
        self.assertNotIn("disabled", _claim_button_segment(),
                         "接手按鈕在 HTML 就寫死 disabled；JS 掛掉會永遠按不了")

    def test_two_pane_messaging_layout_is_present(self):
        self.assertIn("ticket-panes", ADMIN_SOURCE, "缺訊息式雙欄容器")
        self.assertIn(".ticket-panes{display:grid", ADMIN_SOURCE, "雙欄沒有用 grid 版面")


class OperatingGuideTests(unittest.TestCase):
    def test_the_guide_exists_and_is_written_for_operators(self):
        self.assertTrue(GUIDE.exists(), "缺少給客服人員看的操作指引")
        text = GUIDE.read_text(encoding="utf-8")
        for topic in ("服務品牌", "在線", "接手這位顧客", "結案"):
            self.assertIn(topic, text, f"指引沒有涵蓋：{topic}")

    def test_the_guide_warns_about_closing_the_tab(self):
        # 關掉分頁 30 秒就被當離線，這件事不講，顧客會莫名其妙被轉去留言。
        text = GUIDE.read_text(encoding="utf-8")
        self.assertIn("30 秒", text)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
