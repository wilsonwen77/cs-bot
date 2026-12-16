"""bin/ut-maintenance-marker.ps1 與部署腳本的標記包覆（intent ut-app-autorecover-20260917 r5 §4.1、§4.2、§7.A.11–A.12）。"""
from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

import test_ut_app_autorecover as autorecover

ROOT = pathlib.Path(__file__).resolve().parents[1]
MARKER_SCRIPT = ROOT / "bin" / "ut-maintenance-marker.ps1"
DEPLOY_SCRIPT = ROOT / "bin" / "deploy-ut-cs-bot.ps1"
POWERSHELL = shutil.which("powershell.exe") or shutil.which("powershell")

pytestmark = pytest.mark.skipif(not POWERSHELL, reason="Windows PowerShell is required")


def _marker(*args: str) -> subprocess.CompletedProcess[str]:
    names = set(args)
    if "-MarkerPath" not in names:
        raise autorecover.ProductionTargetRefused("marker 測試必須覆寫 -MarkerPath")
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(MARKER_SCRIPT), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, stdin=subprocess.DEVNULL,
    )


def _read(path: pathlib.Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


# ---------------------------------------------------------------- A.11 marker 腳本

def test_a11_guard_refuses_marker_call_without_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("守門失效")))
    with pytest.raises(autorecover.ProductionTargetRefused):
        _marker("-Acquire")


def test_a11_acquire_writes_valid_marker_about_fifteen_minutes(tmp_path: pathlib.Path) -> None:
    marker = tmp_path / "deep" / "ut-maintenance.marker"
    before = datetime.now(timezone.utc)
    result = _marker("-Acquire", "-Holder", "pytest", "-HolderPid", "4321", "-MarkerPath", str(marker))
    after = datetime.now(timezone.utc)
    assert result.returncode == 0, result.stdout + result.stderr
    body = _read(marker)
    assert set(body) == {"until", "holder", "pid"}
    assert body["holder"] == "pytest" and body["pid"] == 4321
    until = autorecover.parse_time(body["until"])
    assert before + timedelta(minutes=15) - timedelta(seconds=5) <= until <= after + timedelta(minutes=15) + timedelta(seconds=5)
    assert list(marker.parent.glob("*.tmp")) == []


def test_a11_acquire_uses_temp_file_then_move() -> None:
    source = MARKER_SCRIPT.read_text(encoding="utf-8-sig")
    acquire = source[source.index("if ($Acquire) {"):source.index("# -Release")]
    assert '$tmp = "$MarkerPath.$PID.tmp"' in acquire
    assert acquire.index("Set-Content -LiteralPath $tmp") < acquire.index("Move-Item -LiteralPath $tmp -Destination $MarkerPath -Force")
    assert "Set-Content -LiteralPath $MarkerPath" not in source


def test_a11_repeated_acquire_updates_until(tmp_path: pathlib.Path) -> None:
    marker = tmp_path / "ut-maintenance.marker"
    assert _marker("-Acquire", "-Minutes", "15", "-MarkerPath", str(marker)).returncode == 0
    first = autorecover.parse_time(_read(marker)["until"])
    assert _marker("-Acquire", "-Minutes", "30", "-MarkerPath", str(marker)).returncode == 0
    second = autorecover.parse_time(_read(marker)["until"])
    assert second - first >= timedelta(minutes=14)


def test_a11_release_deletes_marker_and_absent_release_is_ok(tmp_path: pathlib.Path) -> None:
    marker = tmp_path / "ut-maintenance.marker"
    assert _marker("-Acquire", "-MarkerPath", str(marker)).returncode == 0
    released = _marker("-Release", "-MarkerPath", str(marker))
    assert released.returncode == 0, released.stdout + released.stderr
    assert not marker.exists()
    again = _marker("-Release", "-MarkerPath", str(marker))
    assert again.returncode == 0


def test_a11_release_failure_only_warns(tmp_path: pathlib.Path) -> None:
    marker = tmp_path / "ut-maintenance.marker"
    assert _marker("-Acquire", "-MarkerPath", str(marker)).returncode == 0
    # Python 開檔不帶 FILE_SHARE_DELETE：開著的期間 Windows 不准刪。
    with open(marker, "rb"):
        result = _marker("-Release", "-MarkerPath", str(marker))
        assert marker.exists()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "MARKER_RELEASE_FAILED" in result.stdout + result.stderr


def test_a11_usage_errors_are_nonzero(tmp_path: pathlib.Path) -> None:
    marker = tmp_path / "ut-maintenance.marker"
    assert _marker("-MarkerPath", str(marker)).returncode != 0
    assert _marker("-Acquire", "-Release", "-MarkerPath", str(marker)).returncode != 0
    assert not marker.exists()


