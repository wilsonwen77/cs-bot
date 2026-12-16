"""gate 的 xdist worker 上限：假紅的根治要留在 gate 檔裡，不是每個人的手上。

2026-09-03 實案：`-n auto` 在這台 4GB 機器解析成 36 workers → MemoryError →
xdist INTERNALERROR，同日兩次把好提交擋成假紅；當時靠手動 export 繞過。
團隊 准 C-7 後把上限寫進 verify.sh。這裡釘住那一行的兩個語義：
預設鎖 4、已設定者尊重。
"""
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

VERIFY = (ROOT / "scripts" / "verify.sh").read_text(encoding="utf-8")


class WorkerCapTests(unittest.TestCase):
    def test_the_cap_is_exported_before_pytest_runs(self):
        cap = re.search(r'export PYTEST_XDIST_AUTO_NUM_WORKERS="\$\{PYTEST_XDIST_AUTO_NUM_WORKERS:-(\d+)\}"',
                        VERIFY)
        self.assertIsNotNone(cap, "verify.sh 沒有 worker 上限——36 workers 的 MemoryError 假紅會回來")
        self.assertLessEqual(int(cap.group(1)), 8, "上限超過 8 在 4GB 機器上撐不住")
        # 上限要在 pytest 執行之前生效：export 行必須出現在 -n auto 之前。
        self.assertLess(VERIFY.index("PYTEST_XDIST_AUTO_NUM_WORKERS"),
                        VERIFY.index("-n auto --dist loadgroup"))

    def test_an_operator_override_is_respected(self):
        # `:-4` 語法＝已設定者用原值。寫死 `=4` 會沒收操作者的調整權。
        self.assertIn('"${PYTEST_XDIST_AUTO_NUM_WORKERS:-', VERIFY)
        self.assertNotIn('PYTEST_XDIST_AUTO_NUM_WORKERS="4"', VERIFY)

    def test_loadgroup_survives(self):
        # 上限不能以犧牲 loadgroup 為代價——那是共享狀態測試的證明力所繫。
        self.assertIn("-n auto --dist loadgroup", VERIFY)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
