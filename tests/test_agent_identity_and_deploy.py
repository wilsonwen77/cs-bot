"""客服要有名字，上線要有腳本。

兩件事都在 2026-09-01 被查出來，而且都不是「功能沒做」而是「做了但沒接上」：

1. `agent_presence` 八筆紀錄的 display_name **全部**是「客服人員」。
   store 的 heartbeat_agent() 本來就收 display_name 參數，
   但 admin.py 的呼叫端從來沒有傳，於是一路吃預設值。
   後果不只是難看：顧客收到「客服人員 已經接手您的問題」，
   工單寫「已由 客服人員 接手」——交接、結案紀錄、每日統計全部追不到人。
   而 團隊 現在要指派一位真人客服，指派完卻看不出是誰，那等於沒指派。

2. 這個專案沒有部署腳本。LIVE 從 D:\\cs-bot-runtime 跑，dev 在 D:\\cs-bot，
   commit 完不會自動上線，每次都靠手動記憶四個步驟。
   結果是同一天累積了九個 commit 沒生效——包含修好的轉真人通知信。
"""
from __future__ import annotations

import pathlib
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _run_powershell(script: str) -> str:
    """把一段 PowerShell 跑起來，回傳 stdout。

    寫成暫存檔而不是 -Command：-Command 會再經過一層引號解析，反引號續行
    和 [Func[...]] 那種型別字面值在那一層會被吃掉。

    encoding 用 utf-8-sig（帶 BOM）：Windows PowerShell 5.1 讀無 BOM 的 UTF-8
    會當成系統 ANSI，非 ASCII 內容直接變成假的語法錯誤。這支目前是純 ASCII，
    BOM 仍然照加——不然哪天有人加一行中文註解，錯誤會出現在別的地方。
    """
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "harness.ps1"
        path.write_text(script, encoding="utf-8-sig")
        done = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(path)],
            capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise AssertionError(
            "PowerShell 探針沒有跑完——這不是「沒有問題」，是沒有量到：\n"
            f"  exit={done.returncode}\n  stdout={done.stdout}\n  stderr={done.stderr}")
    return done.stdout

ADMIN = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
STORE = (ROOT / "app" / "store.py").read_text(encoding="utf-8")
DEPLOY = ROOT / "bin" / "deploy-ut-cs-bot.ps1"


class AgentIdentityTests(unittest.TestCase):
    def test_the_heartbeat_sends_the_real_name(self):
        start = ADMIN.index("async def presence_heartbeat")
        block = ADMIN[start:start + 2200]
        self.assertIn("heartbeat_agent(", block)
        self.assertIn("display_name=", block,
                      "沒傳名字的話 store 會一路用預設值「客服人員」")
        self.assertIn("actor.display_name", block)

    def test_the_fallback_chain_never_leaves_it_blank(self):
        """名字沒設也不能變成空字串——空的比「客服人員」更糟。"""
        start = ADMIN.index("async def presence_heartbeat")
        block = ADMIN[start:start + 2200]
        call = re.search(r"display_name=\(([^)]+)\)", block)
        self.assertIsNotNone(call, "找不到 display_name 的傳值")
        self.assertIn("actor.username", call.group(1))
        self.assertIn("客服人員", call.group(1))

    def test_the_store_still_guards_against_an_empty_name(self):
        # 呼叫端負責傳對，store 仍要自己守一層——兩邊都不該假設對方做對了。
        self.assertIn('display_name[:80] or "客服人員"', STORE)


