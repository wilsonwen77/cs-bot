"""營運用 PowerShell 腳本：打錯參數名要當場失敗（intent ut-ps1-cmdletbinding-20260918）。

沒有 [CmdletBinding()] 的腳本會把不認識的具名參數默默塞進 $args、照常以 0 離開。
2026-09-18 實例：`install_health_schedule.ps1 -AlertMaiTo x` → exit 0、收件人仍是關閉；
維護標記 `-Aquire` 打錯 → 什麼都沒做卻回報成功，部署就會在沒有標記下重啟。

這一檔守三件事：
1. 9 支腳本用 PowerShell 自己的語法樹解析：沒有錯誤、有腳本層 param、param 上有 CmdletBinding。
   （filter 與 setup 原本沒有腳本層 param()。只加 CmdletBinding、不加 param() 的話，在這兩支的寫法下
   **不會**語法錯誤——它會被當成下一個賦值敘述的屬性、安靜地不起作用（2026-09-18 14:03 實測）。
   所以「有腳本層 param」這條斷言是唯一抓得到它的地方。）
2. 能安全執行的三支，真的用打錯的參數名跑一次：必須非零離開、訊息是 PowerShell 的
   「A parameter cannot be found」。**其餘五支（start、deploy、autorecover、watchdog、setup）只做語法樹檢查，
   絕不執行**——萬一 CmdletBinding 被拿掉，打錯的參數會被吞掉、腳本本體就真的跑起來。
3. 無 BOM 的四支仍無 BOM、仍是純 ASCII（5.1 會用 cp950 讀無 BOM 的檔，中文會讀壞）。
"""
from __future__ import annotations

import json
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("powershell.exe") or shutil.which("powershell")

pytestmark = pytest.mark.skipif(not POWERSHELL, reason="Windows PowerShell is required")

SCRIPTS = [
    "bin/ut-maintenance-marker.ps1",
    "bin/ut-app-autorecover.ps1",
    "bin/start-ut-cs-bot.ps1",
    "bin/deploy-ut-cs-bot.ps1",
    "scripts/install_ut_app_autorecover_schedule.ps1",
    "scripts/stop-ut-cs-bot-graceful.ps1",
    "scripts/ut-tunnel-watchdog.ps1",
    "scripts/ut-tunnel-process-filter.ps1",
    "scripts/setup-windows.ps1",
]
BOMLESS = [
    "scripts/ut-tunnel-watchdog.ps1",
    "scripts/ut-tunnel-process-filter.ps1",
    "tests/ut_tunnel_process_filter_probe.ps1",
    "evidence/ut-runtime-recovery-20260915-pre-start-script.ps1",
]
NOT_FOUND = "A parameter cannot be found"

AST_PROBE = r"""
$errs = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($args[0], [ref]$null, [ref]$errs)
$pb = $ast.ParamBlock
$functions = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $false) | ForEach-Object { $_.Name })
[pscustomobject]@{
  parse_errors = @($errs).Count
  has_param = [bool]$pb
  attributes = @($(if ($pb) { $pb.Attributes | ForEach-Object { $_.TypeName.FullName } }))
  functions = $functions
} | ConvertTo-Json -Compress
"""


def _as_list(value) -> list:
    """ConvertTo-Json 把只有一個元素的陣列寫成純量——不處理的話「有 CmdletBinding」會被逐字元比對而永遠不成立。"""
    if value is None:
        return []
    return [value] if isinstance(value, str) else list(value)


def _ast(rel: str) -> dict:
    proc = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
                           f"& {{ {AST_PROBE} }} '{ROOT / rel}'"],
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout.strip())
    data["attributes"] = _as_list(data.get("attributes"))
    data["functions"] = _as_list(data.get("functions"))
    return data


def _run(rel: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                           "-File", str(ROOT / rel), *args],
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)


def _pid_that_does_not_exist() -> int:
    """回傳一個此刻確定不存在的 PID。graceful 看到不存在的 PID 會在第一步 exit 2，
    不會附掛任何主控台、也不會送任何訊號。"""
    for candidate in (4194300, 4194296, 4194292, 4194288):
        proc = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
                               f"if (Get-Process -Id {candidate} -ErrorAction SilentlyContinue) {{ 'ALIVE' }} else {{ 'GONE' }}"],
                              capture_output=True, text=True, timeout=60)
        if proc.stdout.strip() == "GONE":
            return candidate
    raise AssertionError("could not find a PID that is certainly not running")


# ------------------------------------------------------------------ 1. 語法樹：九支都要

@pytest.mark.parametrize("rel", SCRIPTS)
def test_every_script_parses_and_binds_its_parameters(rel):
    info = _ast(rel)
    assert info["parse_errors"] == 0, f"{rel} has parse errors"
    assert info["has_param"], f"{rel} has no script-level param block"
    assert "CmdletBinding" in info["attributes"], f"{rel} param block lacks [CmdletBinding()]: {info['attributes']}"


