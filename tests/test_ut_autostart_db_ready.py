"""Autostart must wait for PostgreSQL and report a failed start honestly."""
from __future__ import annotations

import json
import msvcrt
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone


ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "bin" / "start-ut-cs-bot.ps1"
POWERSHELL = shutil.which("powershell.exe") or shutil.which("powershell")


@unittest.skipUnless(POWERSHELL, "Windows PowerShell is required")
class AutostartDatabaseReadinessTests(unittest.TestCase):
    def _run_function(self, body: str, *, mutate: bool = False) -> subprocess.CompletedProcess[str]:
        source = str(SCRIPT).replace("'", "''")
        mutation = (
            "$text = $text.Replace('if (& $Probe) { return $true }', "
            "'if ($true) { return $true }')"
            if mutate else ""
        )
        script = f"""
$ErrorActionPreference = 'Stop'
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{source}', [ref]$null, [ref]$null)
$fn = $ast.Find({{ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Wait-Ready' }}, $true)
if (-not $fn) {{ throw 'WAIT_READY_FUNCTION_MISSING' }}
$text = $fn.Extent.Text
{mutation}
Invoke-Expression $text
{body}
"""
        return subprocess.run(
            [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        )

    def test_allows_start_after_database_becomes_ready(self) -> None:
        result = self._run_function(
            "$script:attempts = 0; "
            "$ok = Wait-Ready -TimeoutSeconds 2 -IntervalSeconds 0 -Probe { "
            "$script:attempts++; return $script:attempts -ge 2 }; "
            "Write-Output ('READY=' + $ok); Write-Output ('ATTEMPTS=' + $script:attempts)"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("READY=True", result.stdout)
        self.assertIn("ATTEMPTS=2", result.stdout)

    def test_denies_start_when_database_never_becomes_ready(self) -> None:
        result = self._run_function(
            "$ok = Wait-Ready -TimeoutSeconds 0 -IntervalSeconds 0 -Probe { return $false }; "
            "Write-Output ('READY=' + $ok)"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("READY=False", result.stdout)

    def test_missing_probe_dependency_stays_not_ready(self) -> None:
        result = self._run_function(
            "$ok = Wait-Ready -TimeoutSeconds 0 -IntervalSeconds 0 -Probe { throw 'DB_UNAVAILABLE' }; "
            "Write-Output ('READY=' + $ok)"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("READY=False", result.stdout)

    def test_invalid_wait_is_intentionally_blocked(self) -> None:
        result = self._run_function(
            "Wait-Ready -TimeoutSeconds -1 -Probe { return $true } | Out-Null"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("READY_WAIT_INVALID_ARGUMENT", result.stderr)

    def test_always_ready_mutation_would_break_denial(self) -> None:
        result = self._run_function(
            "$ok = Wait-Ready -TimeoutSeconds 0 -IntervalSeconds 0 -Probe { return $false }; "
            "Write-Output ('READY=' + $ok)", mutate=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("READY=True", result.stdout)
        self.assertNotIn("READY=False", result.stdout)

    def test_launcher_checks_database_and_process_health(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertLess(source.index("WAITING_FOR_DATABASE"), source.index("Start-Process"))
        self.assertLess(source.index("STARTED pid="), source.index("SERVICE_HEALTH_OK"))
        self.assertIn("DATABASE_NOT_READY", source)
        self.assertIn("SERVICE_HEALTH_NOT_READY", source)


PRE_START_FUNCTIONS = ("Test-UvicornPortClaim", "Save-UvicornLogCopies", "Invoke-PreStartGuard")


@unittest.skipUnless(POWERSHELL, "Windows PowerShell is required")
class AutostartPreStartGuardTests(unittest.TestCase):
    """start-ut-cs-bot.ps1 在 Start-Process 前的把關（intent ut-app-autorecover-20260917 r5 §4.3、§7.A.13）。"""

    NOW = "2026-09-17T12:00:00.0000000+00:00"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.log_dir = pathlib.Path(self._tmp.name) / "runtime-logs"
        self.log_dir.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _guard(self, processes: list[dict], port: int = 8000) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        source = str(SCRIPT).replace("'", "''")
        fixture = pathlib.Path(self._tmp.name) / "processes.json"
        fixture.write_text(json.dumps({"processes": processes}), encoding="utf-8")
        log_dir = str(self.log_dir).replace("'", "''")
        script = f"""
$ErrorActionPreference = 'Stop'
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{source}', [ref]$null, [ref]$null)
foreach ($name in @({", ".join(f"'{n}'" for n in PRE_START_FUNCTIONS)})) {{
    $fn = $ast.Find({{ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $name }}, $true)
    if (-not $fn) {{ throw "FUNCTION_MISSING $name" }}
    Invoke-Expression $fn.Extent.Text
}}
$script:startupLog = @()
function Write-StartupLog {{ param([string]$Message) $script:startupLog += $Message }}
$fixture = Get-Content -LiteralPath '{fixture}' -Raw | ConvertFrom-Json
$processes = @(@($fixture.processes) | Where-Object {{ $null -ne $_ }} | ForEach-Object {{
    [PSCustomObject]@{{ ProcessId = $_.ProcessId; CommandLine = $_.CommandLine; StartTime = $(if ($_.StartTime) {{ [DateTimeOffset]::Parse($_.StartTime) }} else {{ $null }}) }}
}})
$decision = Invoke-PreStartGuard -Port {port} -LogDir '{log_dir}' -Processes $processes -Now ([DateTimeOffset]::Parse('{self.NOW}'))
Write-Output ('DECISION=' + $decision)
$script:startupLog | ForEach-Object {{ Write-Output ('LOG=' + $_) }}
"""
        result = subprocess.run(
            [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        logs = [line[4:] for line in result.stdout.splitlines() if line.startswith("LOG=")]
        return result, logs

    @staticmethod
    def _uvicorn(port: int, age_seconds: int, pid: int = 5150) -> dict:
        started = datetime(2026, 9, 17, 12, 0, 0, tzinfo=timezone.utc) - timedelta(seconds=age_seconds)
        return {
            "ProcessId": pid,
            "CommandLine": f"D:\\cs-bot\\.venv\\Scripts\\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port {port}",
            "StartTime": started.isoformat(),
        }

    def _copies(self, kind: str) -> list[pathlib.Path]:
        return sorted(self.log_dir.glob(f"ut-uvicorn-8000.*T*Z.{kind}.log"))

    def test_no_recent_claimant_goes_to_start_process(self) -> None:
        result, logs = self._guard([])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DECISION=START", result.stdout)
        self.assertEqual(logs, [])

    def test_recent_claimant_skips_start_without_killing(self) -> None:
        result, logs = self._guard([self._uvicorn(8000, 170)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DECISION=SKIP pid=5150", result.stdout)
        self.assertTrue(any(line.startswith("RECENT_CLAIMANT_SKIP pid=5150") for line in logs), logs)

    def test_old_claimant_does_not_block_start(self) -> None:
        result, _ = self._guard([self._uvicorn(8000, 190)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DECISION=START", result.stdout)

    def test_port_prefix_is_not_a_claim(self) -> None:
        result, _ = self._guard([self._uvicorn(80000, 10), self._uvicorn(800, 10)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DECISION=START", result.stdout)

    def test_old_logs_are_preserved_before_start_and_capped_at_twenty(self) -> None:
        (self.log_dir / "ut-uvicorn-8000.out.log").write_text("last out", encoding="utf-8")
        (self.log_dir / "ut-uvicorn-8000.err.log").write_text("", encoding="utf-8")
        for i in range(21):
            stamp = (datetime(2026, 9, 17, 11, 0, 0) - timedelta(minutes=i)).strftime("%Y%m%dT%H%M%S000Z")
            (self.log_dir / f"ut-uvicorn-8000.{stamp}.out.log").write_text(f"old {i}", encoding="utf-8")
        (self.log_dir / "ut-uvicorn-8200.20260101T000000000Z.out.log").write_text("other port", encoding="utf-8")
        result, _ = self._guard([])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DECISION=START", result.stdout)
        copies = self._copies("out")
        self.assertEqual(len(copies), 20)
        newest = self.log_dir / "ut-uvicorn-8000.20260917T120000000Z.out.log"
        self.assertIn(newest, copies)
        self.assertEqual(newest.read_text(encoding="utf-8"), "last out")
        self.assertEqual(self._copies("err"), [], "空的 err log 不該被複製")
        self.assertTrue((self.log_dir / "ut-uvicorn-8200.20260101T000000000Z.out.log").exists())

    def test_log_preserve_failure_does_not_block_start(self) -> None:
        source = self.log_dir / "ut-uvicorn-8000.out.log"
        source.write_text("locked out", encoding="utf-8")
        with open(source, "r+b") as handle:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, source.stat().st_size)
            try:
                result, logs = self._guard([])
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, source.stat().st_size)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DECISION=START", result.stdout)
        self.assertTrue(any(line.startswith("LOG_PRESERVE_FAILED") for line in logs), logs)

    def test_main_flow_runs_guard_after_database_and_before_start_process(self) -> None:
        source = str(SCRIPT).replace("'", "''")
        script = f"""
$ErrorActionPreference = 'Stop'
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{source}', [ref]$null, [ref]$null)
$top = $ast.EndBlock.Statements
$index = 0
foreach ($s in $top) {{
    $text = $s.Extent.Text
    if ($text -match 'Invoke-PreStartGuard' -and $s -isnot [System.Management.Automation.Language.FunctionDefinitionAst]) {{ Write-Output "GUARD=$index" }}
    if ($s -is [System.Management.Automation.Language.IfStatementAst] -and $s.Clauses[0].Item1.Extent.Text -match '\\$guard\\s+-ne\\s+"START"' -and $s.Clauses[0].Item2.Extent.Text -match 'exit 0') {{ Write-Output "SKIP_EXIT=$index" }}
    if ($text -match 'Start-Process -FilePath \\$python') {{ Write-Output "START_PROCESS=$index" }}
    if ($text -match 'Write-StartupLog "DATABASE_READY"') {{ Write-Output "DB_READY=$index" }}
    $index++
}}
"""
        result = subprocess.run(
            [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        found = dict(line.split("=", 1) for line in result.stdout.split())
        for key in ("GUARD", "SKIP_EXIT", "START_PROCESS", "DB_READY"):
            self.assertIn(key, found, result.stdout)
        self.assertLess(int(found["DB_READY"]), int(found["GUARD"]))
        self.assertLess(int(found["GUARD"]), int(found["SKIP_EXIT"]))
        self.assertLess(int(found["SKIP_EXIT"]), int(found["START_PROCESS"]))
        self.assertEqual(int(found["SKIP_EXIT"]) + 2, int(found["START_PROCESS"]))


if __name__ == "__main__":
    import venv_guard

    venv_guard.refuse_foreign_interpreter()
    unittest.main()
