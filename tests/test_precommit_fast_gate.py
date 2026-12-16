from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Sequence

import pytest


ROOT = Path(__file__).resolve().parents[1]
VERIFY_COMMIT = ROOT / "scripts" / "verify_commit.py"
INSTALL_HOOKS = ROOT / "scripts" / "install-git-hooks.sh"


def _nested_repo_env() -> dict[str, str]:
    """Keep an outer pre-commit hook's repository variables out of fixtures."""

    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


class RecordingRunner:
    """Run real local commands while keeping the command boundary observable."""

    def __init__(self) -> None:
        self.commands: list[tuple[str, ...]] = []

    def __call__(
        self, command: Sequence[str], *, cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        normalized = tuple(str(part) for part in command)
        self.commands.append(normalized)
        return subprocess.run(
            normalized,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            env=_nested_repo_env(),
        )


@pytest.fixture
def staged_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-q"],
        cwd=repo,
        capture_output=True,
        check=True,
        env=_nested_repo_env(),
    )
    return repo


def _write(repo: Path, relative_path: str, content: str) -> None:
    target = repo / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _stage(repo: Path, *relative_paths: str) -> None:
    subprocess.run(
        ["git", "add", "--", *relative_paths],
        cwd=repo,
        capture_output=True,
        check=True,
        env=_nested_repo_env(),
    )


def _commit_fixture(repo: Path) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Precommit Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "fixture baseline",
        ],
        cwd=repo,
        capture_output=True,
        check=True,
        env=_nested_repo_env(),
    )