# ------------------------------------------------------------------ 2. 能安全執行的三支：打錯要非零

def test_marker_with_a_misspelled_switch_fails_and_writes_nothing(tmp_path):
    marker = tmp_path / "maintenance.marker"
    proc = _run("bin/ut-maintenance-marker.ps1", "-Aquire", "-Minutes", "15", "-Holder", "typo", "-MarkerPath", str(marker))
    assert proc.returncode != 0
    assert NOT_FOUND in proc.stdout + proc.stderr
    assert not marker.exists(), "a typo must not leave a marker behind"


def test_marker_with_an_extra_positional_argument_fails(tmp_path):
    """多塞一個沒名字的值。注意形狀：所有非開關參數都先以具名填滿，多的那一個才沒有位置可綁，
    才會是「positional parameter cannot be found」。若還有空著的位置參數（例如只給 -Acquire），
    多的值會被綁到下一個空位 -Minutes、變成型別轉換錯誤——同樣非零，但不是這條要證明的東西
    （2026-09-18 13:58 第一版就是這樣寫錯的）。"""
    marker = tmp_path / "maintenance.marker"
    proc = _run("bin/ut-maintenance-marker.ps1", "-Acquire", "-Minutes", "15", "-Holder", "h",
                "-HolderPid", "1", "-MarkerPath", str(marker), "stray")
    assert proc.returncode != 0
    assert "positional parameter cannot be found" in proc.stdout + proc.stderr
    assert not marker.exists()


def test_marker_with_correct_parameters_still_acquires_and_releases(tmp_path):
    marker = tmp_path / "maintenance.marker"
    acquired = _run("bin/ut-maintenance-marker.ps1", "-Acquire", "-Minutes", "15", "-Holder", "cb-test",
                    "-HolderPid", "12345", "-MarkerPath", str(marker))
    assert acquired.returncode == 0, acquired.stdout + acquired.stderr
    body = json.loads(marker.read_text(encoding="utf-8-sig"))
    assert body["holder"] == "cb-test" and body["pid"] == 12345
    released = _run("bin/ut-maintenance-marker.ps1", "-Release", "-MarkerPath", str(marker))
    assert released.returncode == 0, released.stdout + released.stderr
    assert not marker.exists()


def test_autorecover_installer_with_a_misspelled_switch_fails():
    # 安裝腳本預設就是試跑；即使有人拿掉 CmdletBinding，打錯的 -Aply 被吞掉後跑的也只是試跑。
    proc = _run("scripts/install_ut_app_autorecover_schedule.ps1", "-Aply")
    assert proc.returncode != 0
    assert NOT_FOUND in proc.stdout + proc.stderr


def test_graceful_stop_with_a_misspelled_parameter_fails():
    """注意：這一支在加 CmdletBinding 之前就已經會拒絕打錯的參數——ProcessId 帶 [Parameter(Mandatory)]，
    本來就是進階腳本（2026-09-18 14:03 對主樹原版實測）。這條守的是既有行為不要退化。"""
    pid = _pid_that_does_not_exist()
    proc = _run("scripts/stop-ut-cs-bot-graceful.ps1", "-ProcessId", str(pid), "-Forse")
    assert proc.returncode != 0
    assert NOT_FOUND in proc.stdout + proc.stderr


def test_graceful_stop_with_correct_parameters_still_reports_a_missing_process():
    pid = _pid_that_does_not_exist()
    proc = _run("scripts/stop-ut-cs-bot-graceful.ps1", "-ProcessId", str(pid))
    assert proc.returncode == 2, proc.stdout + proc.stderr


# ------------------------------------------------------------------ 3. filter 仍然是可以 dot-source 的函式庫

def test_filter_still_works_when_dot_sourced_like_the_watchdog_does():
    rel = "scripts/ut-tunnel-process-filter.ps1"
    functions = _ast(rel)["functions"]
    assert functions, "the filter defines no functions?"
    names = ",".join(f"'{n}'" for n in functions)
    command = (f". '{ROOT / rel}'; "
               f"$missing = @({names}) | Where-Object {{ -not (Get-Command -Name $_ -CommandType Function -ErrorAction SilentlyContinue) }}; "
               "if ($missing) { 'MISSING ' + ($missing -join ','); exit 3 } else { 'ALL_AVAILABLE'; exit 0 }")
    proc = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command],
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    assert proc.returncode == 0 and "ALL_AVAILABLE" in proc.stdout, proc.stdout + proc.stderr


# ------------------------------------------------------------------ 4. 無 BOM 的四支：位元組級

@pytest.mark.parametrize("rel", BOMLESS)
def test_bomless_scripts_stay_bomless_and_pure_ascii(rel):
    data = (ROOT / rel).read_bytes()
    assert not data.startswith(b"\xef\xbb\xbf"), f"{rel} gained a BOM"
    bad = [i for i, b in enumerate(data) if b >= 128]
    assert not bad, f"{rel} has non-ASCII bytes at {bad[:5]} (5.1 reads BOM-less files as cp950)"
