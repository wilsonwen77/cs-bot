"""bin/ut-app-autorecover.ps1：決策表（intent ut-app-autorecover-20260917 r5 §3、§7.A.1–A.10）。

每一個測試都把埠、排程名、state／哨兵／log／標記路徑指到暫存目錄，依賴（埠、排程、程序清單、
觸發）換成讀 JSON 夾具的假函式。`_launch` 會拒絕任何沒覆寫完整的呼叫——見
`test_guard_refuses_invocation_that_would_reach_production`。
"""
from __future__ import annotations

import json
import msvcrt
import re
import os
import pathlib
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "bin" / "ut-app-autorecover.ps1"
POWERSHELL = shutil.which("powershell.exe") or shutil.which("powershell")

pytestmark = pytest.mark.skipif(not POWERSHELL, reason="Windows PowerShell is required")

NOW = datetime(2026, 9, 17, 12, 0, 0, tzinfo=timezone.utc)
FAKE_TASK = "UT-Test-Fake-Autostart"
PRODUCTION_ROOTS = ("d:\\cs-bot", "d:/cs-bot")
REQUIRED_OVERRIDES = (
    "-Port", "-TaskName", "-StatePath", "-GaveUpPath", "-LogPath",
    "-MarkerPath", "-UvicornLogDir", "-DependencyScript",
)

DEPENDENCY_TEMPLATE = r"""
$script:FixturePath = '__FIXTURE__'
$script:RecordDir = '__RECORD__'
Add-Content -LiteralPath (Join-Path $script:RecordDir 'pids.txt') -Value $PID
$script:Fixture = Get-Content -LiteralPath $script:FixturePath -Raw -Encoding UTF8 | ConvertFrom-Json
$script:TaskCalls = 0
$script:SnapshotCalls = 0

function Test-UtPortListening {
    param([int]$Port)
    return [bool]$script:Fixture.listening
}

function Get-UtAutostartTask {
    param([string]$TaskName)
    if ($script:Fixture.task_error) { throw 'FAKE_TASK_NOT_FOUND' }
    $tasks = @($script:Fixture.tasks)
    $i = [math]::Min($script:TaskCalls, $tasks.Count - 1)
    $script:TaskCalls++
    return [PSCustomObject]@{ State = [string]$tasks[$i].State; LastTaskResult = $tasks[$i].LastTaskResult }
}

function Get-UtProcessSnapshot {
    if ($script:Fixture.snapshot_error) { throw 'FAKE_CIM_FAILURE' }
    $snapshots = @($script:Fixture.snapshots)
    $i = [math]::Min($script:SnapshotCalls, $snapshots.Count - 1)
    $script:SnapshotCalls++
    return @(@($snapshots[$i].processes) | Where-Object { $null -ne $_ })
}

function Invoke-UtStartAutostart {
    param([string]$TaskName)
    $content = ''
    if (Test-Path -LiteralPath $StatePath) { $content = Get-Content -LiteralPath $StatePath -Raw -Encoding UTF8 }
    Set-Content -LiteralPath (Join-Path $script:RecordDir 'start-called.txt') -Value $content -Encoding UTF8
}
"""


class ProductionTargetRefused(AssertionError):
    """測試守門：這次呼叫可能碰到正式排程、正式 state 或正式 log。"""


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def parse_time(text: str) -> datetime:
    """PowerShell 的 "o" 格式有 7 位小數；Python 只收 6 位。"""
    match = re.fullmatch(r"(.+?:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)", text)
    assert match, text
    head, fraction, zone = match.groups()
    fraction = ((fraction or "") + "000000")[:6]
    return datetime.fromisoformat(f"{head}.{fraction}{'+00:00' if zone == 'Z' else zone}")


def times(values: list[str]) -> list[datetime]:
    return [parse_time(v) for v in values]


def _guard(args: list[str]) -> None:
    names = {a for a in args if a.startswith("-")}
    missing = [n for n in REQUIRED_OVERRIDES if n not in names]
    if missing:
        raise ProductionTargetRefused(f"未覆寫參數：{missing}")
    for flag, value in zip(args, args[1:]):
        if flag == "-TaskName" and value == "UT-CS-Bot-Autostart":
            raise ProductionTargetRefused("排程名是正式排程")
        if flag.endswith("Path") or flag in ("-UvicornLogDir", "-DependencyScript"):
            if value.lower().startswith(PRODUCTION_ROOTS):
                raise ProductionTargetRefused(f"{flag} 指到正式目錄：{value}")