def _load_verifier() -> ModuleType:
    assert VERIFY_COMMIT.is_file(), "scripts/verify_commit.py 尚未實作"
    spec = importlib.util.spec_from_file_location(
        "verify_commit_under_test", VERIFY_COMMIT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _pytest_commands(runner: RecordingRunner) -> list[tuple[str, ...]]:
    return [
        command
        for command in runner.commands
        if len(command) >= 3 and command[1:3] == ("-m", "pytest")
    ]


def test_docs_only_skips_pytest_but_keeps_staged_diff_check(
    staged_repo: Path,
) -> None:
    verifier = _load_verifier()
    _write(staged_repo, "docs/guide.md", "# 開發說明\n")
    _stage(staged_repo, "docs/guide.md")
    runner = RecordingRunner()

    exit_code = verifier.run_gate(
        repo_root=staged_repo,
        runner=runner,
        python_executable=sys.executable,
    )

    assert exit_code == 0
    assert _pytest_commands(runner) == []
    assert any(command[:3] == ("git", "diff", "--cached") for command in runner.commands)


def test_fixture_repo_ignores_outer_hook_git_environment(
    staged_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    verifier = _load_verifier()
    _write(staged_repo, "docs/guide.md", "# staged in fixture\n")
    _stage(staged_repo, "docs/guide.md")

    foreign = tmp_path / "outer-repo"
    foreign.mkdir()
    subprocess.run(
        ["git", "init", "-q"], cwd=foreign, check=True, env=_nested_repo_env()
    )
    _write(foreign, "app/foreign.py", "VALUE = 1\n")
    _stage(foreign, "app/foreign.py")
    monkeypatch.setenv("GIT_DIR", str(foreign / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(foreign))
    monkeypatch.setenv("GIT_INDEX_FILE", str(foreign / ".git" / "index"))
    monkeypatch.setenv("GIT_PREFIX", "")

    exit_code = verifier.run_gate(
        repo_root=staged_repo,
        runner=RecordingRunner(),
        python_executable=sys.executable,
    )

    assert exit_code == 0


def test_docs_only_still_rejects_staged_whitespace_errors(
    staged_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    verifier = _load_verifier()
    _write(staged_repo, "docs/guide.md", "trailing space   \n")
    _stage(staged_repo, "docs/guide.md")

    exit_code = verifier.run_gate(
        repo_root=staged_repo,
        runner=RecordingRunner(),
        python_executable=sys.executable,
    )

    captured = capsys.readouterr()
    assert exit_code != 0
    assert "PRECOMMIT_DIFF_CHECK_FAILED" in captured.err


def test_staged_python_syntax_error_blocks_before_pytest(
    staged_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    verifier = _load_verifier()
    _write(staged_repo, "scripts/tool.py", "def broken(:\n    pass\n")
    _write(staged_repo, "tests/test_tool.py", "def test_ok():\n    assert True\n")
    _stage(staged_repo, "scripts/tool.py", "tests/test_tool.py")
    runner = RecordingRunner()

    exit_code = verifier.run_gate(
        repo_root=staged_repo,
        runner=runner,
        python_executable=sys.executable,
    )

    captured = capsys.readouterr()
    assert exit_code != 0
    assert "PRECOMMIT_SYNTAX_ERROR" in captured.err
    assert _pytest_commands(runner) == []


def test_only_staged_test_files_are_run(staged_repo: Path) -> None:
    verifier = _load_verifier()
    _write(staged_repo, "tests/test_selected.py", "def test_selected():\n    assert True\n")
    _write(staged_repo, "tests/test_unstaged.py", "def test_unstaged():\n    assert False\n")
    _stage(staged_repo, "tests/test_selected.py")
    runner = RecordingRunner()

    exit_code = verifier.run_gate(
        repo_root=staged_repo,
        runner=runner,
        python_executable=sys.executable,
    )

    pytest_commands = _pytest_commands(runner)
    assert exit_code == 0
    assert len(pytest_commands) == 1
    assert "tests/test_selected.py" in pytest_commands[0]
    assert "tests/test_unstaged.py" not in pytest_commands[0]


def test_production_python_without_staged_test_fails_closed(
    staged_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    verifier = _load_verifier()
    _write(staged_repo, "app/service.py", "VALUE = 1\n")
    _stage(staged_repo, "app/service.py")
    runner = RecordingRunner()

    exit_code = verifier.run_gate(
        repo_root=staged_repo,
        runner=runner,
        python_executable=sys.executable,
    )

    captured = capsys.readouterr()
    assert exit_code != 0
    assert "PRECOMMIT_TEST_REQUIRED" in captured.err
    assert _pytest_commands(runner) == []


def test_deleted_production_python_without_staged_test_fails_closed(
    staged_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    verifier = _load_verifier()
    _write(staged_repo, "app/retired.py", "VALUE = 1\n")
    _stage(staged_repo, "app/retired.py")
    _commit_fixture(staged_repo)
    (staged_repo / "app" / "retired.py").unlink()
    _stage(staged_repo, "app/retired.py")

    exit_code = verifier.run_gate(
        repo_root=staged_repo,
        runner=RecordingRunner(),
        python_executable=sys.executable,
    )

    captured = capsys.readouterr()
    assert exit_code != 0
    assert "PRECOMMIT_TEST_REQUIRED" in captured.err
    assert "app/retired.py" in captured.err


def test_rename_out_of_production_without_staged_test_fails_closed(
    staged_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    verifier = _load_verifier()
    _write(staged_repo, "scripts/retired.py", "VALUE = 1\n")
    _stage(staged_repo, "scripts/retired.py")
    _commit_fixture(staged_repo)
    (staged_repo / "evidence").mkdir()
    subprocess.run(
        ["git", "mv", "scripts/retired.py", "evidence/retired.py"],
        cwd=staged_repo,
        capture_output=True,
        check=True,
        env=_nested_repo_env(),
    )

    exit_code = verifier.run_gate(
        repo_root=staged_repo,
        runner=RecordingRunner(),
        python_executable=sys.executable,
    )

    captured = capsys.readouterr()
    assert exit_code != 0
    assert "PRECOMMIT_TEST_REQUIRED" in captured.err
    assert "scripts/retired.py" in captured.err


def test_production_python_with_staged_test_runs_that_test(staged_repo: Path) -> None:
    verifier = _load_verifier()
    _write(staged_repo, "app/service.py", "VALUE = 1\n")
    _write(staged_repo, "tests/test_service.py", "def test_service():\n    assert True\n")
    _stage(staged_repo, "app/service.py", "tests/test_service.py")
    runner = RecordingRunner()

    exit_code = verifier.run_gate(
        repo_root=staged_repo,
        runner=runner,
        python_executable=sys.executable,
    )

    assert exit_code == 0
    assert len(_pytest_commands(runner)) == 1


def test_python_outside_production_prefixes_only_gets_syntax_check(
    staged_repo: Path,
) -> None:
    verifier = _load_verifier()
    _write(staged_repo, "evidence/task/probe.py", "VALUE = 1\n")
    _stage(staged_repo, "evidence/task/probe.py")
    runner = RecordingRunner()

    exit_code = verifier.run_gate(
        repo_root=staged_repo,
        runner=runner,
        python_executable=sys.executable,
    )

    assert exit_code == 0
    assert _pytest_commands(runner) == []


def test_missing_python_runtime_is_an_explicit_dependency_failure(
    staged_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    verifier = _load_verifier()
    _write(staged_repo, "tests/test_service.py", "def test_service():\n    assert True\n")
    _stage(staged_repo, "tests/test_service.py")

    exit_code = verifier.run_gate(
        repo_root=staged_repo,
        runner=RecordingRunner(),
        python_executable=staged_repo / ".venv" / "missing-python",
    )

    captured = capsys.readouterr()
    assert exit_code != 0
    assert "PRECOMMIT_PYTHON_REQUIRED" in captured.err


def test_installer_generates_fast_gate_hook_and_not_full_verify(staged_repo: Path) -> None:
    bash = shutil.which("bash")
    assert bash is not None, "bash 是 hook installer 的必要測試相依"
    installer = staged_repo / "scripts" / "install-git-hooks.sh"
    installer.parent.mkdir(parents=True)
    shutil.copy2(INSTALL_HOOKS, installer)

    result = subprocess.run(
        [bash, "scripts/install-git-hooks.sh"],
        cwd=staged_repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=_nested_repo_env(),
    )

    assert result.returncode == 0, result.stderr
    hook = (staged_repo / ".git" / "hooks" / "pre-commit").read_text(
        encoding="utf-8"
    )
    assert "scripts/verify_commit.py" in hook
    assert "scripts/verify.sh" not in hook


def test_generated_hook_fails_explicitly_when_venv_python_is_missing(
    staged_repo: Path,
) -> None:
    bash = shutil.which("bash")
    assert bash is not None, "bash 是 hook installer 的必要測試相依"
    installer = staged_repo / "scripts" / "install-git-hooks.sh"
    installer.parent.mkdir(parents=True)
    shutil.copy2(INSTALL_HOOKS, installer)
    install_result = subprocess.run(
        [bash, "scripts/install-git-hooks.sh"],
        cwd=staged_repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=_nested_repo_env(),
    )
    assert install_result.returncode == 0, install_result.stderr

    hook_result = subprocess.run(
        [bash, ".git/hooks/pre-commit"],
        cwd=staged_repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=_nested_repo_env(),
    )

    assert hook_result.returncode != 0
    assert "PRECOMMIT_PYTHON_REQUIRED" in hook_result.stderr
