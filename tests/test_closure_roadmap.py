from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.analyze_closure_roadmap import (
    BUCKETS, build_roadmap, classify_path, _manifest_info)


class ClosureRoadmapTests(unittest.TestCase):
    def test_path_classification_keeps_side_branches_out_of_ut_mainline(self):
        self.assertEqual(classify_path("app/admin.py"), "admin_handoff")
        self.assertEqual(classify_path("scripts/ut-tunnel-watchdog.ps1"), "ops_recovery")
        self.assertEqual(classify_path("acceptance.manifest.fit-notes-brand-expansion.json"), "fit_notes_side")
        self.assertEqual(classify_path("tests/test_fit_notes_brand_profile.py"), "fit_notes_side")
        self.assertEqual(classify_path("app/self_learning.py"), "self_learning_side")
        self.assertEqual(classify_path("scripts/analyze_closure_roadmap.py"), "closure_accounting")
        self.assertEqual(classify_path("scripts/verify_global_closure_accounting.py"), "governance_records")
        self.assertEqual(classify_path("evidence/ut-qa-corpus-direct-warmth-polish-20260829/summary.md"), "mainline_records")

    def test_current_roadmap_has_no_side_branch_in_mandatory_finish_line(self):
        roadmap = build_roadmap()
        summary = roadmap["summary"]
        mandatory_paths = [
            item["path"]
            for bucket in roadmap["nextFive"]
            for item in bucket["paths"]
        ]
        mandatory_bucket_names = {
            name
            for name, bucket in BUCKETS.items()
            if bucket.mandatory
        }

        self.assertEqual(roadmap["projectId"], "ut-cs-bot")
        self.assertGreaterEqual(summary["manifestTotal"], 90)
        self.assertLessEqual(len(roadmap["nextFive"]), 5)
        self.assertTrue(all(bucket["mandatory"] for bucket in roadmap["nextFive"]))
        self.assertTrue(
            all(classify_path(path) in mandatory_bucket_names for path in mandatory_paths),
            mandatory_paths,
        )
        self.assertGreaterEqual(summary["acceptedHistoricalLegacyManifestCount"], 5)
        self.assertTrue(all("fit_notes" not in path and "fit-notes" not in path for path in mandatory_paths))
        self.assertTrue(all("self_learning" not in path and "self-learning" not in path for path in mandatory_paths))
        self.assertFalse(any(classify_path(path) == "fit_notes_side" for path in mandatory_paths))
        self.assertFalse(any(classify_path(path) == "self_learning_side" for path in mandatory_paths))


class MalformedManifestHardeningTests(unittest.TestCase):
    """2026-09-29：壞掉的 manifest（finalGate／productionDeployment／task 寫成字串）
    不能讓稽核器 AttributeError 崩掉、擋住整條提交線——它應被當成異常紀錄處理。

    起因：三份他人未提交的 acceptance.manifest.* 把 finalGate 寫成字串，
    害 audit_mainline_closure/analyze_closure_roadmap 崩，全套 pre-commit 卡住兩週。

    突變防線：把 _manifest_info 裡 `isinstance(..., dict) else {}` 的保護拿掉，
    這裡會回到 AttributeError 轉紅。
    """

    def test_string_final_gate_does_not_crash(self):
        fd, name = tempfile.mkstemp(dir=str(ROOT), suffix=".json")
        os.close(fd)
        tmp = pathlib.Path(name)
        try:
            tmp.write_text(json.dumps({
                "finalGate": "passed",            # 故意寫成字串（非 dict）
                "productionDeployment": "done",   # 同上
                "task": "整段字串當 task",         # 同上
            }), encoding="utf-8")
            info = _manifest_info(tmp, set())      # 不得 AttributeError
            # Codex 異質審 Major：壞檔不能靜默＝乾淨檔。要明確標成 schema-error＋legacy，
            # 才會進 legacy_manifests 被看見、被擋，而不是消失無蹤（空狀態＝壞掉的坑）。
            self.assertEqual(info["status"], "schema-error")
            self.assertTrue(info["legacy"])
            self.assertIn("schema-invalid", info["error"])
            self.assertEqual(info["taskId"], "")   # 字串 task 取不到 id，退回空字串
        finally:
            tmp.unlink()


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