def _launch(args: list[str], timeout: int = 60) -> subprocess.CompletedProcess[str]:
    _guard(args)
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
    )


@dataclass
class Result:
    returncode: int
    stdout: str
    stderr: str
    codes: list[str]
    seconds: float


@dataclass
class Env:
    root: pathlib.Path
    port: int = 8000
    listening: bool = False
    task_error: bool = False
    snapshot_error: bool = False
    tasks: list[dict] = field(default_factory=lambda: [{"State": "Ready", "LastTaskResult": 0}])
    snapshots: list[list[dict]] = field(default_factory=lambda: [[]])

    def __post_init__(self) -> None:
        self.logs_dir = self.root / "logs"
        self.uvicorn_dir = self.root / "runtime-logs"
        self.record_dir = self.root / "record"
        for d in (self.logs_dir, self.uvicorn_dir, self.record_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.state = self.logs_dir / "ut-app-autorecover-state.json"
        self.gaveup = self.logs_dir / "ut-app-autorecover.gaveup"
        self.log = self.logs_dir / "ut-app-autorecover.log"
        self.marker = self.logs_dir / "ut-maintenance.marker"
        self.fixture = self.root / "fixture.json"
        self.dependency = self.root / "fake-deps.ps1"
        self.dependency.write_text(
            DEPENDENCY_TEMPLATE.replace("__FIXTURE__", str(self.fixture)).replace("__RECORD__", str(self.record_dir)),
            encoding="utf-8",
        )

    # --- state helpers
    def write_state(self, miss: int = 0, attempts: list[datetime] | None = None,
                    healthy_since: datetime | None = None) -> None:
        body = {
            "schema": "ut-app-autorecover-state.v1",
            "miss": miss,
            "attempts": [iso(a) for a in (attempts or [])],
            "healthy_since": iso(healthy_since) if healthy_since else None,
        }
        self.state.write_text(json.dumps(body), encoding="utf-8")

    def read_state(self) -> dict | None:
        if not self.state.exists():
            return None
        return json.loads(self.state.read_text(encoding="utf-8-sig"))

    @property
    def started(self) -> bool:
        return (self.record_dir / "start-called.txt").exists()

    @property
    def state_at_start(self) -> dict:
        return json.loads((self.record_dir / "start-called.txt").read_text(encoding="utf-8-sig"))

    @property
    def launcher_pids(self) -> list[int]:
        path = self.record_dir / "pids.txt"
        return [int(x) for x in path.read_text(encoding="utf-8-sig").split()] if path.exists() else []

    def run(self, *extra: str, now: datetime | None = NOW) -> Result:
        self.fixture.write_text(json.dumps({
            "listening": self.listening,
            "task_error": self.task_error,
            "snapshot_error": self.snapshot_error,
            "tasks": self.tasks,
            "snapshots": [{"processes": s} for s in self.snapshots],
        }), encoding="utf-8")
        args = [
            "-Port", str(self.port), "-TaskName", FAKE_TASK,
            "-StatePath", str(self.state), "-GaveUpPath", str(self.gaveup), "-LogPath", str(self.log),
            "-MarkerPath", str(self.marker), "-UvicornLogDir", str(self.uvicorn_dir),
            "-DependencyScript", str(self.dependency),
        ]
        if now is not None:
            args += ["-NowUtc", iso(now)]
        args += list(extra)
        began = time.monotonic()
        proc = _launch(args)
        seconds = time.monotonic() - began
        codes = []
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].isupper():
                codes.append(parts[1])
        return Result(proc.returncode, proc.stdout, proc.stderr, codes, seconds)


def proc(name: str, cmd: str | None, started: datetime | None = None, pid: int = 4242) -> dict:
    return {"ProcessId": pid, "Name": name, "CommandLine": cmd, "StartTime": iso(started) if started else None}


@pytest.fixture
def env(tmp_path: pathlib.Path) -> Env:
    return Env(tmp_path / "autorecover")


def _assert_triggered(result: Result, env: Env) -> None:
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.codes[-1] == "RECOVER_TRIGGERED", result.stdout
    assert env.started


def _assert_not_triggered(result: Result, env: Env, code: str) -> None:
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.codes[-1] == code, result.stdout
    assert not env.started


# ---------------------------------------------------------------- 測試守門（§7.A 開頭的故意違規）

