"""scripts/install_ut_app_autorecover_schedule.ps1（intent ut-app-autorecover-20260917 r5 §5、§7.A.14）。

所有執行都帶 -DependencyScript：讀 Autostart、註冊、讀回三個動作全部換成假函式，
假註冊只把 XML 寫進暫存目錄。沒帶假依賴的呼叫會被 `_install` 直接拒絕。
"""
from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import xml.etree.ElementTree as ET

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install_ut_app_autorecover_schedule.ps1"
POWERSHELL = shutil.which("powershell.exe") or shutil.which("powershell")
NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

pytestmark = pytest.mark.skipif(not POWERSHELL, reason="Windows PowerShell is required")

FAKE_DEPENDENCIES = r"""
$script:Fixture = Get-Content -LiteralPath '__FIXTURE__' -Raw | ConvertFrom-Json
$script:Record = '__RECORD__'

function Get-AutostartBatterySettings {
    param([string]$TaskName)
    Add-Content -LiteralPath (Join-Path $script:Record 'autostart-read.txt') -Value $TaskName
    if ($script:Fixture.autostart_error) { throw 'FAKE_AUTOSTART_NOT_FOUND' }
    return [PSCustomObject]@{
        DisallowStartIfOnBatteries = [bool]$script:Fixture.disallow
        StopIfGoingOnBatteries     = [bool]$script:Fixture.stop
    }
}

function Register-AutorecoverTask {
    param([string]$TaskName, [string]$Xml)
    Set-Content -LiteralPath (Join-Path $script:Record 'registered.xml') -Value $Xml -Encoding UTF8
    Set-Content -LiteralPath (Join-Path $script:Record 'registered-name.txt') -Value $TaskName -Encoding UTF8
}

function Get-RegisteredTaskSettings {
    param([string]$TaskName)
    return [PSCustomObject]@{
        MultipleInstances          = [string]$script:Fixture.readback_multiple_instances
        DisallowStartIfOnBatteries = [bool]$script:Fixture.readback_disallow
        StopIfGoingOnBatteries     = [bool]$script:Fixture.readback_stop
    }
}
"""


class ProductionScheduleRefused(AssertionError):
    pass


def _install(tmp: pathlib.Path, *args: str, disallow: bool = True, stop: bool = True,
             autostart_error: bool = False, readback: dict | None = None) -> tuple[subprocess.CompletedProcess[str], pathlib.Path]:
    record = tmp / "record"
    record.mkdir(parents=True, exist_ok=True)
    fixture = tmp / "fixture.json"
    rb = {"multiple_instances": "IgnoreNew", "disallow": disallow, "stop": stop, **(readback or {})}
    fixture.write_text(json.dumps({
        "autostart_error": autostart_error, "disallow": disallow, "stop": stop,
        "readback_multiple_instances": rb["multiple_instances"],
        "readback_disallow": rb["disallow"], "readback_stop": rb["stop"],
    }), encoding="utf-8")
    deps = tmp / "fake-install-deps.ps1"
    deps.write_text(FAKE_DEPENDENCIES.replace("__FIXTURE__", str(fixture)).replace("__RECORD__", str(record)), encoding="utf-8")
    full = ["-DependencyScript", str(deps), "-TaskName", "UT-Test-Fake-Autorecover", *args]
    _refuse_production(full)
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT), *full],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    return result, record


def _refuse_production(args: list[str]) -> None:
    if "-DependencyScript" not in args:
        raise ProductionScheduleRefused("安裝腳本測試必須帶假依賴")
    if "-Apply" in args and "UT-CSBot-App-Autorecover" in args:
        raise ProductionScheduleRefused("測試不得以正式排程名 -Apply")


def _xml(stdout: str) -> ET.Element:
    begin = stdout.index("-----BEGIN TASK XML-----") + len("-----BEGIN TASK XML-----")
    end = stdout.index("-----END TASK XML-----")
    text = stdout[begin:end].strip()
    return ET.fromstring(text.split("?>", 1)[1])


def _text(root: ET.Element, path: str) -> str | None:
    node = root.find(path, NS)
    return None if node is None else (node.text or "")


def test_guard_refuses_install_without_fake_dependencies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("守門失效")))
    with pytest.raises(ProductionScheduleRefused):
        _refuse_production(["-Apply"])
    with pytest.raises(ProductionScheduleRefused):
        _refuse_production(["-DependencyScript", "x.ps1", "-TaskName", "UT-CSBot-App-Autorecover", "-Apply"])


