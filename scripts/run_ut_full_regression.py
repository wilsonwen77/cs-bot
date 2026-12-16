"""Run the canonical full suite with a safe, current test-DB and UTF-8 environment.

The repository may contain a machine-local `.env.test` pointing at an expired
temporary port. This runner derives the normal project database URL, changes
only the database name to `<name>_test`, and never prints the URL.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def to_test_database_url(url: str) -> str:
    value = url.strip()
    if not value:
        raise ValueError("DATABASE_URL_EMPTY")
    match = re.match(r"^(?P<prefix>[^?#]+/)(?P<name>[^/?#]+)(?P<suffix>[?#].*)?$", value)
    if not match or not match.group("name"):
        raise ValueError("DATABASE_URL_INVALID")
    name = match.group("name")
    test_name = name if name.endswith("_test") else f"{name}_test"
    return f"{match.group('prefix')}{test_name}{match.group('suffix') or ''}"


def project_database_url() -> str:
    from_env = os.environ.get("DATABASE_URL", "").strip()
    if from_env:
        return from_env
    env_path = ROOT / ".env"
    if not env_path.is_file():
        raise RuntimeError("FULL-REGRESSION-DEP-MISSING:DATABASE_URL")
    for line in env_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("DATABASE_URL="):
            return line.split("=", 1)[1].strip()
    raise RuntimeError("FULL-REGRESSION-DEP-MISSING:DATABASE_URL")


def main() -> int:
    env = os.environ.copy()
    try:
        env["CSBOT_TEST_DATABASE_URL"] = to_test_database_url(project_database_url())
    except (RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["LANG"] = "C.UTF-8"
    env.setdefault("PYTEST_XDIST_AUTO_NUM_WORKERS", "4")
    result = subprocess.run(["bash", "scripts/verify.sh"], cwd=ROOT, env=env)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