def test_guard_refuses_invocation_that_would_reach_production(monkeypatch: pytest.MonkeyPatch) -> None:
    def must_not_launch(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("守門失效：未覆寫的呼叫真的被執行了")

    monkeypatch.setattr(subprocess, "run", must_not_launch)
    with pytest.raises(ProductionTargetRefused):
        _launch([])
    with pytest.raises(ProductionTargetRefused):
        _launch(["-Port", "8769"])
    full = ["-Port", "8769", "-TaskName", FAKE_TASK, "-StatePath", "C:\\tmp\\s.json", "-GaveUpPath", "C:\\tmp\\g",
            "-LogPath", "C:\\tmp\\l.log", "-MarkerPath", "C:\\tmp\\m", "-UvicornLogDir", "C:\\tmp",
            "-DependencyScript", "C:\\tmp\\d.ps1"]
    with pytest.raises(ProductionTargetRefused):
        _launch([*full[:2], "-TaskName", "UT-CS-Bot-Autostart", *full[4:]])
    with pytest.raises(ProductionTargetRefused):
        _launch([*full[:4], "-StatePath", "D:\\cs-bot\\.tmp-deploy-logs\\ut-app-autorecover-state.json", *full[6:]])


# ---------------------------------------------------------------- A.1 常數與禁令

def _ast_query(body: str) -> str:
    source = str(SCRIPT).replace("'", "''")
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        f"$ast = [System.Management.Automation.Language.Parser]::ParseFile('{source}', [ref]$null, [ref]$null)\n"
        + body
    )
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_a1_constant_defaults_match_contract() -> None:
    out = _ast_query(
        "$pairs = [ordered]@{}\n"
        "foreach ($p in $ast.ParamBlock.Parameters) { if ($p.DefaultValue) { $pairs[$p.Name.VariablePath.UserPath] = $p.DefaultValue.SafeGetValue() } }\n"
        "ConvertTo-Json -InputObject $pairs -Compress\n"
    )
    defaults = json.loads(out)
    assert defaults == {
        "Port": 8000,
        "TaskName": "UT-CS-Bot-Autostart",
        "StatePath": "D:\\cs-bot\\.tmp-deploy-logs\\ut-app-autorecover-state.json",
        "GaveUpPath": "D:\\cs-bot\\.tmp-deploy-logs\\ut-app-autorecover.gaveup",
        "LogPath": "D:\\cs-bot\\.tmp-deploy-logs\\ut-app-autorecover.log",
        "MarkerPath": "D:\\cs-bot\\.tmp-deploy-logs\\ut-maintenance.marker",
        "UvicornLogDir": "D:\\cs-bot-runtime\\.tmp-deploy-logs",
        "MarkerTtlMinutes": 15,
        "MarkerFutureLimitMinutes": 60,
        "RecentSeconds": 180,
        "MissThreshold": 2,
        "Backoff1Minutes": 5,
        "Backoff2Minutes": 10,
        "BackoffMaxMinutes": 60,
        "HealthyClearMinutes": 10,
        "LogCopiesKeep": 20,
        "NowUtc": "",
        "DependencyScript": "",
    }


def test_a1_no_kill_no_wait_commands_or_methods() -> None:
    out = _ast_query(
        "$cmds = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] }, $true) | ForEach-Object { $_.GetCommandName() }\n"
        "$members = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.InvokeMemberExpressionAst] }, $true) | ForEach-Object { $_.Member.Extent.Text }\n"
        "ConvertTo-Json -InputObject ([ordered]@{ commands = @($cmds | Where-Object { $_ }); members = @($members) }) -Compress\n"
    )
    found = json.loads(out)
    commands = {c.lower() for c in found["commands"]}
    members = {m.lower() for m in found["members"]}
    for forbidden in ("stop-process", "taskkill", "taskkill.exe", "wait-ready", "start-sleep", "kill", "spps"):
        assert forbidden not in commands, forbidden
    for forbidden in ("kill", "sleep", "terminate", "terminateprocess"):
        assert forbidden not in members, forbidden
    # 確認查詢本身有看到東西，免得空清單讓上面永遠通過。
    assert "start-scheduledtask" in commands
    assert "parse" in members


