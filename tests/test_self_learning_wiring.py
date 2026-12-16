"""智慧學習從分析到畫面，中間斷了兩處（2026-09-04 巡查）。

兩個 bug 疊在一起，剛好互相遮掩：

  1. `scripts/run_self_learning.py` 的查詢用 $1、$2、$4，$3 是某次拿掉 OFFSET
     之後留下的空號，呼叫端卻照樣傳四個參數。Postgres 推不出一個沒被引用的
     參數是什麼型別，每次呼叫都拋 IndeterminateDatatypeError——分析死在第一
     個查詢，一筆候選都產不出來。

  2. `admin._SELF_LEARNING_ISSUE_LABELS` 只有六個分類、照 Roadmap 寫的，而
     分析器實際會吐十六種。對不到的會走 `.get(key, key)`，把英文 key 直接
     印在客服畫面上。

第 1 個讓第 2 個永遠不會被看見：頁面從來沒載到過資料，所以沒人發現標籤是錯的。
這也是為什麼「後台看得到候選」這條驗收，用肉眼看畫面是驗不出來的——
空狀態跟「分析壞了」長得一模一樣。
"""
from __future__ import annotations

import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
RUNNER = (ROOT / "scripts" / "run_self_learning.py").read_text(encoding="utf-8")
ANALYZER = (ROOT / "app" / "self_learning.py").read_text(encoding="utf-8")
ADMIN = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")


def analyzer_issue_types() -> set[str]:
    """分析器實際會產生的 issue_type。"""
    found = set(re.findall(r'_candidate\(\s*turn\s*,\s*"([a-z_]+)"', ANALYZER))
    found |= set(re.findall(r'issue_type\s*=\s*"([a-z_]+)"', ANALYZER))
    return found


def admin_issue_labels() -> dict[str, str]:
    block = re.search(r"_SELF_LEARNING_ISSUE_LABELS = \{(.*?)\n\}", ADMIN, re.S).group(1)
    return dict(re.findall(r'"([a-z_]+)":\s*"([^"]+)"', block))


class QueryParameterTests(unittest.TestCase):
    def test_every_placeholder_in_the_query_is_actually_used(self):
        """$1..$N 必須連號。

        Postgres 對「宣告了卻沒被引用」的參數不會客氣：它無從推論型別，
        整個 prepare 就失敗。錯誤訊息說的是型別，真正的原因是編號有洞。
        """
        sql = re.search(r'READ_ONLY_SQL = """(.*?)"""', RUNNER, re.S).group(1)
        used = {int(n) for n in re.findall(r"\$(\d+)", sql)}
        self.assertTrue(used, "查詢裡一個參數都沒有，錨點抓錯了")
        self.assertEqual(
            used, set(range(1, max(used) + 1)),
            f"參數編號有洞：用到的是 {sorted(used)}，中間缺的那些會讓 Postgres "
            f"拋 IndeterminateDatatypeError")

    def test_the_call_passes_exactly_as_many_arguments_as_the_query_takes(self):
        sql = re.search(r'READ_ONLY_SQL = """(.*?)"""', RUNNER, re.S).group(1)
        highest = max(int(n) for n in re.findall(r"\$(\d+)", sql))
        call = re.search(r"conn\.fetch\(READ_ONLY_SQL([^)]*)\)", RUNNER).group(1)
        passed = [a.strip() for a in call.split(",") if a.strip()]
        self.assertEqual(
            len(passed), highest,
            f"查詢要 {highest} 個參數，呼叫端給了 {len(passed)} 個：{passed}")


class IssueLabelTests(unittest.TestCase):
    def test_every_issue_the_analyzer_produces_has_a_chinese_label(self):
        """客服看到的應該是「沒給下一步」，不是 next_step_unclear。"""
        missing = sorted(analyzer_issue_types() - set(admin_issue_labels()))
        self.assertEqual(
            [], missing,
            f"這些分析結果會以英文 key 顯示在畫面上：{missing}")

    def test_there_are_no_labels_for_issues_that_can_never_appear(self):
        """死標籤比缺標籤更難查。

        它讓人以為某個分類已經實作了——原本表裡的 customer_frustration 與
        form_flow_break 就是這樣：規劃文件裡有，分析器裡沒有，
        於是「六類都做好了」看起來成立，實際上一類都跑不出來。
        """
        stale = sorted(set(admin_issue_labels()) - analyzer_issue_types())
        self.assertEqual(
            [], stale,
            f"這些標籤對應的分類分析器不會產生，是規格與實作的漂移：{stale}")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
