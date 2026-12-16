"""部署要停服務時，服務必須真的收得到「請收工」——跨 session 也一樣。

## 這一檔守的病

「先禮後兵」原本只有一條路：`scripts/stop-ut-cs-bot-graceful.ps1` 送 CTRL_BREAK。
那條路在這台機器的正式拓撲上走不通——LIVE 是排程工作以 SYSTEM 起在 session 0，
部署是在互動 session，AttachConsole 跨不過 session 邊界（Win32 error 5）。
所以「先禮」那一半從來沒有生效過：每次部署白等 30 秒，最後還是 `Stop-Process -Force`，
背景處理到一半的顧客訊息照樣被 TerminateProcess 帶走。

現在改成部署放下一個哨兵檔 `data/shutdown.request`，服務的背景迴圈看到就自己走
uvicorn 的正常關機（見 `app/shutdown_request.py`）。檔案系統沒有 session 的概念。

## 這一檔測得到什麼、測不到什麼

**測得到**：哨兵檔進來到 uvicorn 真的正常結束為止的整條路（`RealUvicornTests`
起一個真的 uvicorn 子行程，不是替身），以及三個會讓這個做法變成災難的邊界：
指名別人的請求、上一輪留下的請求、沒有可用關機路徑時不准假裝成功。

**測不到**：跨 session 這件事本身。要重現正式拓撲得以 SYSTEM 建臨時排程工作、
把行程推進 session 0，那需要系統管理員權限，也會在測試機上留下副作用。
**這一條只有人工實測**（2026-09-07，替身＋對照組，紀錄在
`scripts/stop-ut-cs-bot-graceful.ps1` 的檔頭）。

不過要注意：新做法的路徑上**完全沒有主控台 API**，所以它沒有 session 相依性
可測——這裡測的是「檔案進來會不會正確地讓服務收工」，而那與誰在哪個 session
放下檔案無關。

## 為什麼不是比對原始碼

這個 repo 剛拆掉一批只認得某一行怎麼拼的假護欄（見 `test_guard_quality.py`）。
底下每一條問的都是行為：那個行程結束了嗎？收尾跑了嗎？它有沒有在不該關的時候關掉？
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import signal
import shutil
import subprocess
import sys
import textwrap
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import shutdown_request                                     # noqa: E402


class _FakeUvicornServer:
    """uvicorn.Server 在這條路上唯一被用到的形狀：一個掛在 SIGBREAK 上的
    bound method，加上一個 `should_exit` 旗標。

    刻意不用 `mock.Mock()`：假物件對「少了什麼」永遠沒有意見，而這裡要驗的
    正好是「有沒有走到 should_exit」而不是「有沒有呼叫到某個名字」。
    """

    def __init__(self):
        self.should_exit = False
        self.handle_exit_calls: list[int] = []

    def handle_exit(self, sig, frame):
        self.handle_exit_calls.append(sig)
        self.should_exit = True


class _InstalledServer:
    """在 SIGBREAK 上掛一個假的 uvicorn Server，離開時還原。"""

    def __init__(self, server=None):
        self.server = server if server is not None else _FakeUvicornServer()
        self._sig = getattr(signal, "SIGBREAK", None) or signal.SIGINT
        self._previous = None

    def __enter__(self):
        self._previous = signal.getsignal(self._sig)
        signal.signal(self._sig, self.server.handle_exit)
        return self.server

    def __exit__(self, *exc):
        signal.signal(self._sig, self._previous)
        return False


def _write_request(directory: pathlib.Path, **fields) -> pathlib.Path:
    """照 bin/deploy-ut-cs-bot.ps1 的格式放下一個收工請求。"""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / shutdown_request.REQUEST_FILENAME
    path.write_text(json.dumps(fields, ensure_ascii=False), encoding="utf-8")
    return path


async def _watch_briefly(seconds: float = 2.0) -> bool | None:
    """跑 watch_loop 一小段時間，回傳它的結論；沒有結論就回 None。

    用短輪詢＋逾時而不是固定 sleep：前者在快的機器上不會白等，
    在慢的機器上也不會因為剛好沒輪到而假紅。
    """
    task = asyncio.ensure_future(shutdown_request.watch_loop(interval=0.02))
    try:
        return await asyncio.wait_for(task, timeout=seconds)
    except asyncio.TimeoutError:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return None


class ShutdownRequestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = pathlib.Path(
            __import__("tempfile").mkdtemp(prefix="ut-shutdown-"))
        self._patch = mock.patch.object(shutdown_request, "_DATA_DIR", self._tmp)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        shutil.rmtree(self._tmp, ignore_errors=True)

    async def test_a_request_addressed_to_me_starts_a_graceful_shutdown(self):
        """哨兵檔進來，uvicorn 就該被要求走正常關機——那是 drain() 唯一的入口。"""
        with _InstalledServer() as server:
            _write_request(self._tmp, pid=os.getpid(),
                           requested_by="deploy-ut-cs-bot.ps1")
            result = await _watch_briefly()

        self.assertIs(result, True, "watch_loop 沒有認定自己觸發了關機")
        self.assertTrue(server.should_exit,
                        "uvicorn 沒被要求收工，lifespan 的 inflight.drain() 就不會跑")

    async def test_it_does_not_re_raise_the_signal_uvicorn_would_replay(self):
        """不要走 handle_exit：uvicorn 收尾時會把捕捉到的訊號補送一次，

        而那時預設 handler 已經還原——實測預設 handler 收到 SIGBREAK 會直接
        終止行程。收尾雖然已經跑完，但每次正常部署都會留下一個像當掉的退出碼。
        """
        with _InstalledServer() as server:
            _write_request(self._tmp, pid=os.getpid())
            await _watch_briefly()

        self.assertTrue(server.should_exit)
        self.assertEqual(server.handle_exit_calls, [],
                         "走了 handle_exit，uvicorn 收尾時會補送一次訊號")

    async def test_the_request_is_taken_off_the_disk_once_acted_on(self):
        """領走了就要收掉，否則下一個啟動的行程會看到一份給前任的請求。"""
        with _InstalledServer():
            path = _write_request(self._tmp, pid=os.getpid())
            await _watch_briefly()

        self.assertFalse(path.exists(), "收工請求被領走後沒有清掉")

    async def test_a_request_addressed_to_a_predecessor_does_not_stop_us(self):
        """指名別人的請求不准動到我。

        這是這個做法最危險的失敗長相：部署寫下「停 pid N」，N 死掉、新行程起來，
        新行程如果照單全收，服務就會在啟動幾秒後自己關掉——而且看起來像隨機當機。
        """
        stranger = os.getpid() + 1
        with _InstalledServer() as server:
            path = _write_request(self._tmp, pid=stranger,
                                  requested_by="deploy-ut-cs-bot.ps1")
            result = await _watch_briefly(seconds=1.0)

        self.assertIsNone(result, "指名別人的請求竟然讓 watch_loop 收工了")
        self.assertFalse(server.should_exit, "服務被一份不是給它的請求關掉了")
        self.assertFalse(path.exists(), "不是給我的請求也要清掉，別讓它一直躺著")

    async def test_a_leftover_request_cannot_kill_the_next_process(self):
        """開機清場：在我出生以前就存在的請求，不可能是要給我的。

        這一條與上面那條刻意分開：一個靠「指名收件人」，一個靠「時序」，
        任何一個單獨都要能擋住自殺。少了清場，一份沒有 pid 欄位的殘留檔
        （例如有人手動放的）就會讓新行程一啟動就關掉。
        """
        path = _write_request(self._tmp, requested_by="上一輪部署")

        purged = shutdown_request.discard_pending()

        self.assertTrue(purged, "清場沒有回報它丟掉了東西")
        self.assertFalse(path.exists(), "啟動前就存在的收工請求沒有被清掉")

        with _InstalledServer() as server:
            result = await _watch_briefly(seconds=1.0)
        self.assertIsNone(result)
        self.assertFalse(server.should_exit, "清場之後服務還是把自己關掉了")

    async def test_a_request_with_no_addressee_is_taken_as_meant_for_us(self):
        """沒有指名收件人＝給正在跑的這一個。

        會走到這裡的是「有人手動放一個 shutdown.request 要服務收工」。
        那種檔案唯一合理的解讀就是請收工，不該因為缺欄位就被靜靜忽略。
        """
        with _InstalledServer() as server:
            (self._tmp).mkdir(parents=True, exist_ok=True)
            (self._tmp / shutdown_request.REQUEST_FILENAME).write_text(
                "", encoding="utf-8")
            result = await _watch_briefly()

        self.assertIs(result, True)
        self.assertTrue(server.should_exit)

    async def test_it_refuses_to_pretend_when_there_is_no_graceful_path(self):
        """沒有人掛 SIGBREAK handler 時要誠實回報，讓部署的逾時強制停止接手。

        安靜地回 True 會讓部署以為服務正在收尾，等滿 30 秒才發現不對——
        那比直接說「這一輪沒有優雅關機」更糟。
        """
        sig = getattr(signal, "SIGBREAK", None) or signal.SIGINT
        previous = signal.getsignal(sig)
        signal.signal(sig, signal.SIG_DFL)
        try:
            _write_request(self._tmp, pid=os.getpid())
            with self.assertLogs("app.shutdown_request", level="ERROR") as logs:
                result = await _watch_briefly()
        finally:
            signal.signal(sig, previous)

        self.assertIs(result, False, "沒有關機路徑卻回報成功了")
        self.assertTrue(
            any(shutdown_request.CODE_NO_HANDLER in line for line in logs.output),
            "沒有用固定代碼喊出「這一輪沒有優雅關機」")


E2E_APP = '''
import asyncio, os, pathlib, sys
from contextlib import asynccontextmanager
sys.path.insert(0, os.environ["E2E_ROOT"])
from fastapi import FastAPI
from app import shutdown_request

MARK = pathlib.Path(os.environ["E2E_MARK_DIR"])
# 哨兵檔改指到測試自己的目錄，免得寫到 repo 的 data/。
shutdown_request._DATA_DIR = MARK

@asynccontextmanager
async def lifespan(app):
    shutdown_request.discard_pending()
    watcher = asyncio.create_task(shutdown_request.watch_loop(app))
    (MARK / "ready").write_text(str(os.getpid()), encoding="utf-8")
    yield
    watcher.cancel()
    # 這一筆就是「lifespan 的收尾真的跑到了」的證據。正式的 app 在同一個
    # 位置呼叫 inflight.drain()——那才是顧客訊息被等完的地方。
    (MARK / "lifespan_shutdown_ran").write_text("1", encoding="utf-8")

app = FastAPI(lifespan=lifespan)
'''


@unittest.skipUnless(sys.platform == "win32", "這條測的是 Windows 上的部署路徑")
class RealUvicornTests(unittest.TestCase):
    """起一個真的 uvicorn 行程，放下哨兵檔，看它有沒有正常結束。

    為什麼要真的跑一個行程：上面那些用假 Server 驗的是「旗標有沒有立起來」，
    但真正要保證的是「行程會因此結束，而且收尾跑得完」。旗標立起來卻沒人看，
    在單元測試裡長得跟成功一模一樣。
    """

    def test_a_sentinel_file_makes_a_live_uvicorn_shut_down_cleanly(self):
        import tempfile
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="ut-shutdown-e2e-"))
        try:
            (tmp / "e2e_app.py").write_text(E2E_APP, encoding="utf-8")
            env = dict(os.environ, E2E_ROOT=str(ROOT), E2E_MARK_DIR=str(tmp))
            # 子行程的輸出寫檔不用 PIPE：PIPE 讀起來會阻塞到 EOF，而這裡要
            # 在行程**還活著的時候**看它講了什麼。（第一版就是在這裡卡死的。）
            log = tmp / "uvicorn.log"
            handle = log.open("wb")
            proc = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "e2e_app:app",
                 "--host", "127.0.0.1", "--port", "0"],
                cwd=tmp, env=env, stdout=handle, stderr=subprocess.STDOUT)

            def said() -> str:
                return log.read_text(encoding="utf-8", errors="replace")

            try:
                ready = tmp / "ready"
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline and not ready.exists():
                    if proc.poll() is not None:
                        self.fail(f"uvicorn 還沒就緒就退出了：\n{said()}")
                    time.sleep(0.1)
                self.assertTrue(ready.exists(),
                                f"uvicorn 在 60 秒內沒有起來：\n{said()}")

                # 收件人要寫**服務自己的 pid**，不是 Popen 拿到的那個。
                # .venv\\Scripts\\python.exe 是個 launcher，真正的直譯器是它的
                # 子行程，兩者 pid 不同（實測 4348 vs 13840）。部署腳本沒有這個
                # 問題：它從 Get-NetTCPConnection 拿 OwningProcess，
                # 那本來就是真正持有 socket 的那一個。
                server_pid = int(ready.read_text(encoding="utf-8"))
                _write_request(tmp, pid=server_pid,
                               requested_by="test_shutdown_request")

                try:
                    code = proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    self.fail("放下收工請求後 30 秒內 uvicorn 沒有結束——"
                              f"在正式環境這就是白等逾時然後被強制砍掉：\n{said()}")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=10)
                handle.close()
            output = said()

            self.assertEqual(code, 0,
                             f"uvicorn 不是正常結束（退出碼 {code}）：\n{output}")
            self.assertTrue((tmp / "lifespan_shutdown_ran").exists(),
                            "行程結束了，但 lifespan 的收尾沒跑到——"
                            f"顧客訊息不會被等完：\n{output}")
            self.assertFalse((tmp / shutdown_request.REQUEST_FILENAME).exists(),
                             "收工請求沒有被領走，下一個行程會看到給前任的請求")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipUnless(
    sys.platform == "win32" and shutil.which("powershell") is not None,
    "需要 Windows PowerShell 才能執行部署腳本裡的函式")
class DeployWritesWhatTheServiceCanReadTests(unittest.TestCase):
    """部署寫下去的東西，服務要讀得懂。

    這裡是**執行部署腳本裡真正那個函式**（用 PowerShell 的 AST 把
    `Write-ShutdownSentinel` 取出來跑），再用 `app/shutdown_request.py`
    真正的讀取路徑去讀它——不是比對兩邊的原始碼字串。
    兩邊格式對不上的話這條會紅，而那正是「部署以為請了、服務不知道」的長相。
    """

    def test_the_file_deploy_writes_is_the_file_the_service_reads(self):
        import tempfile
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="ut-shutdown-ps-"))
        try:
            deploy = ROOT / "bin" / "deploy-ut-cs-bot.ps1"
            script = textwrap.dedent(f"""
                $ErrorActionPreference = 'Stop'
                $ast = [System.Management.Automation.Language.Parser]::ParseFile(
                    '{deploy}', [ref]$null, [ref]$null)
                $fn = $ast.Find({{
                    param($n)
                    $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
                    $n.Name -eq 'Write-ShutdownSentinel'
                }}, $true)
                if (-not $fn) {{ throw 'NO_WRITE_SHUTDOWN_SENTINEL_FUNCTION' }}
                Invoke-Expression $fn.Extent.Text
                $RuntimeRoot = '{tmp}'
                Write-ShutdownSentinel -TargetPid 4242 | Out-Null
            """)
            result = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                 "-Command", script],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=120)
            self.assertEqual(result.returncode, 0,
                             f"部署腳本的收工請求函式跑不起來：\n{result.stderr}")

            data_dir = tmp / "data"
            with mock.patch.object(shutdown_request, "_DATA_DIR", data_dir):
                path = shutdown_request.request_path()
                self.assertTrue(path.exists(),
                                "部署寫的位置不是服務盯著看的位置")
                record = shutdown_request._read_request(path)

            self.assertIsInstance(record, dict)
            self.assertEqual(record.get("pid"), 4242,
                             "服務讀不到部署指名的收件人，就擋不掉「殺錯行程」")

            leftovers = list(data_dir.glob("*.tmp"))
            self.assertEqual(leftovers, [],
                             "原子換入的暫存檔沒清掉，會在 data/ 累積")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class WhatTheStopFunctionReturnsTests(unittest.TestCase):
    """停止函式回傳的東西，必須全部是 pid，不能夾帶它說過的話。

    **2026-09-07 實犯。** `Stop-ListenersGracefully` 內部用 `Say` 交代進度，
    而 `Say` 當時是 `Write-Output`。PowerShell 的函式回傳值是「所有沒被吃掉的
    輸出」，所以那幾句說明文字跟頑固 pid 混在同一個陣列裡回到呼叫端：

        $stubborn | ForEach-Object { Stop-Process -Id $_ -Force }
        → Cannot convert value "  已放下收工請求：D:\\..." to type "System.Int32"

    整支腳本當場中止，**而且是中止在 `Start-ScheduledTask` 之前**。
    於是出現這支部署腳本最初就是為了防止的那件事：runtime 已經切到新版本、
    舊行程還活著跑舊程式碼、健康檢查回 200——**一切看起來都成功了**。
    要不是去比對行程的啟動時間，沒有人會發現版本根本沒換。

    所以這裡跑的是**部署腳本裡真正那個函式**（AST 取出來執行），
    餵一個真的活著、而且不會在逾時內結束的行程，然後檢查回傳的每一個元素
    是不是整數。比對原始碼有沒有寫 `Write-Host` 是沒有用的——
    下一個人可能改用別的寫法達到同一件事，或在別的地方犯同一個錯。
    """

    def test_it_returns_only_pids_not_the_things_it_said(self):
        script = textwrap.dedent(f"""
            $ErrorActionPreference = 'Stop'
            $deploy = '{ROOT / "bin" / "deploy-ut-cs-bot.ps1"}'
            $ast = [System.Management.Automation.Language.Parser]::ParseFile(
                $deploy, [ref]$null, [ref]$null)
            foreach ($name in @('Say', 'Write-ShutdownSentinel',
                                'Stop-ListenersGracefully')) {{
                $fn = $ast.Find({{
                    param($n)
                    $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
                    $n.Name -eq $name
                }}, $true)
                if (-not $fn) {{ throw "NO_FUNCTION_$name" }}
                Invoke-Expression $fn.Extent.Text
            }}
            # 收工請求要寫得進去、又不能落在 repo 裡，所以指到暫存目錄。
            $RuntimeRoot = [System.IO.Path]::GetTempPath()
            # 讓它找不到訊號腳本：這條測的是回傳值的形狀，不是訊號。
            $DevRoot = Join-Path $RuntimeRoot 'no-such-dev-root'

            # 一個真的活著、而且一定撐過逾時的行程。
            $victim = Start-Process -FilePath 'powershell.exe' -ArgumentList @(
                '-NoProfile', '-Command', 'Start-Sleep -Seconds 30'
            ) -WindowStyle Hidden -PassThru
            try {{
                $stubborn = @(Stop-ListenersGracefully -Pids @($victim.Id) -TimeoutSeconds 2)
                if ($stubborn.Count -eq 0) {{ throw 'VICTIM_DIED_TOO_EARLY' }}
                foreach ($item in $stubborn) {{
                    if ($item -isnot [int]) {{
                        Write-Output "NOT_AN_INT: $item"
                    }}
                }}
                Write-Output "COUNT=$($stubborn.Count)"
            }} finally {{
                Stop-Process -Id $victim.Id -Force -ErrorAction SilentlyContinue
            }}
        """)
        result = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=180)
        self.assertEqual(result.returncode, 0,
                         f"停止函式跑不起來：\n{result.stdout}\n{result.stderr}")
        offenders = [line for line in result.stdout.splitlines()
                     if line.startswith("NOT_AN_INT:")]
        self.assertEqual(offenders, [], (
            "停止函式把自己說過的話混進回傳值了——呼叫端會拿它去餵 "
            "Stop-Process -Id，然後整支部署腳本在觸發排程之前中止，"
            "而畫面上看起來像部署成功：\n  " + "\n  ".join(offenders)))
        self.assertIn("COUNT=1", result.stdout,
                      "只餵了一個撐過逾時的行程，回傳就該剛好是那一個")


class HowDeployKnowsWhatIsActuallyRunningTests(unittest.TestCase):
    """「LIVE 已經是這一版了」這句話，不能用 worktree 的 HEAD 來回答。

    **2026-09-07 實犯，而且是同一天的第二次。** 一次部署在停止行程那一步炸掉，
    中止在觸發排程之前：worktree 已經切到新版、舊行程還活著跑舊程式碼。
    重跑部署腳本時它比對 worktree 的 HEAD，回「LIVE 已經是 f624d52，
    沒有需要部署的東西」——而顧客拿到的還是前一天的程式碼。

    worktree 的 HEAD 只證明「檔案換了」，不證明「有人在跑它」。
    這裡跑的是部署腳本裡**真正那個判斷函式**（AST 取出來執行），
    餵真的行程與真的 git 目錄，把兩個方向都走一次——
    只驗「舊的會被認出來」的話，一個永遠回 true 的函式也會過。
    """

    def _probe(self, order: str) -> str:
        """order='process_first' → 行程先起、HEAD 後改（舊）；'head_first' → 相反（新）。"""
        return textwrap.dedent(f"""
            $ErrorActionPreference = 'Stop'
            $deploy = '{ROOT / "bin" / "deploy-ut-cs-bot.ps1"}'
            $ast = [System.Management.Automation.Language.Parser]::ParseFile(
                $deploy, [ref]$null, [ref]$null)
            $fn = $ast.Find({{
                param($n)
                $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
                $n.Name -eq 'Test-RunningCodeIsStale'
            }}, $true)
            if (-not $fn) {{ throw 'NO_TEST_RUNNING_CODE_IS_STALE' }}
            Invoke-Expression $fn.Extent.Text

            # 一個真的 git 目錄，好讓函式問得到 HEAD 的位置。
            $RuntimeRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("ut-stale-" + [guid]::NewGuid())
            New-Item -ItemType Directory -Path $RuntimeRoot | Out-Null
            & git -C $RuntimeRoot init -q 2>&1 | Out-Null

            # 挑一個沒人用的埠，起一個真的在 listen 的行程。
            $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, 0)
            $listener.Start(); $port = $listener.LocalEndpoint.Port; $listener.Stop()

            $head = Join-Path ((& git -C $RuntimeRoot rev-parse --absolute-git-dir).Trim()) 'HEAD'
            $order = '{order}'
            if ($order -eq 'head_first') {{
                (Get-Item -LiteralPath $head).LastWriteTime = (Get-Date).AddMinutes(-5)
            }}

            $server = Start-Process -FilePath 'powershell.exe' -ArgumentList @(
                '-NoProfile', '-Command',
                "`$l = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $port); " +
                "`$l.Start(); Start-Sleep -Seconds 60"
            ) -WindowStyle Hidden -PassThru
            try {{
                foreach ($i in 1..40) {{
                    Start-Sleep -Milliseconds 250
                    if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {{ break }}
                }}
                if (-not (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) {{
                    throw 'LISTENER_NEVER_CAME_UP'
                }}
                if ($order -eq 'process_first') {{
                    (Get-Item -LiteralPath $head).LastWriteTime = (Get-Date).AddMinutes(5)
                }}
                Write-Output ("STALE=" + (Test-RunningCodeIsStale -Port $port))
            }} finally {{
                Stop-Process -Id $server.Id -Force -ErrorAction SilentlyContinue
                Remove-Item -LiteralPath $RuntimeRoot -Recurse -Force -ErrorAction SilentlyContinue
            }}
        """)

    def _run(self, order: str) -> str:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-Command", self._probe(order)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=240)
        self.assertEqual(result.returncode, 0,
                         f"探針跑不起來（{order}）：\n{result.stdout}\n{result.stderr}")
        return result.stdout

    def test_a_process_older_than_the_checkout_is_called_stale(self):
        self.assertIn("STALE=True", self._run("process_first"), (
            "行程比 checkout 還舊卻沒被認出來——部署會說「沒有需要部署的東西」，"
            "而顧客拿到的是舊程式碼"))

    def test_a_process_started_after_the_checkout_is_not(self):
        """反面。少了這條，一個永遠回 True 的函式也會過上面那條。"""
        self.assertIn("STALE=False", self._run("head_first"),
                      "剛起來的行程被當成舊的，每次部署都會多重啟一輪")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