def test_a1_last_task_result_is_never_a_branch_condition() -> None:
    out = _ast_query(
        "$conds = @()\n"
        "$conds += $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.IfStatementAst] }, $true) | ForEach-Object { $_.Clauses | ForEach-Object { $_.Item1.Extent.Text } }\n"
        "$conds += $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.SwitchStatementAst] }, $true) | ForEach-Object { $_.Condition.Extent.Text; $_.Clauses | ForEach-Object { $_.Item1.Extent.Text } }\n"
        "$conds += $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.LoopStatementAst] }, $true) | ForEach-Object { if ($_.Condition) { $_.Condition.Extent.Text } }\n"
        "$conds += $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -in @('Where-Object','where','?') }, $true) | ForEach-Object { $_.Extent.Text }\n"
        "$conds += $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.BinaryExpressionAst] -and $n.Operator.ToString() -match '^(I|C)?(Eq|Ne|Gt|Ge|Lt|Le|Like|NotLike|Match|NotMatch|And|Or)$' }, $true) | ForEach-Object { $_.Extent.Text }\n"
        "ConvertTo-Json -InputObject @($conds) -Compress\n"
    )
    conditions = json.loads(out)
    assert len(conditions) > 20
    offenders = [c for c in conditions if "lasttaskresult" in c.lower()]
    assert offenders == []


def test_a1_state_sentinel_writes_use_temp_file_then_move() -> None:
    out = _ast_query(
        "$fns = @{}\n"
        "$ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true) | ForEach-Object { $fns[$_.Name] = $_.Body.Extent.Text }\n"
        "$writers = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -in @('Set-Content','Out-File','Add-Content','New-Item','Move-Item') }, $true) | ForEach-Object {\n"
        "  $fn = $_.Parent; while ($fn -and $fn -isnot [System.Management.Automation.Language.FunctionDefinitionAst]) { $fn = $fn.Parent }\n"
        "  [ordered]@{ cmd = $_.GetCommandName(); fn = $(if ($fn) { $fn.Name } else { '' }); text = $_.Extent.Text } }\n"
        "ConvertTo-Json -InputObject ([ordered]@{ writers = @($writers); atomic = $fns['Write-UtAtomicFile']; save = $fns['Save-UtState'] }) -Depth 4 -Compress\n"
    )
    found = json.loads(out)
    content_writers = [w for w in found["writers"] if w["cmd"] in ("Set-Content", "Out-File")]
    assert content_writers and all(w["fn"] == "Write-UtAtomicFile" for w in content_writers), content_writers
    assert all("$tmp" in w["text"] for w in content_writers)
    assert [w["fn"] for w in found["writers"] if w["cmd"] == "Add-Content"] == ["Write-UtLog"]
    atomic = found["atomic"]
    assert atomic.index("Set-Content") < atomic.index("Move-Item")
    assert "Write-UtAtomicFile" in found["save"]
    source = SCRIPT.read_text(encoding="utf-8")
    gaveup_writes = [line for line in source.splitlines() if "-Path $GaveUpPath" in line]
    assert gaveup_writes and all("Write-UtAtomicFile" in line for line in gaveup_writes)


def test_a1_single_run_with_fake_dependencies_is_fast(env: Env) -> None:
    env.write_state(miss=1)
    result = env.run()
    _assert_triggered(result, env)
    assert result.seconds < 10


# ---------------------------------------------------------------- A.2 第 1 列

def test_a2_missing_state_is_empty_and_not_reported(env: Env) -> None:
    result = env.run()
    _assert_not_triggered(result, env, "MISS_1_WAIT")
    assert "STATE_RESET" not in result.codes
    assert env.read_state()["miss"] == 1


@pytest.mark.parametrize("content", [
    "{not json",
    json.dumps({"schema": "other.v1", "miss": 1, "attempts": [], "healthy_since": None}),
    json.dumps({"schema": "ut-app-autorecover-state.v1", "miss": 1, "attempts": []}),
    json.dumps({"schema": "ut-app-autorecover-state.v1", "miss": "x", "attempts": [], "healthy_since": None}),
])
def test_a2_corrupt_state_resets_and_ends_round(env: Env, content: str) -> None:
    env.state.write_text(content, encoding="utf-8")
    result = env.run()
    _assert_not_triggered(result, env, "STATE_RESET")
    assert result.codes == ["STATE_RESET"]
    assert env.read_state() == {"schema": "ut-app-autorecover-state.v1", "miss": 0, "attempts": [], "healthy_since": None}


def test_a2_two_separate_processes_share_state_for_consecutive_misses(env: Env) -> None:
    first = env.run()
    _assert_not_triggered(first, env, "MISS_1_WAIT")
    second = env.run()
    _assert_triggered(second, env)
    pids = env.launcher_pids
    assert len(pids) == 2 and pids[0] != pids[1]
    assert env.read_state()["miss"] == 0
    assert times(env.read_state()["attempts"]) == [NOW]


# ---------------------------------------------------------------- A.3 第 2 列

