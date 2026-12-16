import pathlib
import sys
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.plan_ut_mainline_release import build_release_plan


class UtMainlineReleasePlanTests(unittest.TestCase):
    def test_release_package_is_non_destructive_and_ready_for_review(self):
        plan = build_release_plan()

        self.assertTrue(plan["nonDestructive"])
        self.assertEqual(plan["projectId"], "ut-cs-bot")
        self.assertEqual(plan["includeGroup"], "ut_mainline_candidate")
        self.assertEqual(plan["includeCount"], len(plan["includePaths"]))
        expected_ready = bool(plan["includePaths"]) and all(plan["checks"].values())
        self.assertEqual(plan["releaseReadyForHumanReview"], expected_ready)

    def test_release_package_excludes_side_branches_and_ops(self):
        plan = build_release_plan()
        include_blob = "\n".join(plan["includePaths"]).lower()

        for forbidden in ("fit-notes", "fit_notes", "self-learning", "self_learning", "tunnel", "watchdog"):
            self.assertNotIn(forbidden, include_blob)

        self.assertTrue(plan["checks"]["noSideBranchLeakage"])
        self.assertTrue(plan["checks"]["noUncoveredMainlinePath"])
        self.assertIsInstance(plan["checks"]["noReviewNeeded"], bool)
        self.assertIsInstance(plan["checks"]["noAuthorizationRequired"], bool)
        excluded_paths = {
            path
            for paths in plan["excludedGroups"].values()
            for path in paths
        }
        self.assertFalse(set(plan["includePaths"]) & excluded_paths)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
