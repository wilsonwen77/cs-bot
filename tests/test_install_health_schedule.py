"""scripts/install_health_schedule.ps1：CRIT 要通知到人，而且只通知該叫人的那幾種
（intent ut-health-crit-notify-20260918 r2）。

這一檔守兩件事。

一、**寫者與讀者要在同一個地方。** 2026-09-07 到 09-18，排程把報告寫在主樹，
後台橫幅（app/health_banner.py）卻相對正式站的 cwd 去讀，於是恆亮「沒有任何報告」，
09-17 真正的雙 CRIT 從來沒顯示過。當時的測試每一條都自己傳 root=，所以「相對於 cwd」
那條綁定從來沒有被走過。這裡的綁定測試一律不傳 root，而是去比對兩支 PowerShell 的
**參數預設值**（用 PowerShell 自己的 AST 取，不掃原始碼字串——說明文字裡本來就有路徑）。

二、**門檻做在檢查鍵上，不是整體 exit code。** daily_health_check.py 有 11 種 CRIT、
8 種是業務面；業務面不寄是 團隊 2026-09-18 的決定。這裡的行為測試不看產生出來的
指令長什麼樣子，而是把它**真的跑一次**：假的健檢腳本吐出指定的報告、假的寄信程式
記下自己被怎麼呼叫，再看有沒有寄、寄了什麼。
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import PureWindowsPath

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import health_banner  # noqa: E402

INSTALLER = ROOT / "scripts" / "install_health_schedule.ps1"
START_SCRIPT = ROOT / "bin" / "start-ut-cs-bot.ps1"
AUTORECOVER = ROOT / "bin" / "ut-app-autorecover.ps1"
POWERSHELL = shutil.which("powershell.exe") or shutil.which("powershell")

pytestmark = pytest.mark.skipif(not POWERSHELL, reason="Windows PowerShell is required")

INFRA_KEYS = ("service_local", "service_public", "database")
# daily_health_check.py 裡會給 CRIT 的業務面檢查。它們不寄信是決定，不是漏網。
BUSINESS_CRIT_KEYS = (
    "handoff_backlog", "handoff_claim_rate", "message_diversity", "provider_errors",
    "member_core", "gap_metric", "llm_error_handoffs", "taiwan_calendar_cache",
)
RECIPIENT = "ops@example.com"

FAKE_CHECK = '''import os, pathlib, sys
report = os.environ.get("FAKE_REPORT_FILE")
if report:
    sys.stdout.write(pathlib.Path(report).read_text(encoding="utf-8"))
sys.exit(int(os.environ.get("FAKE_EXIT_CODE", "0")))
'''

FAKE_MAILER = '''import json, os, sys
with open(os.environ["FAKE_MAIL_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"python": sys.executable, "argv": sys.argv[1:]}) + "\\n")
'''


@dataclass
class Rig:
    home: pathlib.Path
    root: pathlib.Path
    logs: pathlib.Path
    gaveup: pathlib.Path
    mail_log: pathlib.Path
    reports: pathlib.Path

    @property
    def python(self) -> pathlib.Path:
        return self.root / ".venv" / "Scripts" / "python.exe"

    @property
    def mailer(self) -> pathlib.Path:
        # 2026-10-01：健檢告警改用 cs-bot 自己的 mailer（scripts/send_health_alert.py），
        # 不再是 ~/.claude/scripts/send-mail.py（那支讀到別專案過期密碼、實測 535）。
        return self.root / "scripts" / "send_health_alert.py"


@pytest.fixture
def rig(tmp_path: pathlib.Path) -> Rig:
    """一個假的專案根目錄＋假的使用者家目錄。

    python.exe 是這個 venv 啟動器的複本（連同 pyvenv.cfg），所以排程指令呼叫的是真的直譯器；
    健檢腳本與寄信程式則是假的，只做「吐報告」與「記下被怎麼叫」兩件事。
    """
    home = tmp_path / "home"
    root = tmp_path / "root"
    r = Rig(home=home, root=root, logs=tmp_path / "logs", gaveup=tmp_path / "autorecover.gaveup",
            mail_log=tmp_path / "mail-log.jsonl", reports=tmp_path / "reports")
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "daily_health_check.py").write_text(FAKE_CHECK, encoding="utf-8")
    # 假的寄信程式放在新 mailer 的位置（root/scripts/send_health_alert.py），只記下被怎麼叫。
    r.mailer.write_text(FAKE_MAILER, encoding="utf-8")
    r.python.parent.mkdir(parents=True)
    shutil.copy2(sys.executable, r.python)
    shutil.copy2(pathlib.Path(sys.prefix) / "pyvenv.cfg", root / ".venv" / "pyvenv.cfg")
    r.reports.mkdir()
    return r


def _install(rig: Rig, *extra: str, log_dir: bool = True, gaveup: bool = True) -> subprocess.CompletedProcess[str]:
    """跑安裝腳本（永遠不帶 -Apply）。"""
    assert "-Apply" not in extra, "tests must never register a real scheduled task"
    args = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(INSTALLER),
            "-ProjectRoot", str(rig.root)]
    if gaveup:
        args += ["-GaveUpPath", str(rig.gaveup)]
    if log_dir:
        args += ["-LogDir", str(rig.logs)]
    env = {**os.environ, "USERPROFILE": str(rig.home), "FAKE_MAIL_LOG": str(rig.mail_log)}
    return subprocess.run(args + list(extra), capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env, timeout=120)


def _plan(rig: Rig, *extra: str, log_dir: bool = True) -> dict:
    proc = _install(rig, *extra, log_dir=log_dir)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    lines = [line for line in proc.stdout.splitlines() if line.startswith("plan ")]
    assert lines, proc.stdout
    return json.loads(lines[-1][len("plan "):])


def _report(**statuses: str) -> str:
    checks = [{"key": key, "title": key, "status": status, "detail": "", "advice": "", "data": {}}
              for key, status in statuses.items()]
    worst = max((c["status"] for c in checks), key=["ok", "unknown", "warn", "crit"].index, default="ok")
    return json.dumps({"generated_at": "2026-09-18T08:30:05+08:00",
                       "overall": {"status": worst, "exit_code": {"ok": 0, "unknown": 1, "warn": 1, "crit": 2}[worst]},
                       "checks": checks})


def _healthy(**overrides: str) -> dict[str, str]:
    statuses = {key: "ok" for key in INFRA_KEYS + BUSINESS_CRIT_KEYS}
    statuses.update(overrides)
    return statuses


def _run_schedule(rig: Rig, argument: str, stdout_text: str, exit_code: int) -> tuple[int, list[dict]]:
    """把排程會執行的那一行真的跑一次（跟工作排程器一樣：Execute＋空白＋Arguments）。"""
    report = rig.reports / f"r{len(list(rig.reports.iterdir()))}.txt"
    report.write_text(stdout_text, encoding="utf-8")
    env = {**os.environ, "FAKE_REPORT_FILE": str(report), "FAKE_EXIT_CODE": str(exit_code),
           "FAKE_MAIL_LOG": str(rig.mail_log)}
    if rig.mail_log.exists():
        rig.mail_log.unlink()
    proc = subprocess.run(f'"{POWERSHELL}" {argument}', capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env, timeout=120)
    calls = []
    if rig.mail_log.exists():
        calls = [json.loads(line) for line in rig.mail_log.read_text(encoding="utf-8").splitlines() if line]
    return proc.returncode, calls


def _param_default(script: pathlib.Path, name: str) -> str:
    """用 PowerShell 自己的語法樹取 param() 預設值——註解與說明文字騙不了它。"""
    command = (
        "$errs = $null; "
        f"$ast = [System.Management.Automation.Language.Parser]::ParseFile('{script}', [ref]$null, [ref]$errs); "
        "if (@($errs).Count -gt 0) { throw 'PARSE_ERRORS' }; "
        f"$p = $ast.ParamBlock.Parameters | Where-Object {{ $_.Name.VariablePath.UserPath -eq '{name}' }}; "
        "if (-not $p) { throw 'NO_SUCH_PARAMETER' }; "
        "[Console]::Out.Write($p.DefaultValue.Value)"
    )
    proc = subprocess.run([POWERSHELL, "-NoProfile", "-Command", command], capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=60)
    assert proc.returncode == 0 and proc.stdout, proc.stderr
    return proc.stdout


def _same_windows_path(a: str | PureWindowsPath, b: str | PureWindowsPath) -> bool:
    return str(PureWindowsPath(a)).lower() == str(PureWindowsPath(b)).lower()


# ------------------------------------------------------------------ 一、寫者與讀者在同一個地方

class TestReportLocationBinding:
    def test_default_report_dir_is_the_production_cwd_plus_the_banner_path(self):
        """排程預設寫的目錄 ＝ 正式站 uvicorn 的 cwd ＋ 橫幅讀的相對目錄。

        注意兩支腳本都有 $ProjectRoot，但**同名不同義**：安裝腳本的是主樹（python 與健檢
        腳本在那裡），start 腳本的才是正式站 cwd。比對對象一定是後者。
        """
        production_cwd = _param_default(START_SCRIPT, "ProjectRoot")
        log_dir = _param_default(INSTALLER, "LogDir")
        expected = PureWindowsPath(production_cwd) / PureWindowsPath(*health_banner.REPORT_PATH.parent.parts)
        assert _same_windows_path(log_dir, expected), (log_dir, str(expected))

    def test_the_plan_the_installer_prints_uses_that_same_default(self, rig: Rig):
        """AST 釘的是原始碼；這一條釘參數綁定後、真正會被註冊的那個值。"""
        plan = _plan(rig, log_dir=False)
        production_cwd = _param_default(START_SCRIPT, "ProjectRoot")
        expected = PureWindowsPath(production_cwd) / PureWindowsPath(*health_banner.REPORT_PATH.parent.parts)
        assert _same_windows_path(plan["report_dir"], expected)
        assert _same_windows_path(plan["latest_report"], expected / "health-latest.json")
        assert _same_windows_path(PureWindowsPath(plan["latest_report"]).name, health_banner.REPORT_PATH.name)

    def test_gaveup_default_is_the_file_the_autorecover_task_really_writes(self):
        assert _same_windows_path(_param_default(INSTALLER, "GaveUpPath"),
                                  _param_default(AUTORECOVER, "GaveUpPath"))


# ------------------------------------------------------------------ 二、門檻在檢查鍵上

@pytest.fixture
def armed(rig: Rig) -> tuple[Rig, str]:
    plan = _plan(rig, "-AlertMailTo", RECIPIENT)
    return rig, plan["argument"]


class TestWhoGetsWokenUp:
    @pytest.mark.parametrize("key", INFRA_KEYS)
    def test_an_infrastructure_crit_sends_one_mail(self, armed, key):
        rig, argument = armed
        code, calls = _run_schedule(rig, argument, _report(**_healthy(**{key: "crit"})), 2)
        assert code == 2
        assert len(calls) == 1
        to, subject, body, attachment = calls[0]["argv"]
        assert to == RECIPIENT
        assert f"{key}=crit" in body
        assert "autorecover" not in body
        assert pathlib.Path(attachment).parent == rig.logs

    def test_a_business_crit_alone_sends_nothing_by_wilsons_decision(self, armed):
        """接手率 0 就是 CRIT——安靜的日子也會發生。團隊 2026-09-18：不寄。"""
        rig, argument = armed
        code, calls = _run_schedule(rig, argument, _report(**_healthy(handoff_claim_rate="crit")), 2)
        assert code == 2
        assert calls == []

    def test_every_business_crit_together_still_sends_nothing(self, armed):
        rig, argument = armed
        statuses = _healthy(**{key: "crit" for key in BUSINESS_CRIT_KEYS})
        code, calls = _run_schedule(rig, argument, _report(**statuses), 2)
        assert code == 2
        assert calls == []

    def test_a_warn_day_sends_nothing(self, armed):
        rig, argument = armed
        code, calls = _run_schedule(rig, argument,
                                    _report(**_healthy(handoff_claim_rate="warn", stale_presence="warn")), 1)
        assert code == 1
        assert calls == []

    def test_an_unreadable_report_sends_because_unknown_is_not_fine(self, armed):
        rig, argument = armed
        code, calls = _run_schedule(rig, argument, "Traceback (most recent call last): boom", 3)
        assert code == 3
        assert len(calls) == 1
        assert "report-unreadable" in calls[0]["argv"][2]

    def test_no_output_at_all_sends(self, armed):
        rig, argument = armed
        code, calls = _run_schedule(rig, argument, "", 1)
        assert len(calls) == 1
        assert "report-unreadable" in calls[0]["argv"][2]

    def test_a_report_missing_the_infrastructure_checks_sends(self, armed):
        """JSON 合法但 service_local／database 根本不在＝不知道服務在不在，照寄。"""
        rig, argument = armed
        statuses = _healthy()
        del statuses["service_local"], statuses["database"]
        code, calls = _run_schedule(rig, argument, _report(**statuses), 0)
        assert len(calls) == 1
        assert "service_local=missing" in calls[0]["argv"][2]
        assert "database=missing" in calls[0]["argv"][2]

    def test_the_report_is_still_written_and_the_exit_code_kept_when_mailing(self, armed):
        rig, argument = armed
        code, calls = _run_schedule(rig, argument, _report(**_healthy(database="crit")), 2)
        assert code == 2 and len(calls) == 1
        latest = rig.logs / "health-latest.json"
        assert json.loads(latest.read_text(encoding="utf-8-sig"))["checks"]
        assert "level=CRIT exit=2" in (rig.logs / "health-history.log").read_text(encoding="utf-8")


class TestAutorecoverGaveUp:
    def test_the_gaveup_sentinel_sends_and_says_when(self, armed):
        rig, argument = armed
        rig.gaveup.write_text("gave up", encoding="utf-8")
        os.utime(rig.gaveup, (1789000000, 1789000000))
        code, calls = _run_schedule(rig, argument, _report(**_healthy()), 0)
        assert code == 0
        assert len(calls) == 1
        body = calls[0]["argv"][2]
        assert "autorecover gave up at 2026-09-" in body
        assert "=crit" not in body

    def test_no_sentinel_and_healthy_sends_nothing(self, armed):
        rig, argument = armed
        assert not rig.gaveup.exists()
        code, calls = _run_schedule(rig, argument, _report(**_healthy()), 0)
        assert code == 0
        assert calls == []

    def test_sentinel_and_an_infrastructure_crit_send_one_mail_with_both_reasons(self, armed):
        rig, argument = armed
        rig.gaveup.write_text("gave up", encoding="utf-8")
        code, calls = _run_schedule(rig, argument, _report(**_healthy(service_local="crit")), 2)
        assert len(calls) == 1
        assert "service_local=crit" in calls[0]["argv"][2]
        assert "autorecover gave up" in calls[0]["argv"][2]


class TestWithoutARecipient:
    def test_the_generated_command_has_no_mail_fragment_at_all(self, rig: Rig):
        """「沒有」而不是「有但不執行」：寄信程式、收件人、判斷式都不能出現在指令裡。"""
        argument = _plan(rig)["argument"]
        assert "send_health_alert" not in argument
        assert str(rig.mailer) not in argument
        assert "$reasons" not in argument
        assert "alertKeys" not in argument
        assert "Test-Path -LiteralPath '" + str(rig.gaveup) not in argument

    def test_even_an_infrastructure_crit_sends_nothing(self, rig: Rig):
        argument = _plan(rig)["argument"]
        code, calls = _run_schedule(rig, argument, _report(**_healthy(service_local="crit")), 2)
        assert code == 2
        assert calls == []
        assert not rig.mail_log.exists()


def _refused(proc: subprocess.CompletedProcess[str], code: str, *, before_plan: bool = True) -> None:
    """拒絕要拒絕在**那一個理由**上：只看 returncode != 0 的話，參數名打錯、
    PowerShell 解析失敗都會讓它綠（Grok H5 m3 指出的那一種打偏）。

    before_plan：安裝前置條件的拒絕發生在印出計畫之前；-TestMail 的拒絕則在印完計畫之後
    （計畫本身不改任何東西），所以那一條不檢查計畫有沒有印。"""
    assert proc.returncode != 0
    assert code in proc.stdout + proc.stderr, proc.stdout + proc.stderr
    if before_plan:
        assert "plan " not in proc.stdout


class TestInstallerRefusals:
    @pytest.mark.parametrize("address", ["x'@example.com", "a@b.com; Remove-Item", "two@a.com,three@b.com", "no-at-sign"])
    def test_a_recipient_that_is_not_one_plain_address_is_refused(self, rig: Rig, address):
        _refused(_install(rig, "-AlertMailTo", address), "ALERT_RECIPIENT_INVALID")

    def test_a_misspelled_parameter_is_refused_instead_of_silently_ignored(self, rig: Rig):
        """沒有 [CmdletBinding()] 的話，打錯的參數名會被默默塞進 $args：
        `-AlertMaiTo` 會裝出一個不寄信的排程，看起來卻像告警已經打開。"""
        proc = _install(rig, "-AlertMaiTo", RECIPIENT)
        assert proc.returncode != 0
        assert "plan " not in proc.stdout
        assert "AlertMaiTo" in proc.stdout + proc.stderr

    def test_a_missing_mailer_is_refused_rather_than_pretending(self, rig: Rig):
        rig.mailer.unlink()
        _refused(_install(rig, "-AlertMailTo", RECIPIENT), "MAILER_NOT_FOUND")

    @pytest.mark.parametrize("which", ["-LogDir", "-GaveUpPath"])
    def test_a_path_with_a_single_quote_is_refused(self, rig: Rig, which):
        """這些路徑會被嵌進排程指令的單引號裡。"""
        quoted = str(rig.root.parent / "it's")
        args = ["-AlertMailTo", RECIPIENT, which, quoted]
        proc = _install(rig, *args, log_dir=(which != "-LogDir"), gaveup=(which != "-GaveUpPath"))
        _refused(proc, "PATH_HAS_QUOTE")


class TestARealShapedReport:
    """真的報告是 indent=2、繁體中文 detail，而且一份有十幾條 check（Grok H5 m4）。
    要是這種形狀被 ConvertFrom-Json 讀成「讀不懂」，健康的日子就會天天寄——正好是最不想要的那種。"""

    @staticmethod
    def _real_shaped(**overrides: str) -> str:
        statuses = _healthy(agents_online="ok", stale_presence="ok", traffic="ok", background_jobs="ok")
        statuses.update(overrides)
        checks = [{"key": key, "title": "服務本機端點" if key == "service_local" else f"檢查 {key}",
                   "status": status, "detail": "http://127.0.0.1:8000/health 回應 200，服務活著。",
                   "advice": "先用 curl 打同一個網址比對。" if status != "ok" else "",
                   "data": {"status_code": 200, "說明": "繁體中文"}}
                  for key, status in statuses.items()]
        worst = max((c["status"] for c in checks), key=["ok", "unknown", "warn", "crit"].index)
        payload = {"generated_at": "2026-09-18T08:30:05.539520+08:00",
                   "overall": {"status": worst, "exit_code": {"ok": 0, "warn": 1, "crit": 2}[worst],
                               "counts": {"ok": 13, "warn": 2, "crit": 0, "unknown": 0}},
                   "checks": checks}
        return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    def test_todays_warn_shape_sends_nothing(self, armed):
        rig, argument = armed
        code, calls = _run_schedule(rig, argument,
                                    self._real_shaped(handoff_claim_rate="warn", stale_presence="warn"), 1)
        assert code == 1
        assert calls == [], calls

    def test_a_real_shaped_public_outage_sends(self, armed):
        rig, argument = armed
        code, calls = _run_schedule(rig, argument, self._real_shaped(service_public="crit"), 2)
        assert len(calls) == 1
        assert "service_public=crit" in calls[0]["argv"][2]
        assert "report-unreadable" not in calls[0]["argv"][2]


class TestTestMail:
    def test_it_needs_a_recipient(self, rig: Rig):
        _refused(_install(rig, "-TestMail"), "TESTMAIL_NEEDS_RECIPIENT", before_plan=False)
        assert not rig.mail_log.exists()

    def test_it_refuses_before_the_schedule_has_written_a_report(self, rig: Rig):
        """TEST 信要附上排程真正寫出的報告；還沒有就先讓排程跑一次。"""
        _refused(_install(rig, "-AlertMailTo", RECIPIENT, "-TestMail"), "TESTMAIL_NO_REPORT", before_plan=False)
        assert not rig.mail_log.exists()

    def test_it_sends_exactly_one_test_mail_shaped_like_the_real_alert(self, rig: Rig):
        """TEST 信與排程的真告警**同形**：同一個前綴（python、寄信程式、收件人），
        而且同樣是四個參數——最後一個是排程最近一次寫出的報告（控制者 R53 建議、Grok H5 m2）。
        所以一封信同時證明收件人、主旨、內文、附件四個位置。
        """
        rig.logs.mkdir()
        latest = rig.logs / "health-latest.json"
        latest.write_text(_report(**_healthy()), encoding="utf-8")
        before = sorted(p.name for p in rig.logs.iterdir())
        proc = _install(rig, "-AlertMailTo", RECIPIENT, "-TestMail")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        calls = [json.loads(line) for line in rig.mail_log.read_text(encoding="utf-8").splitlines() if line]
        assert len(calls) == 1
        to, subject, body, attachment = calls[0]["argv"]
        assert to == RECIPIENT
        assert subject.startswith("TEST ")
        assert body.startswith("TEST only")
        assert all(ord(ch) < 128 for ch in subject + body)
        assert pathlib.Path(attachment) == latest
        # 同一條路：排程指令裡的寄信前綴，原封不動就是 TEST 信用的那一段。
        schedule = _plan(rig, "-AlertMailTo", RECIPIENT)["argument"]
        prefix = f"& '{rig.python}' '{rig.mailer}' '{RECIPIENT}'"
        assert prefix in schedule
        assert f"TEST_MAIL_COMMAND {prefix}" in proc.stdout
        # 寄完就結束：沒有跑健檢、沒有多寫任何報告。
        assert sorted(p.name for p in rig.logs.iterdir()) == before


# ------------------------------------------------------------------ 三、執行身分：沒人登入也要跑（S4U）

FAKE_DEPENDENCIES = r"""
$script:Record = '__RECORD__'
function Register-HealthTask {
    param([string]$TaskName, $Action, $Trigger, $Settings, $Principal, [bool]$Exists, [string]$Description)
    $row = [pscustomobject]@{
        task = $TaskName
        exists = $Exists
        has_principal = [bool]$Principal
        user = $(if ($Principal) { [string]$Principal.UserId } else { $null })
        logon = $(if ($Principal) { [string]$Principal.LogonType } else { $null })
        run_level = $(if ($Principal) { [string]$Principal.RunLevel } else { $null })
        argument = [string]$Action.Arguments
    }
    [IO.File]::WriteAllText((Join-Path $script:Record 'registered.json'), ($row | ConvertTo-Json -Compress), (New-Object Text.UTF8Encoding $false))
}
function Get-HealthTaskPrincipal {
    param([string]$TaskName)
    return [pscustomobject]@{ LogonType = '__LOGON__'; RunLevel = '__RUNLEVEL__'; UserId = 'Administrator' }
}
function Test-HealthTaskExists {
    param([string]$TaskName)
    return [bool]__EXISTS__
}
function Export-HealthTaskXml {
    param([string]$TaskName)
    return '<snapshot-of-the-task-before-the-change/>'
}
function Restore-HealthTaskXml {
    param([string]$TaskName, [string]$Xml)
    [IO.File]::WriteAllText((Join-Path $script:Record 'restored.xml'), $Xml, (New-Object Text.UTF8Encoding $false))
}
"""
SNAPSHOT = "<snapshot-of-the-task-before-the-change/>"


def _real_task_exists(name: str) -> bool:
    proc = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
                           f"if (Get-ScheduledTask -TaskName '{name}' -ErrorAction SilentlyContinue) {{ 'YES' }} else {{ 'NO' }}"],
                          capture_output=True, text=True, timeout=60)
    return proc.stdout.strip() == "YES"


@dataclass
class FakeRun:
    proc: subprocess.CompletedProcess[str]
    registered: dict | None
    restored: str | None

    @property
    def output(self) -> str:
        return self.proc.stdout + self.proc.stderr


@pytest.fixture
def fake_scheduler(rig: Rig, tmp_path: pathlib.Path):
    """換掉註冊、讀回、匯出與還原的替身；任務名稱是隨機的測試名。結束時確認真的排程器裡沒有這個名字。"""
    name = "UT-Test-Never-Registered-" + os.urandom(6).hex()
    record = tmp_path / "record"
    record.mkdir()

    def run(*extra: str, logon: str = "S4U", run_level: str = "Limited", exists: bool = False) -> FakeRun:
        for leftover in record.iterdir():
            leftover.unlink()
        fake = tmp_path / f"fake-{logon}-{run_level}-{exists}.ps1"
        fake.write_text(FAKE_DEPENDENCIES.replace("__RECORD__", str(record)).replace("__LOGON__", logon)
                        .replace("__RUNLEVEL__", run_level).replace("__EXISTS__", "$true" if exists else "$false"),
                        encoding="utf-8")
        args = [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(INSTALLER),
                "-ProjectRoot", str(rig.root), "-LogDir", str(rig.logs), "-GaveUpPath", str(rig.gaveup),
                "-TaskName", name, "-DependencyScript", str(fake), "-Apply", *extra]
        env = {**os.environ, "USERPROFILE": str(rig.home)}
        proc = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=120)
        registered = record / "registered.json"
        restored = record / "restored.xml"
        return FakeRun(proc, json.loads(registered.read_text(encoding="utf-8")) if registered.exists() else None,
                       restored.read_text(encoding="utf-8") if restored.exists() else None)

    yield run
    assert not _real_task_exists(name), f"a real scheduled task {name} was created - the fake did not take over"


class TestRunsWithNobodyLoggedOn:
    def test_the_plan_defaults_to_s4u_limited_same_user(self, rig: Rig):
        plan = _plan(rig)
        assert plan["logon_type"] == "S4U"
        assert plan["run_level"] == "Limited"
        assert plan["run_as_user"] == os.environ["USERNAME"]

    def test_apply_registers_an_explicit_s4u_principal(self, rig: Rig, fake_scheduler):
        r = fake_scheduler()
        assert r.proc.returncode == 0, r.output
        assert "PRINCIPAL_OK S4U Limited" in r.proc.stdout
        assert r.registered and r.registered["has_principal"], "the principal was not passed to the registration"
        assert r.registered["logon"] == "S4U"
        assert r.registered["run_level"] == "Limited"
        assert r.registered["user"] == os.environ["USERNAME"]
        # 只換身分：註冊進去的指令與試跑計畫的指令逐字相同。
        assert r.registered["argument"] == _plan(rig)["argument"]
        assert r.restored is None

    def test_a_readback_that_is_not_s4u_fails(self, rig: Rig, fake_scheduler):
        """Principal 沒吃進去的話，下一次重開機沒人登入就又不跑了——所以讀回不符必須失敗，exit 0 不算數。"""
        r = fake_scheduler(logon="Interactive")
        assert r.proc.returncode != 0
        assert "PRINCIPAL_READBACK_MISMATCH" in r.output
        assert r.registered and r.registered["logon"] == "S4U"

    def test_a_readback_mismatch_on_an_existing_task_restores_the_snapshot(self, rig: Rig, fake_scheduler):
        """cmdlet 回報成功、Principal 卻沒吃進去時，Action 與 Settings 已經被換掉了；
        只丟錯不還原的話，排程會停在「改了一半」（Grok S4U 審查 M1）。"""
        r = fake_scheduler(logon="Interactive", exists=True)
        assert r.proc.returncode != 0
        assert "PRINCIPAL_READBACK_MISMATCH" in r.output
        assert "RESTORED_FROM_SNAPSHOT" in r.proc.stdout
        assert r.restored == SNAPSHOT

    def test_a_silently_raised_run_level_also_fails(self, rig: Rig, fake_scheduler):
        r = fake_scheduler(run_level="Highest", exists=True)
        assert r.proc.returncode != 0
        assert "PRINCIPAL_READBACK_MISMATCH" in r.output
        assert r.restored == SNAPSHOT

    def test_interactive_remains_available_for_rollback(self, rig: Rig, fake_scheduler):
        r = fake_scheduler("-LogonType", "Interactive", logon="Interactive", exists=True)
        assert r.proc.returncode == 0, r.output
        assert "PRINCIPAL_OK Interactive Limited" in r.proc.stdout
        assert r.registered["logon"] == "Interactive"
        assert r.restored is None

    def test_a_password_logon_is_not_offered(self, rig: Rig, fake_scheduler):
        """需要存密碼的登入方式是憑證，屬 團隊；這支腳本根本不接受。"""
        r = fake_scheduler("-LogonType", "Password", logon="Password")
        assert r.proc.returncode != 0
        # 訊息本文會被主控台折行（參數名可能被切斷），所以斷言穩定的錯誤代號。
        assert "ParameterArgumentValidationError" in r.output
        assert r.registered is None

    def test_a_missing_dependency_script_is_refused_not_replaced_by_the_real_scheduler(self, rig: Rig, tmp_path):
        name = "UT-Test-Never-Registered-" + os.urandom(6).hex()
        args = [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(INSTALLER),
                "-ProjectRoot", str(rig.root), "-LogDir", str(rig.logs), "-GaveUpPath", str(rig.gaveup),
                "-TaskName", name, "-DependencyScript", str(tmp_path / "missing.ps1"), "-Apply"]
        proc = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              env={**os.environ, "USERPROFILE": str(rig.home)}, timeout=120)
        assert proc.returncode != 0
        assert "DEPENDENCY_SCRIPT_NOT_FOUND" in proc.stdout + proc.stderr
        assert not _real_task_exists(name)


# ------------------------------------------------------------------ 四、寄信程式本身（scripts/send_health_alert.py）
# 2026-10-01：健檢告警改用 cs-bot 自己已驗證的 SMTP，不再依賴 ~/.claude/scripts/send-mail.py
#（那支讀到別專案「同帳號但過期」的密碼，實測 535）。上面的安裝測試證明「排程會呼叫誰、帶什麼」；
# 這一節證明「被呼叫的那支程式真的照 cs-bot 的設定寄、缺設定就 fail-closed」。SMTP 以假物件攔截，不對外寄。

MAILER_SCRIPT = ROOT / "scripts" / "send_health_alert.py"


def _load_mailer():
    spec = importlib.util.spec_from_file_location("send_health_alert_under_test", MAILER_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeSMTP:
    instances: list["_FakeSMTP"] = []

    def __init__(self, host, port, context=None, timeout=None):
        self.host, self.port = host, port
        self.logged_in = None
        self.sent: list = []
        _FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, user, pw):
        self.logged_in = (user, pw)

    def send_message(self, msg):
        self.sent.append(msg)

    def starttls(self, context=None):
        pass


@pytest.fixture
def mailer(monkeypatch):
    m = _load_mailer()
    monkeypatch.setattr(m.settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(m.settings, "smtp_port", 465)
    monkeypatch.setattr(m.settings, "smtp_user", "a2test@example.com")
    monkeypatch.setattr(m.settings, "smtp_pass", "secret")
    monkeypatch.setattr(m.settings, "smtp_from", "a2test@example.com")
    _FakeSMTP.instances = []
    monkeypatch.setattr(m.smtplib, "SMTP_SSL", _FakeSMTP)
    monkeypatch.setattr(m.smtplib, "SMTP", _FakeSMTP)
    return m


class TestHealthAlertMailer:
    def test_allow_sends_with_cs_bot_credentials(self, mailer):
        rc = mailer.main(["ops@example.com", "UT CS Bot health check CRIT", "reasons: database=crit", ""])
        assert rc == 0
        assert len(_FakeSMTP.instances) == 1
        s = _FakeSMTP.instances[0]
        assert s.logged_in == ("a2test@example.com", "secret")
        assert len(s.sent) == 1
        msg = s.sent[0]
        assert msg["To"] == "ops@example.com"
        assert msg["Subject"] == "UT CS Bot health check CRIT"
        assert msg["Reply-To"] is None  # 防 spam：不設 Reply-To

    def test_deny_when_smtp_not_configured(self, mailer, monkeypatch):
        monkeypatch.setattr(mailer.settings, "smtp_pass", "")
        rc = mailer.main(["ops@example.com", "s", "b", ""])
        assert rc == 3
        assert _FakeSMTP.instances == []  # 沒有嘗試連線＝沒有假裝寄出

    def test_deny_when_too_few_args(self, mailer):
        assert mailer.main(["only-to"]) == 2
        assert _FakeSMTP.instances == []

    def test_dependency_missing_attachment_still_sends_body(self, mailer, tmp_path):
        missing = tmp_path / "nope.json"
        rc = mailer.main(["ops@example.com", "s", "body-text", str(missing)])
        assert rc == 0
        msg = _FakeSMTP.instances[0].sent[0]
        assert list(msg.iter_attachments()) == []
        assert "body-text" in msg.get_content()

    def test_dependency_existing_attachment_is_attached(self, mailer, tmp_path):
        report = tmp_path / "health-latest.json"
        report.write_text('{"ok":true}', encoding="utf-8")
        rc = mailer.main(["ops@example.com", "s", "b", str(report)])
        assert rc == 0
        atts = list(_FakeSMTP.instances[0].sent[0].iter_attachments())
        assert len(atts) == 1
        assert atts[0].get_filename() == "health-latest.json"