def _valid_marker(env: Env, until: datetime) -> None:
    env.marker.write_text(json.dumps({"until": iso(until), "holder": "test", "pid": 1}), encoding="utf-8")


def _corrupt_marker(env: Env, written: datetime, body: str = "{broken") -> None:
    env.marker.write_text(body, encoding="utf-8")
    ts = written.timestamp()
    os.utime(env.marker, (ts, ts))


@pytest.mark.parametrize("until_offset", [timedelta(minutes=5), timedelta(minutes=30)])
def test_a3_valid_future_marker_blocks_and_resets_miss(env: Env, until_offset: timedelta) -> None:
    env.write_state(miss=1)
    _valid_marker(env, NOW + until_offset)
    result = env.run()
    _assert_not_triggered(result, env, "MAINTENANCE_SKIP")
    assert env.read_state()["miss"] == 0


def test_a3_valid_expired_marker_does_not_block(env: Env) -> None:
    env.write_state(miss=1)
    _valid_marker(env, NOW - timedelta(seconds=1))
    _assert_triggered(env.run(), env)


def test_a3_absent_marker_does_not_block(env: Env) -> None:
    env.write_state(miss=1)
    assert not env.marker.exists()
    _assert_triggered(env.run(), env)


@pytest.mark.parametrize("written,body", [
    (NOW - timedelta(minutes=14, seconds=59), "{broken"),
    (NOW + timedelta(minutes=30), "{broken"),
    (NOW - timedelta(minutes=1), json.dumps({"holder": "no-until"})),
])
def test_a3_corrupt_marker_fails_closed_within_limits(env: Env, written: datetime, body: str) -> None:
    env.write_state(miss=1)
    _corrupt_marker(env, written, body)
    result = env.run()
    _assert_not_triggered(result, env, "MARKER_FAILCLOSED")
    assert env.read_state()["miss"] == 0


@pytest.mark.parametrize("written", [
    NOW - timedelta(minutes=15, seconds=1),
    NOW + timedelta(minutes=61),
])
def test_a3_corrupt_marker_stops_blocking_outside_limits(env: Env, written: datetime) -> None:
    env.write_state(miss=1)
    _corrupt_marker(env, written)
    _assert_triggered(env.run(), env)


# ---------------------------------------------------------------- A.4 第 3 列

def test_a4_listening_is_healthy_and_resets_miss(env: Env) -> None:
    env.listening = True
    env.write_state(miss=1)
    result = env.run()
    _assert_not_triggered(result, env, "HEALTHY_SKIP")
    state = env.read_state()
    assert state["miss"] == 0
    assert parse_time(state["healthy_since"]) == NOW


def test_a4_healthy_for_nine_minutes_keeps_attempts(env: Env) -> None:
    attempt = NOW - timedelta(minutes=30)
    env.listening = True
    env.write_state(attempts=[attempt], healthy_since=NOW - timedelta(minutes=9))
    env.gaveup.write_text("{}", encoding="utf-8")
    result = env.run()
    _assert_not_triggered(result, env, "HEALTHY_SKIP")
    assert times(env.read_state()["attempts"]) == [attempt]
    assert env.gaveup.exists()
    assert "RECOVERY_RESET_BY_HEALTHY" not in result.codes


def test_a4_continuously_healthy_ten_minutes_clears_attempts_and_sentinel(env: Env) -> None:
    env.listening = True
    env.write_state(attempts=[NOW - timedelta(minutes=30)], healthy_since=NOW - timedelta(minutes=10, seconds=1))
    env.gaveup.write_text("{}", encoding="utf-8")
    result = env.run()
    _assert_not_triggered(result, env, "HEALTHY_SKIP")
    assert "RECOVERY_RESET_BY_HEALTHY" in result.codes
    assert env.read_state()["attempts"] == []
    assert not env.gaveup.exists()


def test_a4_one_round_not_listening_resets_healthy_since(env: Env) -> None:
    env.write_state(healthy_since=NOW - timedelta(minutes=9))
    result = env.run()
    _assert_not_triggered(result, env, "MISS_1_WAIT")
    assert env.read_state()["healthy_since"] is None
    env.listening = True
    later = NOW + timedelta(minutes=2)
    env.run(now=later)
    assert parse_time(env.read_state()["healthy_since"]) == later


# ---------------------------------------------------------------- A.5 第 4–6 列

def test_a5_sentinel_means_gave_up(env: Env) -> None:
    env.write_state(miss=1)
    env.gaveup.write_text("{}", encoding="utf-8")
    _assert_not_triggered(env.run(), env, "RECOVER_GAVE_UP")


