from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.verify_ut_regression_closure import (  # noqa: E402
    EXPECTED_INTENT,
    EXPECTED_PROJECT,
    EXPECTED_TASK,
    validate_chain,
)
from scripts.run_ut_full_regression import to_test_database_url  # noqa: E402


def settings(project=EXPECTED_PROJECT, intent=EXPECTED_INTENT):
    return json.dumps({"env": {"QF_PROJECT_ID": project, "QF_INTENT_SPEC": intent}})


def active(task=EXPECTED_TASK, project=EXPECTED_PROJECT, root="D:/cs-bot"):
    return f"taskId: {task}\nprojectId: {project}\ncanonicalRoot: {root}\n"


class GovernanceChainTests(unittest.TestCase):
    def test_current_project_chain_is_valid(self):
        actual_settings = (ROOT / ".claude" / "settings.local.json").read_text(encoding="utf-8")
        actual_active = (ROOT / ".claude" / "intent" / "ACTIVE.md").read_text(encoding="utf-8")
        self.assertEqual(validate_chain(actual_settings, actual_active), [])

    def test_foreign_project_is_rejected(self):
        self.assertIn("PROJECT_ID_MISMATCH", validate_chain(settings("starship"), active()))

    def test_foreign_intent_path_is_rejected(self):
        errors = validate_chain(settings(intent="D:/starship/dev/.claude/intent/ACTIVE.md"), active())
        self.assertIn("INTENT_PATH_MISMATCH", errors)

    def test_stale_task_is_rejected(self):
        self.assertIn("ACTIVE_TASK_MISMATCH", validate_chain(settings(), active(task="old-task")))

    def test_valid_new_task_can_replace_historical_task_pin(self):
        with tempfile.TemporaryDirectory(prefix="ut-g0-dynamic-task-") as tmp:
            root = pathlib.Path(tmp)
            intent_dir = root / ".claude" / "intent"
            intent_dir.mkdir(parents=True)
            candidate = "- " + active(task="future-task")
            (intent_dir / "future-task.md").write_text(candidate, encoding="utf-8")
            self.assertEqual(validate_chain(settings(), candidate, root=root), [])

    def test_missing_dependency_shape_is_rejected(self):
        self.assertEqual(validate_chain("{}", active()), ["SETTINGS_ENV_MISSING"])

    def test_full_runner_changes_only_the_database_name(self):
        original = "postgresql://user:secret@127.0.0.1:15432/csbot?sslmode=disable"
        converted = to_test_database_url(original)
        self.assertEqual(
            converted,
            "postgresql://user:secret@127.0.0.1:15432/csbot_test?sslmode=disable",
        )

    def test_full_runner_does_not_double_suffix(self):
        original = "postgresql://user:secret@127.0.0.1:15432/csbot_test"
        self.assertEqual(to_test_database_url(original), original)

    def test_full_runner_rejects_an_empty_dependency(self):
        with self.assertRaisesRegex(ValueError, "DATABASE_URL_EMPTY"):
            to_test_database_url("")


if __name__ == "__main__":
    import venv_guard

    venv_guard.refuse_foreign_interpreter()
    unittest.main()
