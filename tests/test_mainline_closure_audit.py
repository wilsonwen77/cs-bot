import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.audit_mainline_closure import build_audit


class MainlineClosureAuditTests(unittest.TestCase):
    def test_audit_reports_current_worktree_and_manifest_generations(self):
        audit = build_audit()

        self.assertEqual(audit["projectId"], "ut-cs-bot")
        self.assertEqual(audit["taskId"], "ut-mainline-version-closure-20260829")
        # 這裡原本斷言 tracked_modified_count >= 1 與 untracked_count >= 1，
        # 也就是「工作樹此刻是髒的」。那是 2026-08-29 當時的狀態，樹收乾淨後
        # 就永遠不成立——與其他六條時點測試同一個病（見 0d27b4b）。
        # 稽核工具的職責是「如實回報樹的狀態」，不是「要求樹很髒」，
        # 所以改為驗證它回報得出數字、且數字非負。
        for key in ("tracked_modified_count", "untracked_count"):
            self.assertIsInstance(audit["status"][key], int, key)
            self.assertGreaterEqual(audit["status"][key], 0, key)
        self.assertGreaterEqual(audit["manifests"]["total"], 80)
        self.assertGreaterEqual(audit["manifests"]["legacy_schema_count"], 1)
        self.assertNotIn(
            "acceptance.manifest.ut-qa-corpus-direct-warmth-polish.json",
            audit["manifests"]["blocked"],
        )

    def test_audit_quantifies_qa_corpus_delta_and_polite_address_residual(self):
        qa = build_audit()["qa_delta"]

        self.assertEqual(qa["current_total"], 455)
        self.assertEqual(qa["pre_polish_common"], 455)
        self.assertEqual(
            qa["changed_since_pre_polish"] + qa["unchanged_since_pre_polish"],
            455,
        )
        self.assertGreaterEqual(qa["changed_since_pre_polish"], 190)
        self.assertEqual(qa["residual_customer_ni_count"], 0)
        self.assertEqual(qa["quality_flags"]["forbidden_fragment_count"], 0)
        self.assertEqual(qa["quality_flags"]["over_300_chars_count"], 0)
        self.assertEqual(qa["quality_flags"]["empty_answer_count"], 0)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