def test_a11_acquired_marker_blocks_autorecover(tmp_path: pathlib.Path) -> None:
    env = autorecover.Env(tmp_path / "autorecover")
    env.write_state(miss=1)
    assert _marker("-Acquire", "-MarkerPath", str(env.marker)).returncode == 0
    result = env.run(now=datetime.now(timezone.utc))
    assert result.codes[-1] == "MAINTENANCE_SKIP", result.stdout
    assert not env.started
    assert _marker("-Release", "-MarkerPath", str(env.marker)).returncode == 0
    after = env.run(now=datetime.now(timezone.utc) + timedelta(minutes=2))
    assert after.codes[-1] == "MISS_1_WAIT", after.stdout


# ---------------------------------------------------------------- A.12 部署腳本 AST

def _deploy_ast() -> dict:
    source = str(DEPLOY_SCRIPT).replace("'", "''")
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        f"$errors = $null\n"
        f"$ast = [System.Management.Automation.Language.Parser]::ParseFile('{source}', [ref]$null, [ref]$errors)\n"
        "function Span($n) { [ordered]@{ start = $n.Extent.StartOffset; end = $n.Extent.EndOffset; text = $n.Extent.Text } }\n"
        "$commands = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] }, $true))\n"
        "$acquire = @($commands | Where-Object { $_.Extent.Text -match '^&\\s*\\$markerScript\\b' -and $_.Extent.Text -match '-Acquire\\b' } | ForEach-Object { Span $_ })\n"
        "$release = @($commands | Where-Object { $_.Extent.Text -match '^&\\s*\\$markerScript\\b' -and $_.Extent.Text -match '-Release\\b' } | ForEach-Object { Span $_ })\n"
        "$checkout = @($commands | Where-Object { $_.Extent.Text -match '^&\\s*git\\b.*\\bcheckout\\b' } | ForEach-Object { Span $_ })\n"
        "$stops = @($commands | Where-Object { $_.GetCommandName() -in @('Stop-Process','Start-ScheduledTask','Stop-ListenersGracefully','Invoke-RestMethod') } | ForEach-Object { Span $_ })\n"
        "$skipIfs = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.IfStatementAst] -and ($n.Clauses | Where-Object { $_.Item1.Extent.Text -match 'skipCheckout' }) }, $true) | ForEach-Object { Span $_ })\n"
        "$rollback = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.IfStatementAst] -and ($n.Clauses | Where-Object { $_.Item1.Extent.Text -match '-not \\$healthy' }) }, $true) | ForEach-Object { Span $_ })\n"
        "$polls = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.ForEachStatementAst] -and $n.Condition.Extent.Text -match '1\\.\\.40' }, $true) | ForEach-Object { Span $_ })\n"
        "$tries = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.TryStatementAst] -and $n.Finally }, $true) | ForEach-Object {\n"
        "  [ordered]@{ body = (Span $_.Body); finally = (Span $_.Finally) } })\n"
        "ConvertTo-Json -Depth 5 -Compress -InputObject ([ordered]@{ errors = @($errors).Count; acquire = $acquire; release = $release; checkout = $checkout; stops = $stops; skipIfs = $skipIfs; rollback = $rollback; polls = $polls; tries = $tries })\n"
    )
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _inside(span: dict, outer: dict) -> bool:
    return outer["start"] <= span["start"] and span["end"] <= outer["end"]


def test_a12_deploy_acquires_marker_before_checkout_and_skip_checkout_branch() -> None:
    found = _deploy_ast()
    assert found["errors"] == 0
    assert len(found["acquire"]) == 1, found["acquire"]
    acquire = found["acquire"][0]
    assert found["checkout"] and found["skipIfs"]
    for node in found["checkout"] + found["skipIfs"]:
        assert acquire["end"] <= node["start"], node["text"][:80]


def test_a12_deploy_releases_marker_in_finally_covering_restart_poll_and_rollback() -> None:
    found = _deploy_ast()
    assert len(found["release"]) == 1, found["release"]
    release = found["release"][0]
    owners = [t for t in found["tries"] if _inside(release, t["finally"])]
    assert len(owners) == 1, "Release 必須在 try/finally 的 finally 裡"
    body = owners[0]["body"]
    assert found["acquire"][0]["end"] <= body["start"]
    covered = found["checkout"] + found["skipIfs"] + found["stops"] + found["rollback"] + found["polls"]
    assert len(found["rollback"]) == 1 and len(found["polls"]) == 1
    assert sum(1 for s in found["stops"] if "Start-ScheduledTask" in s["text"]) == 2
    for node in covered:
        assert _inside(node, body), node["text"][:80]


