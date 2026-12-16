import pathlib
import sys
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.plan_ut_staging_scope import build_staging_scope


class UtStagingScopePlanTests(unittest.TestCase):
    def test_scope_is_non_destructive_and_ready_for_approval(self):
        scope = build_staging_scope()

        self.assertTrue(scope["nonDestructive"])
        self.assertEqual(scope["projectId"], "ut-cs-bot")
        self.assertTrue(scope["checks"]["noGitMutationExecuted"])
        expected_ready = (
            scope["checks"]["releaseReady"]
            and scope["checks"]["noMainlineLeakage"]
            and scope["checks"]["receiptsExist"]
        )
        self.assertEqual(scope["readyFor團隊StagingApproval"], expected_ready)

    def test_mainline_group_excludes_receipts_side_branches_and_ops(self):
        scope = build_staging_scope()
        mainline = "\n".join(scope["groups"]["mainline"]).lower()

        for forbidden in (
            "fit-notes",
            "fit_notes",
            "self-learning",
            "self_learning",
            "tunnel",
            "watchdog",
            "acceptance.manifest",
            "evidence/",
        ):
            self.assertNotIn(forbidden, mainline)

        self.assertEqual(scope["counts"]["mainlineLeakage"], 0)
        self.assertEqual(scope["counts"]["missingReceipts"], 0)
        self.assertIn("git add --", scope["proposedCommands"]["mainlineOnly"])
        self.assertIn("git add --", scope["proposedCommands"]["receiptsOnly"])


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
