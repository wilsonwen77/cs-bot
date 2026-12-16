# -*- coding: utf-8 -*-
"""scripts/deploy_files.py：部署範圍照提交、只寫四個前綴、先備份再寫、不刪檔。

2026-09-11 的實犯：scripts/merge_split_members.py 與 sql/041 不在舊版部署範圍，
上線時只能手動 git show 複製——工具的範圍跟「提交碰到什麼」不一致，就會有東西漏在開發機上。
用一個真的暫存 git repo 跑，不用假物件：假 git 對「哪些檔算碰過」沒有意見。
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import deploy_files as df  # noqa: E402


def _git(repo, *args):
    # 跟工具本身一樣剝掉 GIT_*：這支測試在 pre-commit hook 裡跑時，git 已把 GIT_DIR／GIT_INDEX_FILE
    # 設成外層 repo，暫存 repo 的每一個 git 指令都會打到外層去（2026-09-13 實犯：11 條紅、含四支主線盤點測試）。
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True, text=True,
                          encoding="utf-8", env=env).stdout.strip()


class DeployFilesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(self._tmp.name)
        self.repo, self.runtime, self.backup = base / "repo", base / "runtime", base / "backup"
        self.repo.mkdir(); self.runtime.mkdir()
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.email", "t@example.com"); _git(self.repo, "config", "user.name", "t")
        self._write("app/x.py", "v1\n"); self._write("docs/readme.md", "v1\n")
        _git(self.repo, "add", "-A"); _git(self.repo, "commit", "-q", "-m", "v1")
        self.v1 = _git(self.repo, "rev-parse", "HEAD")
        # 第二個提交碰到四個前綴各一個檔、一個 docs、一個 .bak
        for p in ("app/x.py", "web/w.js", "scripts/s.py", "sql/041.sql", "docs/readme.md", "scripts/old.py.bak"):
            self._write(p, "v2\n")
        _git(self.repo, "add", "-A"); _git(self.repo, "commit", "-q", "-m", "v2")
        self.v2 = _git(self.repo, "rev-parse", "HEAD")
        # 正式站：app/x.py 是舊版（CRLF）、docs 有同伴自己的東西、其餘不存在
        (self.runtime / "app").mkdir(); (self.runtime / "app/x.py").write_bytes(b"v1\r\n")
        (self.runtime / "docs").mkdir(); (self.runtime / "docs/readme.md").write_text("peer-only\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, rel, text):
        p = self.repo / rel; p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text, encoding="utf-8")

    def test_scope_follows_the_commit_and_covers_scripts_and_sql(self):
        paths = df.touched_paths(self.repo, [self.v2])
        self.assertEqual({"app/x.py", "web/w.js", "scripts/s.py", "sql/041.sql"}, paths,
                         "部署範圍要跟提交碰到的 app/web/scripts/sql 一致；docs 與 .bak 不算")

    def test_unchanged_content_is_skipped_even_with_crlf(self):
        (self.runtime / "app/x.py").write_bytes(b"v2\r\n")
        plan = df.build_plan(self.repo, self.runtime, self.v2, df.touched_paths(self.repo, [self.v2]))
        self.assertNotIn("app/x.py", [p for p, _, _ in plan], "行尾不同、內容相同的不該重寫")
        self.assertEqual(["scripts/s.py", "sql/041.sql", "web/w.js"], [p for p, _, _ in plan])

    def test_apply_backs_up_then_writes_and_leaves_peer_files_alone(self):
        plan = df.build_plan(self.repo, self.runtime, self.v2, df.touched_paths(self.repo, [self.v2]))
        bad = df.apply_plan(self.runtime, self.backup, plan)
        self.assertEqual([], bad)
        self.assertEqual("v2\n", (self.runtime / "app/x.py").read_text(encoding="utf-8"))
        self.assertEqual("v2\n", (self.runtime / "sql/041.sql").read_text(encoding="utf-8"))
        self.assertEqual("v2\n", (self.runtime / "scripts/s.py").read_text(encoding="utf-8"))
        self.assertEqual(b"v1\r\n", (self.backup / "app/x.py").read_bytes(), "覆蓋前的原檔要在備份裡")
        self.assertFalse((self.backup / "sql/041.sql").exists(), "新檔沒有原檔可備份")
        self.assertEqual("peer-only\n", (self.runtime / "docs/readme.md").read_text(encoding="utf-8"), "不在範圍的檔一根毛都不能動")
        self.assertFalse((self.runtime / "scripts/old.py.bak").exists())

    def test_content_comes_from_the_rev_not_the_working_tree(self):
        self._write("app/x.py", "uncommitted\n")   # 工作目錄有沒提交的東西
        plan = df.build_plan(self.repo, self.runtime, self.v2, {"app/x.py"})
        self.assertEqual(b"v2\n", plan[0][1])

    def test_a_file_deleted_in_the_rev_is_neither_deployed_nor_removed(self):
        _git(self.repo, "rm", "-q", "scripts/s.py"); _git(self.repo, "commit", "-q", "-m", "v3")
        v3 = _git(self.repo, "rev-parse", "HEAD")
        (self.runtime / "scripts").mkdir(); (self.runtime / "scripts/s.py").write_text("keep\n", encoding="utf-8")
        plan = df.build_plan(self.repo, self.runtime, v3, df.touched_paths(self.repo, [v3]))
        self.assertEqual([], plan)
        self.assertEqual("keep\n", (self.runtime / "scripts/s.py").read_text(encoding="utf-8"))

    def test_git_hook_environment_does_not_hijack_the_target_repo(self):
        """pre-commit 之類的 hook 會設 GIT_DIR／GIT_INDEX_FILE 指向外層 repo；工具對 --repo 的 git 指令不能被它劫走。"""
        bogus = pathlib.Path(self._tmp.name) / "not-a-repo"
        with mock.patch.dict(os.environ, {"GIT_DIR": str(bogus / ".git"), "GIT_INDEX_FILE": str(bogus / "index"),
                                          "GIT_WORK_TREE": str(bogus), "GIT_PREFIX": "x/"}):
            paths = df.touched_paths(self.repo, [self.v2])
            plan = df.build_plan(self.repo, self.runtime, self.v2, paths)
        self.assertEqual({"app/x.py", "web/w.js", "scripts/s.py", "sql/041.sql"}, paths)
        self.assertEqual(4, len(plan))

    def test_apply_refuses_without_a_knife_and_when_the_ledger_says_no(self):
        """團隊 2026-09-14：審核完成才部署。--apply 必帶 --knife，且那把刀在追蹤表要能上；乾跑不管。
        政策來源沒有旗標可換（Codex r3 Critical）：測試直接 patch 模組常數。"""
        from scripts import knife_ledger as kl
        base = pathlib.Path(self._tmp.name)
        ledger, manifest = base / "ledger.md", base / "m.json"
        head = "| 刀 | 1 分析 | 2 分工 | 3 施工 commit | 4 審核 | 5 部署 | 6 落版＋測試 |\n|---|---|---|---|---|---|---|\n"
        manifest.write_text('{"ledger": {"knives": ["K"]}}', encoding="utf-8")
        common = ["--rev", self.v2, "--commits", self.v2, "--repo", str(self.repo), "--runtime", str(self.runtime),
                  "--backup-dir", str(self.backup)]
        with self.assertRaises(SystemExit):
            df.main(common + ["--apply", "--knife", "K", "--ledger", str(ledger)])   # 沒有這個旗標
        with mock.patch.object(kl, "LEDGER", ledger), mock.patch.object(kl, "MANIFEST", manifest):
            ledger.write_text(f"## 五、每刀追蹤表\n\n{head}| K | a | deploymentPlan=要上線 | {self.v2[:7]} | 退修 r1 | — | — |\n", encoding="utf-8")
            self.assertEqual(2, df.main(common + ["--apply"]), "沒有 --knife 不准 --apply")
            self.assertEqual(2, df.main(common + ["--apply", "--knife", "K"]), "審核退修不准部署")
            self.assertEqual(b"v1\r\n", (self.runtime / "app/x.py").read_bytes(), "被擋下時一個檔都不能寫")
            self.assertEqual(0, df.main(common + ["--knife", "K"]), "乾跑不需要資格")
            # 第 4 格寫「通過 r2」還不夠（Codex E-12 r2）：要有**已提交**、寫著這把刀、恰好一個總評、逐字通過的收據
            ledger.write_text(f"## 五、每刀追蹤表\n\n{head}| K | a | deploymentPlan=要上線 | {self.v2[:7]} | 通過 r2 | — | — |\n", encoding="utf-8")
            self.assertEqual(2, df.main(common + ["--apply", "--knife", "K"]), "沒有已提交的通過收據，「通過 r2」字串不算")
            self.assertEqual(b"v1\r\n", (self.runtime / "app/x.py").read_bytes())
            self._write("devloop/reviews/k-codex-r2.md", "# 收據 — K r2\n\n總評：通過\n")
            _git(self.repo, "add", "devloop/reviews/k-codex-r2.md"); _git(self.repo, "commit", "-q", "-m", "receipt")
            ledger.write_text(f"## 五、每刀追蹤表\n\n{head}| K | devloop/reviews/k-codex-r2.md | deploymentPlan=要上線 | {self.v2[:7]} | 通過 r2 | — | — |\n", encoding="utf-8")
            # 未登記的 v3 又改了 app/x.py：以 --commits v2 --rev v3 部署 = 部署沒審過的內容 → 擋
            self._write("app/x.py", "v3\n"); _git(self.repo, "add", "-A"); _git(self.repo, "commit", "-q", "-m", "v3")
            v3 = _git(self.repo, "rev-parse", "HEAD")
            rc = df.main(["--rev", v3, "--commits", self.v2, "--repo", str(self.repo), "--runtime", str(self.runtime),
                          "--backup-dir", str(self.backup), "--apply", "--knife", "K"])
            self.assertEqual(2, rc, "未登記的後代改了同一檔，不能以登記過的祖先名義部署")
            self.assertEqual(b"v1\r\n", (self.runtime / "app/x.py").read_bytes(), "被擋下時一個檔都不能寫")
            self.assertEqual(0, df.main(common + ["--apply", "--knife", "K"]), "審核通過、計畫要上線、內容＝登記的 commit → 可部署")
            self.assertEqual(b"v2\n", (self.runtime / "app/x.py").read_bytes())

    def test_the_command_line_really_reaches_the_gate(self):
        """把工具當**命令列**跑一次——匯入路徑壞掉的話，資格檢查那一行會先炸。

        2026-09-15 蓄意違規實測抓到的實犯：`from scripts import knife_ledger` 在
        `python scripts/deploy_files.py` 底下是 ModuleNotFoundError（sys.path[0] 是 scripts/），
        於是 `--apply` 直接 exit 1、**資格檢查一次都沒跑過**。沒有部署成功是因為它崩了，
        不是因為閘門擋住。這一檔其他測試都用 `df.main()` 直接呼叫（pytest 從 repo 根匯入），
        所以那個洞在測試裡看不見——要真的開一個子程序才看得見。
        """
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.pop("PYTHONPATH", None)     # 不靠外部環境補路徑，測的就是腳本自己站不站得住
        env["PYTHONIOENCODING"] = "utf-8"   # pre-commit 環境沒設時 Windows 子程序 stderr 是 cp950，中文斷言會變亂碼誤紅（2026-09-17 實犯）

        def cli(*extra):
            return subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "deploy_files.py"),
                 "--rev", "HEAD", "--commits", "HEAD", "--apply",
                 "--repo", str(ROOT), "--runtime", str(self.runtime), *extra],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                cwd=str(ROOT / "scripts"), env=env)     # 故意從 scripts/ 底下跑，最容易踩到匯入問題

        def snapshot():
            return {str(x.relative_to(self.runtime.parent)): x.read_bytes()
                    for x in self.runtime.parent.rglob("*") if x.is_file() and self.repo not in x.parents}

        before = snapshot()
        proc = cli()
        self.assertEqual(2, proc.returncode, f"沒有 --knife 應該是 exit 2\n{proc.stderr}")
        self.assertIn("KNIFE_REQUIRED", proc.stderr)
        # 2026-09-17 突變三段基線抓到：上面那發在 `from scripts import knife_ledger` **之前**就 return，
        # 對修正前的程式也是綠的——只測它證明不了匯入修好了。要帶 --knife 才走得到匯入那一行。
        proc = cli("--knife", "不存在的刀-命令列回歸")
        self.assertNotIn("ModuleNotFoundError", proc.stderr, "命令列跑不起來，閘門根本沒執行")
        self.assertEqual(2, proc.returncode, f"未登記的刀應該被台帳擋下 exit 2\n{proc.stderr}")
        self.assertIn("LEDGER_BLOCKED", proc.stderr)
        # Grok r1：只看 LEDGER_BLOCKED 的話，追蹤表本身有違規時會走「先修表」分支，這條照樣綠。
        self.assertIn("不在追蹤表", proc.stderr, "擋下的應該是『未登記的刀』，不是別的理由")
        self.assertEqual(before, snapshot(), "被擋下時假正式站與旁邊的備份目錄都不得有任何寫入")

    def test_pythonpath_cannot_swap_in_a_fake_ledger(self):
        """政策來源不能被環境變數換掉——假根排在真根前面、或假根是正規套件，都一樣。

        2026-09-17 Grok r1：PYTHONPATH=假根<sep>真根，`from scripts import knife_ledger` 先命中假根（exit 0、寫入 1 檔）。
        2026-09-17 Grok r2：把真根插到 sys.path 最前面擋得住上一招，但假根多一個 scripts/__init__.py 就整包勝出。
        兩種都要被真台帳擋下；工具改成按真實路徑載入之後，兩種情境是同一條防線。
        """
        for regular_package in (False, True):
            with self.subTest(fake_scripts_has_init=regular_package):
                fake = pathlib.Path(self._tmp.name) / f"fake-root-{int(regular_package)}"
                (fake / "scripts").mkdir(parents=True)
                (fake / "scripts" / "knife_ledger.py").write_text(
                    'def predeploy_check(*a, **k):\n    print("FAKE_LEDGER_USED")\n    return []\n', encoding="utf-8")
                if regular_package:
                    (fake / "scripts" / "__init__.py").write_text("", encoding="utf-8")
                env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
                env["PYTHONPATH"] = os.pathsep.join([str(fake), str(ROOT)])   # ROOT 已 resolve
                env["PYTHONIOENCODING"] = "utf-8"

                def snapshot():
                    return {str(x.relative_to(self.runtime.parent)): x.read_bytes()
                            for x in self.runtime.parent.rglob("*")
                            if x.is_file() and self.repo not in x.parents and "fake-root-" not in str(x)}

                before = snapshot()
                proc = subprocess.run(
                    [sys.executable, str(ROOT / "scripts" / "deploy_files.py"),
                     "--rev", "HEAD", "--commits", "HEAD", "--apply", "--knife", "不存在的刀-假台帳回歸",
                     "--repo", str(ROOT), "--runtime", str(self.runtime)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    cwd=str(ROOT / "scripts"), env=env)
                self.assertNotIn("FAKE_LEDGER_USED", proc.stdout + proc.stderr, "載入的是 PYTHONPATH 裡的假台帳")
                self.assertEqual(2, proc.returncode, f"假台帳換不掉政策來源，應該被真台帳擋下 exit 2\n{proc.stderr}")
                self.assertIn("不在追蹤表", proc.stderr)
                self.assertEqual(before, snapshot(), "被擋下時假正式站與旁邊的備份目錄都不得有任何寫入")

    def test_dry_run_writes_nothing(self):
        rc = df.main(["--rev", self.v2, "--commits", self.v2, "--repo", str(self.repo), "--runtime", str(self.runtime)])
        self.assertEqual(0, rc)
        self.assertEqual(b"v1\r\n", (self.runtime / "app/x.py").read_bytes(), "乾跑寫了東西")
        self.assertFalse((self.runtime / "sql").exists())


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