def _run_deploy_marker_blocks(tmp_path: pathlib.Path, *, acquire_fails: bool, body_exit: int) -> tuple[subprocess.CompletedProcess[str], pathlib.Path]:
    """把部署腳本裡「真的」那段 Acquire（try＋if exit 8）與 finally 從 AST 取出來執行。

    Grok r1 Critical 1 懷疑：`& 標記腳本` 裡的 exit 會結束整個部署程序，或讓 finally 的
    Release 把部署的 exit 1 蓋成 0。AST 位置測試證明不了執行語意，所以這裡實際跑一次。
    標記腳本本身換成轉呼叫包裝，把 -MarkerPath 指到暫存目錄。
    """
    marker = tmp_path / "ut-maintenance.marker"
    wrapper = tmp_path / "marker-wrapper.ps1"
    if acquire_fails:
        wrapper.write_text("﻿Write-Output 'WRAPPER_FAIL'\r\nexit 1\r\n", encoding="utf-8")
    else:
        real = str(MARKER_SCRIPT).replace("'", "''")
        wrapper.write_text(
            "﻿" + f"& '{real}' @args -MarkerPath '{marker}'\r\nexit $LASTEXITCODE\r\n", encoding="utf-8")
    source = str(DEPLOY_SCRIPT).replace("'", "''")
    extractor = f"""
$ErrorActionPreference = 'Stop'
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{source}', [ref]$null, [ref]$null)
$top = @($ast.EndBlock.Statements)
$i = -1
for ($k = 0; $k -lt $top.Count; $k++) {{
    if ($top[$k] -is [System.Management.Automation.Language.AssignmentStatementAst] -and $top[$k].Left.Extent.Text -eq '$markerScript') {{ $i = $k }}
}}
if ($i -lt 0) {{ throw 'MARKER_ASSIGNMENT_MISSING' }}
$main = @($top | Where-Object {{ $_ -is [System.Management.Automation.Language.TryStatementAst] -and $_.Finally -and $_.Finally.Extent.Text -match '-Release' }})
if ($main.Count -ne 1) {{ throw "MAIN_TRY_COUNT $($main.Count)" }}
ConvertTo-Json -Compress -InputObject ([ordered]@{{ acquire = $top[$i + 1].Extent.Text; guard = $top[$i + 2].Extent.Text; finally = $main[0].Finally.Extent.Text }})
"""
    extracted = subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", extractor],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    assert extracted.returncode == 0, extracted.stderr
    blocks = json.loads(extracted.stdout)
    assert "-Acquire" in blocks["acquire"] and "exit 8" in blocks["guard"]
    harness = tmp_path / "deploy-marker-harness.ps1"
    harness.write_text("﻿" + "\r\n".join([
        "$ErrorActionPreference = 'Stop'",
        "function Say([string]$msg) { Write-Host \"  $msg\" }",
        f"$markerScript = '{wrapper}'",
        blocks["acquire"],
        blocks["guard"],
        "Write-Output 'AFTER_ACQUIRE'",
        f"Write-Output ('MARKER_DURING=' + (Test-Path -LiteralPath '{marker}'))",
        "try {",
        "    Write-Output 'DEPLOY_BODY'",
        f"    exit {body_exit}",
        "} finally " + blocks["finally"],
        "",
    ]), encoding="utf-8")
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, stdin=subprocess.DEVNULL,
    )
    return result, marker


@pytest.mark.parametrize("body_exit", [0, 1])
def test_a12_deploy_marker_blocks_continue_after_acquire_and_keep_exit_code(tmp_path: pathlib.Path, body_exit: int) -> None:
    result, marker = _run_deploy_marker_blocks(tmp_path, acquire_fails=False, body_exit=body_exit)
    assert "AFTER_ACQUIRE" in result.stdout, result.stdout + result.stderr
    assert "MARKER_DURING=True" in result.stdout
    assert "DEPLOY_BODY" in result.stdout
    assert result.returncode == body_exit, "finally 的 Release 不得蓋掉部署本身的退出碼"
    assert not marker.exists(), "finally 必須放開標記"


def test_a12_deploy_stops_before_checkout_when_marker_cannot_be_acquired(tmp_path: pathlib.Path) -> None:
    result, marker = _run_deploy_marker_blocks(tmp_path, acquire_fails=True, body_exit=0)
    assert result.returncode == 8, result.stdout + result.stderr
    assert "AFTER_ACQUIRE" not in result.stdout
    assert "DEPLOY_BODY" not in result.stdout
    assert not marker.exists()
