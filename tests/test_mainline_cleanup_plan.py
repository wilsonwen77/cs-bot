import pathlib
import sys
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.plan_mainline_cleanup import build_plan


class MainlineCleanupPlanTests(unittest.TestCase):
    def test_cleanup_plan_is_non_destructive_and_covers_dirty_tree(self):
        plan = build_plan()

        self.assertTrue(plan["nonDestructive"])
        self.assertEqual(plan["projectId"], "ut-cs-bot")
        self.assertGreaterEqual(plan["auditSummary"]["tracked_modified"], 0)
        self.assertGreaterEqual(plan["auditSummary"]["untracked"], 0)
        self.assertEqual(plan["auditSummary"]["blocked"], 0)
        self.assertEqual(
            sorted(plan["groupCounts"].items()),
            sorted((key, len(value)) for key, value in plan["groups"].items()),
        )
        joined_next = "\n".join(plan["nextDecision"])
        self.assertIn("Do not delete or move", joined_next)

    def test_cleanup_plan_keeps_side_branches_separate(self):
        plan = build_plan()
        groups = plan["groups"]
        mainline_paths = {row["path"] for row in groups.get("ut_mainline_candidate", [])}
        side_paths = {
            row["path"]
            for group, rows in groups.items()
            if group.startswith("side_")
            for row in rows
        }

        self.assertFalse(mainline_paths & side_paths)
        for row in groups.get("ut_mainline_candidate", []):
            lowered = row["path"].lower()
            self.assertNotIn("fit-notes", lowered)
            self.assertNotIn("fit_notes", lowered)
            self.assertNotIn("self-learning", lowered)
            self.assertNotIn("self_learning", lowered)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