class DeployScriptTests(unittest.TestCase):
    def test_the_deploy_script_exists(self):
        self.assertTrue(DEPLOY.exists(),
                        "沒有部署腳本，上線就只能靠記憶，遲早漏步驟")

    def test_every_powershell_script_with_chinese_is_readable_by_windows(self):
        """PowerShell 5.1 讀無 BOM 的 UTF-8 中文會 garbled，冒出假的語法錯誤。

        2026-09-01 實犯：部署腳本第一版沒有 BOM，ParseFile 報了四個不存在的
        語法錯誤，我差點去改那些「錯誤」的地方。2026-09-07 又踩兩次，第二次
        就在把它列成待辦事項的十分鐘後——因為知識掛在記性上，沒掛在動作上。

        母體是「受版控、含非 ASCII 的 .ps1」，不是一份手挑的清單：
        這一版之前只斷言部署腳本一個檔，而 repo 裡有四個含中文的 .ps1。
        另外三個當時剛好都有 BOM，但那是紀律對、不是機制對——手挑的母體
        會給出「0 個問題」這種好看的答案，而好看看起來像正確。
        """
        tracked = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "*.ps1"],
            capture_output=True, text=True, check=True).stdout.split()
        self.assertGreater(len(tracked), 0, "一個 .ps1 都沒掃到，這條測試沒有在量任何東西")

        checked, missing = [], []
        for rel in tracked:
            raw = (ROOT / rel).read_bytes()
            body = raw[3:] if raw.startswith(b"\xef\xbb\xbf") else raw
            if all(b < 0x80 for b in body):
                continue          # 純 ASCII，沒有 BOM 也讀得對
            checked.append(rel)
            if not raw.startswith(b"\xef\xbb\xbf"):
                missing.append(rel)

        # 正對照：真的有含中文的檔被檢查到。全部被判成純 ASCII 時，
        # 下面那句 assertEqual([], []) 會在零覆蓋的情況下通過。
        self.assertGreater(len(checked), 0,
                           "沒有任何 .ps1 被判定為含非 ASCII——偵測邏輯壞了，"
                           "而它壞掉的樣子跟「全部乾淨」一模一樣")
        self.assertEqual(missing, [],
                         f"這些含中文的 PowerShell 腳本沒有 UTF-8 BOM：{missing}")

    def test_it_records_a_rollback_point_before_touching_anything(self):
        text = DEPLOY.read_text(encoding="utf-8-sig")
        self.assertIn(".last-deployed", text)
        self.assertIn("-Rollback", text)

    def test_it_verifies_the_service_came_back(self):
        """只切版本不驗證，等於把「有沒有真的活著」留給下一個發現的人。"""
        text = DEPLOY.read_text(encoding="utf-8-sig")
        self.assertIn("/health/tunnel", text)
        self.assertIn("checkout -q $current", text, "健康檢查失敗要能自動回滾")

    def test_it_also_stops_processes_that_claim_the_port_without_holding_it(self):
        """失去埠的舊行程對「誰在聽這個埠」是隱形的，所以會一路累積。

        2026-09-07 實測：兩個 9/4 啟動、命令列寫著 `--port 8000` 的 uvicorn 還活著
        78 小時，佔 66MB，但不持有 8000。歷次部署只查監聽者，所以一次都沒清到。

        這裡只比「它有沒有去問命令列」——分類對不對由下面那條餵真拓樸的測試證。
        """
        text = DEPLOY.read_text(encoding="utf-8-sig")
        for needle, why in (
            ("Win32_Process", "沒有查命令列，就只看得到持有埠的行程"),
            ('CommandLine -like "*--port $Port*"', "沒有比對埠號，會誤殺 8200 的業務系統"),
            ("ParentProcessId", "沒有拿父行程，就分不出啟動殼與孤兒"),
            ("$split.Launchers + $split.Orphans", "分了類卻沒有把兩堆都併進要停的清單"),
        ):
            self.assertIn(needle, text, f"部署腳本少了這一段：{why}")

    def test_the_launcher_shell_is_not_reported_as_an_orphan(self):
        """把五組行程拓樸餵進真正的判定函式，看它分得對不對。

        上一版只斷言「那幾行程式碼在」，於是 2026-09-07 的部署照樣印出
        「發現 1 個孤兒行程：50700」——50700 是 start-ut-cs-bot.ps1 的 venv
        啟動殼（實測 8 個模組、0 個 site-packages、單執行緒、4MB），它的命令列
        必然含 uvicorn 與 --port，而它必然不持有埠。也就是**每一次正常部署都會
        恰好多喊一個假孤兒**，而永遠亮著的警報會把真孤兒藏進自己的背景值裡。

        不 dot-source 整支腳本——它有頂層程式碼，載進來會真的去部署。改用
        PowerShell 自己的剖析器把那個函式挖出來單獨執行。
        """
        harness = textwrap.dedent(r"""
            $ErrorActionPreference = "Stop"
            $errors = $null
            $ast = [System.Management.Automation.Language.Parser]::ParseFile(
                "%DEPLOY%", [ref]$null, [ref]$errors)
            if ($errors) { "PARSE_FAILED:" + $errors.Count; exit 1 }
            $pred = [Func[System.Management.Automation.Language.Ast, bool]] {
                param($n)
                ($n -is [System.Management.Automation.Language.FunctionDefinitionAst]) `
                    -and ($n.Name -eq 'Split-PortClaimants')
            }
            $fn = @($ast.FindAll($pred, $true))
            if ($fn.Count -ne 1) { "FUNC_NOT_FOUND:" + $fn.Count; exit 1 }
            Invoke-Expression $fn[0].Extent.Text
            if (-not (Get-Command Split-PortClaimants -ErrorAction SilentlyContinue)) {
                "LOAD_FAILED"; exit 1
            }
            function P($id, $parent) {
                [PSCustomObject]@{ ProcessId = $id; ParentProcessId = $parent }
            }
            function Show($name, $r) {
                "$name|launchers=" + (@($r.Launchers) -join ',') +
                    "|orphans=" + (@($r.Orphans) -join ',')
            }
            Show "real" (Split-PortClaimants -Listeners @(9676) `
                -Claimants @((P 9676 50700), (P 50700 19964)))
            Show "with_orphans" (Split-PortClaimants -Listeners @(9676) `
                -Claimants @((P 9676 50700), (P 50700 19964), (P 11111 1), (P 22222 1)))
            Show "service_down" (Split-PortClaimants -Listeners @() `
                -Claimants @((P 11111 1), (P 50700 19964)))
            Show "orphan_is_a_parent" (Split-PortClaimants -Listeners @(9676) `
                -Claimants @((P 9676 50700), (P 50700 19964), (P 33333 1), (P 44444 33333)))
            Show "two_services" (Split-PortClaimants -Listeners @(9676, 8888) `
                -Claimants @((P 9676 50700), (P 50700 1), (P 8888 7777), (P 7777 1)))
        """).replace("%DEPLOY%", str(DEPLOY).replace("\\", "\\\\"))

        out = _run_powershell(harness)
        got = dict(
            (line.split("|", 1)[0], line.split("|", 1)[1])
            for line in out.splitlines() if "|" in line)

        # 正對照先跑：判定函式**看得見**真孤兒。少了這一條，一個永遠回空的
        # 函式會讓下面每一條「orphans=」都通過。
        #
        # 它只斷言 orphans 那一半，不碰 launchers——2026-09-07 的突變實測教訓：
        # 第一版連 launchers 一起斷言，於是「拿掉啟動殼那一層」這發突變被正對照
        # 先攔下來，下面四條一條都沒跑到。斷言是循序的，第一條紅了後面就不執行，
        # 所以**管太寬的閘門會遮住它下游每一條斷言的證明力**：那一輪紅了，卻沒有
        # 證明 real 那條咬得住任何東西。閘門只該守它自己那件事。
        self.assertIn("orphans=11111,22222", got.get("with_orphans", ""),
                      "判定函式連真孤兒都認不出來，它自己壞了")

        self.assertEqual(got.get("real"), "launchers=50700|orphans=",
                         "把 venv 啟動殼當成孤兒了——每次正常部署都會誤報一次")
        self.assertEqual(got.get("service_down"), "launchers=|orphans=11111,50700",
                         "服務全掛時沒有在聽的行程，兩個都該算孤兒")
        self.assertEqual(got.get("orphan_is_a_parent"),
                         "launchers=50700|orphans=33333,44444",
                         "孤兒剛好是另一個不在聽行程的父，不能因此變成啟動殼")
        self.assertEqual(got.get("two_services"), "launchers=50700,7777|orphans=",
                         "兩組服務各自的啟動殼都不該被當成孤兒")

    def test_it_does_not_touch_customer_data(self):
        text = DEPLOY.read_text(encoding="utf-8-sig")
        for forbidden in ("git clean", "Remove-Item", "git reset --hard", "rm -rf"):
            self.assertNotIn(forbidden, text,
                             f"部署腳本不該出現 {forbidden}：data/ 底下是顧客資料")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