def test_a5_corrupt_state_with_sentinel_resets_then_gives_up_next_round(env: Env) -> None:
    env.state.write_text("{broken", encoding="utf-8")
    env.gaveup.write_text("{}", encoding="utf-8")
    first = env.run()
    _assert_not_triggered(first, env, "STATE_RESET")
    assert env.gaveup.exists()
    second = env.run()
    _assert_not_triggered(second, env, "RECOVER_GAVE_UP")
    assert env.gaveup.exists()


def test_a5_missing_autostart_task_is_dependency_unavailable(env: Env) -> None:
    env.write_state(miss=1)
    env.task_error = True
    _assert_not_triggered(env.run(), env, "DEPENDENCY_UNAVAILABLE")


@pytest.mark.parametrize("state,ltr", [("Running", 0), ("Queued", 0), ("Running", 267009)])
def test_a5_autostart_running_or_queued_is_starting(env: Env, state: str, ltr: int) -> None:
    env.write_state(miss=1)
    env.tasks = [{"State": state, "LastTaskResult": ltr}]
    _assert_not_triggered(env.run(), env, "STARTING_SKIP")
    assert env.read_state()["miss"] == 1


# ---------------------------------------------------------------- A.6 第 7 列

@pytest.mark.parametrize("name,cmd", [
    ("powershell.exe", 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "D:\\cs-bot\\bin\\start-ut-cs-bot.ps1"'),
    ("powershell.exe", 'powershell.exe -File D:\\cs-bot\\bin\\start-ut-cs-bot.ps1 -Port 8000'),
    ("powershell.exe", 'powershell.exe -File D:\\cs-bot\\bin\\start-ut-cs-bot.ps1 -Port:8000'),
    ("pwsh.exe", 'pwsh.exe -File D:\\CS-BOT\\BIN\\START-UT-CS-BOT.PS1 -port 8000'),
])
@pytest.mark.parametrize("miss", [0, 1])
def test_a6_manual_start_script_blocks(env: Env, name: str, cmd: str, miss: int) -> None:
    # miss=0 這組不能省：miss=1 時就算第 7 列被拿掉，第 11 列 ③ 的重查也會攔下，
    # 測試照樣綠（AR2 突變 M09 存活的原因）。miss=0 時少了第 7 列會變成 MISS_1_WAIT、miss 被加 1。
    env.write_state(miss=miss)
    env.snapshots = [[proc(name, cmd, NOW - timedelta(minutes=3))]]
    _assert_not_triggered(env.run(), env, "MANUAL_START_SKIP")
    assert env.read_state()["miss"] == miss


def test_a6_manual_start_on_other_port_does_not_block(env: Env) -> None:
    env.write_state(miss=1)
    env.snapshots = [[proc("powershell.exe", "powershell.exe -File D:\\cs-bot\\bin\\start-ut-cs-bot.ps1 -Port 8200")]]
    _assert_triggered(env.run(), env)


def test_a6_unreadable_command_line_is_logged_not_blocking(env: Env) -> None:
    env.write_state(miss=1)
    env.snapshots = [[proc("powershell.exe", None, pid=777)]]
    result = env.run()
    _assert_triggered(result, env)
    assert "CMDLINE_UNREADABLE" in result.codes
    assert "pid=777" in result.stdout


def test_a6_process_snapshot_failure_does_not_stop_recovery(env: Env) -> None:
    # Grok r1 Minor 2：CIM 讀不到時若整輪 UNEXPECTED_ERROR，每 2 分鐘都一樣，永遠不救。
    env.write_state(miss=1)
    env.snapshot_error = True
    result = env.run()
    _assert_triggered(result, env)
    assert result.codes.count("PROCESS_SNAPSHOT_UNAVAILABLE") == 2
    assert "UNEXPECTED_ERROR" not in result.codes


# ---------------------------------------------------------------- A.7 第 8 列

UVICORN = "D:\\cs-bot\\.venv\\Scripts\\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port {port}"


def test_a7_recent_uvicorn_is_starting(env: Env) -> None:
    env.write_state(miss=1)
    env.snapshots = [[proc("python.exe", UVICORN.format(port=8000), NOW - timedelta(seconds=170), pid=9001)]]
    result = env.run()
    _assert_not_triggered(result, env, "STARTING_SKIP")
    assert "pid=9001" in result.stdout
    assert env.read_state()["miss"] == 1


def test_a7_old_uvicorn_is_orphan_and_does_not_block(env: Env) -> None:
    env.write_state(miss=1)
    env.snapshots = [[proc("python.exe", UVICORN.format(port=8000), NOW - timedelta(seconds=190))]]
    result = env.run()
    _assert_triggered(result, env)
    assert "ORPHAN_SEEN" in result.codes


def test_a7_port_prefix_match_does_not_count(env: Env) -> None:
    env.write_state(miss=1)
    env.snapshots = [[proc("python.exe", UVICORN.format(port=80000), NOW - timedelta(seconds=10))]]
    _assert_triggered(env.run(), env)


# ---------------------------------------------------------------- A.8 第 9–10 列

def _attempts(k: int, since_last: timedelta) -> list[datetime]:
    last = NOW - since_last
    return [last - timedelta(minutes=20 * (k - 1 - i)) for i in range(k)]


def test_a8_first_miss_waits(env: Env) -> None:
    env.write_state(miss=0)
    _assert_not_triggered(env.run(), env, "MISS_1_WAIT")
    assert env.read_state()["miss"] == 1


def test_a8_second_miss_triggers_and_resets_miss(env: Env) -> None:
    env.write_state(miss=1)
    _assert_triggered(env.run(), env)
    state = env.read_state()
    assert state["miss"] == 0
    assert times(state["attempts"]) == [NOW]


@pytest.mark.parametrize("k,since,miss,expected", [
    (1, timedelta(minutes=4, seconds=59), 1, "RECOVER_BACKOFF"),
    (1, timedelta(minutes=5, seconds=1), 0, "MISS_1_WAIT"),
    (1, timedelta(minutes=5, seconds=1), 1, "RECOVER_TRIGGERED"),
    (2, timedelta(minutes=9, seconds=59), 1, "RECOVER_BACKOFF"),
    (2, timedelta(minutes=10, seconds=1), 0, "MISS_1_WAIT"),
    (2, timedelta(minutes=10, seconds=1), 1, "RECOVER_TRIGGERED"),
    (3, timedelta(minutes=59, seconds=59), 1, "RECOVER_BACKOFF"),
])
def test_a8_backoff_boundaries(env: Env, k: int, since: timedelta, miss: int, expected: str) -> None:
    env.write_state(miss=miss, attempts=_attempts(k, since))
    result = env.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.codes[-1] == expected, result.stdout
    assert env.started == (expected == "RECOVER_TRIGGERED")
    if expected == "RECOVER_TRIGGERED":
        assert len(env.read_state()["attempts"]) == k + 1


def test_a8_third_attempt_plus_sixty_minutes_gives_up_without_starting(env: Env) -> None:
    env.write_state(miss=1, attempts=_attempts(3, timedelta(minutes=60, seconds=1)))
    result = env.run()
    _assert_not_triggered(result, env, "RECOVER_GAVE_UP")
    assert env.gaveup.exists()
    assert len(env.read_state()["attempts"]) == 3


@pytest.mark.parametrize("ltr", [0, 2, 3, 4, 5, 6, 7])
def test_a8_last_task_result_never_changes_the_decision(tmp_path: pathlib.Path, ltr: int) -> None:
    a = Env(tmp_path / "fixture-a")
    a.tasks = [{"State": "Ready", "LastTaskResult": ltr}]
    a.write_state(miss=1)
    result_a = a.run()
    assert result_a.codes == ["RECOVER_TRIGGERED"], result_a.stdout
    assert a.started

    b = Env(tmp_path / "fixture-b")
    b.tasks = [{"State": "Ready", "LastTaskResult": ltr}]
    b.write_state(miss=1, attempts=[NOW - timedelta(minutes=3)])
    result_b = b.run()
    assert result_b.codes == ["RECOVER_BACKOFF"], result_b.stdout
    assert not b.started


def test_a8_future_attempt_is_treated_as_now(env: Env) -> None:
    env.write_state(miss=1, attempts=[NOW + timedelta(minutes=30)])
    result = env.run()
    _assert_not_triggered(result, env, "RECOVER_BACKOFF")
    assert times(env.read_state()["attempts"]) == [NOW]
    next_at = re.search(r"next=(\S+)", result.stdout)
    assert next_at and parse_time(next_at.group(1)) == NOW + timedelta(minutes=5)


def test_a8_future_attempts_do_not_clear_the_quota(env: Env) -> None:
    future = NOW + timedelta(minutes=90)
    env.write_state(miss=1, attempts=[future, future, future])
    result = env.run()
    _assert_not_triggered(result, env, "RECOVER_BACKOFF")
    assert times(env.read_state()["attempts"]) == [NOW] * 3
    assert "k=3" in result.stdout


def test_a8_future_healthy_since_is_treated_as_now(env: Env) -> None:
    env.listening = True
    env.write_state(attempts=[NOW - timedelta(minutes=30)], healthy_since=NOW + timedelta(hours=2))
    result = env.run()
    _assert_not_triggered(result, env, "HEALTHY_SKIP")
    state = env.read_state()
    assert parse_time(state["healthy_since"]) == NOW
    assert len(state["attempts"]) == 1


# ---------------------------------------------------------------- A.9 第 11 列

def _write_uvicorn_logs(env: Env, existing_copies: int = 0) -> None:
    (env.uvicorn_dir / f"ut-uvicorn-{env.port}.out.log").write_text("current out", encoding="utf-8")
    (env.uvicorn_dir / f"ut-uvicorn-{env.port}.err.log").write_text("current err", encoding="utf-8")
    for i in range(existing_copies):
        stamp = (NOW - timedelta(hours=i + 1)).strftime("%Y%m%dT%H%M%S000Z")
        for kind in ("out", "err"):
            (env.uvicorn_dir / f"ut-uvicorn-{env.port}.{stamp}.{kind}.log").write_text(f"old {i}", encoding="utf-8")
    (env.uvicorn_dir / "unrelated.log").write_text("keep me", encoding="utf-8")


def _copies(env: Env, kind: str) -> list[pathlib.Path]:
    return sorted(env.uvicorn_dir.glob(f"ut-uvicorn-{env.port}.*T*Z.{kind}.log"))


def test_a9_trigger_preserves_logs_and_keeps_twenty_copies(env: Env) -> None:
    env.write_state(miss=1)
    _write_uvicorn_logs(env, existing_copies=22)
    _assert_triggered(env.run(), env)
    stamp = NOW.strftime("%Y%m%dT%H%M%S000Z")
    for kind in ("out", "err"):
        copies = _copies(env, kind)
        assert len(copies) == 20
        newest = env.uvicorn_dir / f"ut-uvicorn-{env.port}.{stamp}.{kind}.log"
        assert newest in copies
        assert newest.read_text(encoding="utf-8") == f"current {kind}"
    assert (env.uvicorn_dir / "unrelated.log").exists()


def test_a9_log_preserve_failure_still_triggers(env: Env) -> None:
    env.write_state(miss=1)
    _write_uvicorn_logs(env)
    source = env.uvicorn_dir / f"ut-uvicorn-{env.port}.out.log"
    with open(source, "r+b") as handle:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, source.stat().st_size)
        try:
            result = env.run()
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, source.stat().st_size)
    _assert_triggered(result, env)
    assert "LOG_PRESERVE_FAILED" in result.codes


