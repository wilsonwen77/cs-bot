from __future__ import annotations

import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
ADMIN = ROOT / "app" / "admin.py"


class AdminResidualClosureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = ADMIN.read_text(encoding="utf-8")

    def test_self_learning_admin_is_now_connected_to_mainline(self):
        # 08-30 的封存決定已由 團隊 2026-08-31 核准的 Roadmap 2.0 Week 3 翻轉：
        # 智慧學習審核頁正式接上後台。審核面保證的細部斷言在 test_self_learning_admin.py。
        self.assertIn("self_learning", self.source)
        self.assertIn("/admin/self-learning", self.source)

    def test_existing_admin_review_paths_remain_available(self):
        self.assertIn("/admin/adaptive-learning", self.source)
        self.assertIn("/admin/knowledge", self.source)
        self.assertIn("/admin/handoffs", self.source)
        self.assertIn("/admin/customer-summary", self.source)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