def test_a14_dry_run_xml_has_contract_shape_and_does_not_register(tmp_path: pathlib.Path) -> None:
    result, record = _install(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "DRY_RUN" in result.stdout
    assert not (record / "registered.xml").exists()
    root = _xml(result.stdout)

    time_trigger = root.find("t:Triggers/t:TimeTrigger", NS)
    assert time_trigger is not None
    assert _text(time_trigger, "t:Repetition/t:Interval") == "PT2M"
    assert time_trigger.find("t:Repetition/t:Duration", NS) is None, "有 Duration 就不是無限期"
    assert _text(time_trigger, "t:Repetition/t:StopAtDurationEnd") == "false"
    assert _text(time_trigger, "t:StartBoundary")

    boot = root.find("t:Triggers/t:BootTrigger", NS)
    assert boot is not None and _text(boot, "t:Delay") == "PT3M"
    assert len(list(root.find("t:Triggers", NS))) == 2

    assert _text(root, "t:Principals/t:Principal/t:UserId") == "S-1-5-18"
    assert _text(root, "t:Principals/t:Principal/t:RunLevel") == "HighestAvailable"

    assert _text(root, "t:Settings/t:MultipleInstancesPolicy") == "IgnoreNew"
    assert _text(root, "t:Settings/t:ExecutionTimeLimit") == "PT5M"
    assert _text(root, "t:Settings/t:StartWhenAvailable") == "true"

    assert _text(root, "t:Actions/t:Exec/t:Command") == "powershell.exe"
    assert _text(root, "t:Actions/t:Exec/t:Arguments") == '-NoProfile -ExecutionPolicy Bypass -File "D:\\cs-bot\\bin\\ut-app-autorecover.ps1"'


@pytest.mark.parametrize("disallow,stop", [(True, True), (False, False), (True, False)])
def test_a14_battery_settings_copy_autostart(tmp_path: pathlib.Path, disallow: bool, stop: bool) -> None:
    result, record = _install(tmp_path, disallow=disallow, stop=stop)
    assert result.returncode == 0, result.stdout + result.stderr
    root = _xml(result.stdout)
    assert _text(root, "t:Settings/t:DisallowStartIfOnBatteries") == str(disallow).lower()
    assert _text(root, "t:Settings/t:StopIfGoingOnBatteries") == str(stop).lower()
    assert (record / "autostart-read.txt").read_text(encoding="utf-8-sig").split() == ["UT-CS-Bot-Autostart"]


def test_a14_no_register_call_outside_apply_branch() -> None:
    source = str(SCRIPT).replace("'", "''")
    script = f"""
$ErrorActionPreference = 'Stop'
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{source}', [ref]$null, [ref]$null)
$top = @($ast.EndBlock.Statements)
$exitIndex = -1; $registerIndex = -1; $i = 0
foreach ($s in $top) {{
    if ($s -is [System.Management.Automation.Language.IfStatementAst] -and $s.Clauses[0].Item1.Extent.Text -match '^-not \\$Apply$' -and $s.Clauses[0].Item2.Extent.Text -match 'exit 0') {{ $exitIndex = $i }}
    if ($s -isnot [System.Management.Automation.Language.FunctionDefinitionAst] -and $s.Extent.Text -match 'Register-AutorecoverTask') {{ $registerIndex = $i }}
    $i++
}}
$registers = @($ast.FindAll({{ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -eq 'Register-ScheduledTask' }}, $true) | ForEach-Object {{
    $f = $_.Parent; while ($f -and $f -isnot [System.Management.Automation.Language.FunctionDefinitionAst]) {{ $f = $f.Parent }}; $f.Name }})
Write-Output "EXIT=$exitIndex REGISTER=$registerIndex OWNERS=$($registers -join ',')"
"""
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    assert result.returncode == 0, result.stderr
    found = dict(part.split("=", 1) for part in result.stdout.split())
    assert found["OWNERS"] == "Register-AutorecoverTask"
    assert 0 <= int(found["EXIT"]) < int(found["REGISTER"])


def test_a14_apply_registers_and_verifies(tmp_path: pathlib.Path) -> None:
    result, record = _install(tmp_path, "-Apply")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "REGISTERED" in result.stdout
    registered = (record / "registered.xml").read_text(encoding="utf-8-sig")
    assert "<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>" in registered


def test_a14_apply_refuses_when_autostart_unreadable(tmp_path: pathlib.Path) -> None:
    result, record = _install(tmp_path, "-Apply", autostart_error=True)
    assert result.returncode != 0
    assert "AUTOSTART_UNREADABLE" in result.stdout
    assert not (record / "registered.xml").exists()


@pytest.mark.parametrize("readback", [
    {"multiple_instances": "Parallel"},
    {"multiple_instances": "Queue"},
    {"disallow": False},
    {"stop": False},
])
def test_a14_apply_fails_when_settings_do_not_stick(tmp_path: pathlib.Path, readback: dict) -> None:
    result, _ = _install(tmp_path, "-Apply", readback=readback)
    assert result.returncode != 0, result.stdout
    assert "VERIFY_FAILED" in result.stdout