def test_a9_recheck_task_state_before_trigger(env: Env) -> None:
    env.write_state(miss=1)
    env.tasks = [{"State": "Ready", "LastTaskResult": 0}, {"State": "Running", "LastTaskResult": 0}]
    _assert_not_triggered(env.run(), env, "ALREADY_RUNNING_SKIP")
    assert env.read_state()["attempts"] == []


def test_a9_recheck_manual_start_before_trigger(env: Env) -> None:
    env.write_state(miss=1)
    manual = proc("powershell.exe", "powershell.exe -File D:\\cs-bot\\bin\\start-ut-cs-bot.ps1")
    env.snapshots = [[], [manual]]
    _assert_not_triggered(env.run(), env, "MANUAL_START_SKIP")
    assert env.read_state()["attempts"] == []


def test_a9_state_is_written_before_start_scheduled_task(env: Env) -> None:
    env.write_state(miss=1, attempts=[NOW - timedelta(minutes=30)])
    _assert_triggered(env.run(), env)
    at_start = env.state_at_start
    assert parse_time(at_start["attempts"][-1]) == NOW
    assert len(at_start["attempts"]) == 2
    assert at_start["miss"] == 0


# ---------------------------------------------------------------- A.10 DryRun

def test_a10_dry_run_reports_but_does_not_act(env: Env) -> None:
    env.write_state(miss=1)
    _write_uvicorn_logs(env)
    before = env.state.read_bytes()
    result = env.run("-DryRun")
    _assert_not_triggered(result, env, "DRYRUN_WOULD_TRIGGER")
    assert env.state.read_bytes() == before
    assert _copies(env, "out") == [] and _copies(env, "err") == []
