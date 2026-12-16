import json
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import self_learning


ADMIN_SOURCE = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")


class SelfLearningAdminSourceTests(unittest.TestCase):
    """Week 3（Roadmap 2.0）翻轉 08-30 的封存決定：後台改為必須提供智慧學習審核頁。

    翻轉依據：團隊 2026-08-31 核准 NEXT-STAGE-ROADMAP-2.0 Week 3
    「將現有 self_learning review-only 工具接到後台審核頁」。
    """

    def test_admin_exposes_self_learning_review_page(self):
        # 2026-09-08：側欄改由 `_nav_html()` 從資料結構產生，連結不再是
        # admin.py 裡的字面字串。問「側欄有沒有這條連結」就要看渲染結果，
        # 不然鎖住的變成「側欄要用哪種寫法」——那次重構一口氣弄紅十條測試，
        # 而側欄本身完全正常。
        from sidebar_render import sidebar_html
        self.assertIn('href="/admin/self-learning"', sidebar_html())
        self.assertIn('@router.get("/self-learning"', ADMIN_SOURCE)
        self.assertIn("async def self_learning_page", ADMIN_SOURCE)
        self.assertIn('@router.post("/self-learning/{item_id}/review")', ADMIN_SOURCE)

    def test_self_learning_page_keeps_review_only_guarantees(self):
        # L3 高風險：頁面不得給「送回答修訂」按鈕，只留人工審核標示。
        self.assertIn("L3 高風險：僅人工審核", ADMIN_SOURCE)
        self.assertIn("_self_learning_manual_only", ADMIN_SOURCE)
        # 草稿唯一的生效路徑是 knowledge_changes.propose（進 pending、需人工核准），
        # 頁面不得出現任何直接發布/直接寫入的呼叫。
        self.assertIn("knowledge_changes.propose", ADMIN_SOURCE)
        self.assertNotIn("kb_publish.publish", ADMIN_SOURCE.split("async def review_self_learning", 1)[1].split("@router.get", 1)[0])
        # 標記動作僅限三種、由共用台帳把關（pending 才可標）。
        self.assertIn('{"reviewed", "rejected", "proposed"}', ADMIN_SOURCE)
        self.assertIn("mark_draft_review_item", ADMIN_SOURCE)

    def test_admin_keeps_existing_review_surfaces(self):
        from sidebar_render import sidebar_html  # 理由同上：側欄改看渲染結果
        self.assertIn('href="/admin/adaptive-learning"', sidebar_html())
        self.assertIn('href="/admin/knowledge"', ADMIN_SOURCE)
        self.assertIn("回答修訂", ADMIN_SOURCE)
        self.assertIn("自動學習", ADMIN_SOURCE)


class SelfLearningReportLoadTests(unittest.TestCase):
    def test_missing_report_returns_empty_safe_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = self_learning.load_report(pathlib.Path(tmp) / "missing.json")

        self.assertTrue(report["missing"])
        self.assertEqual(report["total_candidates"], 0)
        self.assertEqual(report["candidates"], [])

    def test_load_report_rejects_bad_candidate_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "report.json"
            path.write_text(json.dumps({"candidates": {}}), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "candidates must be a list"):
                self_learning.load_report(path)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
