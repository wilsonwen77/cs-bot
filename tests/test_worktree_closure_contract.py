"""Contract checks for the non-destructive UT worktree closure package."""
from __future__ import annotations

import json
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]


class WorktreeClosureContractTests(unittest.TestCase):
    def test_active_intent_matches_its_task_file(self) -> None:
        """ACTIVE 會隨任務切換；該守的是指標自洽，不是永遠停在 9/8。"""
        text = (ROOT / ".claude" / "intent" / "ACTIVE.md").read_text(encoding="utf-8")
        match = re.search(r"(?m)^- taskId: ([a-z0-9-]+)$", text)
        self.assertIsNotNone(match, "ACTIVE 缺少格式正確的 taskId")
        task_id = match.group(1)
        task_file = ROOT / ".claude" / "intent" / f"{task_id}.md"
        self.assertTrue(task_file.is_file(), f"ACTIVE 指到不存在的任務意圖：{task_file}")
        self.assertEqual(task_file.read_text(encoding="utf-8"), text,
                         "ACTIVE 與同 taskId 的凍結意圖內容不一致")

    def test_voice_work_is_explicitly_paused(self) -> None:
        text = (ROOT / "docs" / "WORKTREE-CLOSURE-20260908.md").read_text(encoding="utf-8")
        self.assertIn("暫緩／封存", text)
        self.assertIn("voice-channel-poc-k1-20260907.md", text)

    def test_manifest_has_required_scope_and_closure_fields(self) -> None:
        data = json.loads((ROOT / "acceptance.manifest.ut-worktree-closure-20260908.json").read_text(encoding="utf-8"))
        self.assertEqual(data["task"]["id"], "ut-worktree-closure-20260908")
        self.assertIn("tests/test_worktree_closure_contract.py", data["scope"]["willChange"])
        closure = data["closureAudit"]
        for key in ("worktreeStatus", "untrackedArtifacts", "legacyManifests", "blockedManifests", "residualDisposition", "nextAction"):
            self.assertIn(key, closure)

    def test_evidence_is_scoped_and_non_destructive(self) -> None:
        text = (ROOT / "evidence" / "ut-worktree-closure-20260908" / "verification-summary.md").read_text(encoding="utf-8")
        self.assertIn("non-destructive", text)
        self.assertIn("No production deployment", text)


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
