# -*- coding: utf-8 -*-
"""scripts/commit_knife.sh：一刀一提交的固定形狀。用真的暫存 git repo 跑（假 git 對「誰被暫存」沒有意見）。

守的是：只提交列出的路徑、別人暫存的檔留在 index；暫存數≠路徑數就停而且不動 index；拒絕 . / glob / 絕對路徑；
別人的鎖在就等；沒變化的路徑不准列（Codex G-M r1）。pre-commit hook 在暫存 repo 裡不存在，所以這裡測的是腳本本身。
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
SCRIPT = ROOT / "scripts" / "commit_knife.sh"
BASH = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else "bash"


def _git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True, text=True, encoding="utf-8", env=env).stdout.strip()


class CommitKnifeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(self._tmp.name)
        self.repo, self.win = base / "repo", base / "win"
        self.repo.mkdir(); self.win.mkdir()
        _git(self.repo, "init", "-q"); _git(self.repo, "config", "user.email", "t@example.com"); _git(self.repo, "config", "user.name", "t")
        for p in ("mine.py", "peer.py", "other.py"):
            (self.repo / p).write_text("v1\n", encoding="utf-8")
        _git(self.repo, "add", "-A"); _git(self.repo, "commit", "-q", "-m", "v1")
        (self.repo / "mine.py").write_text("v2\n", encoding="utf-8")
        (self.repo / "peer.py").write_text("peer wip\n", encoding="utf-8"); _git(self.repo, "add", "peer.py")   # 同伴暫存中的檔
        self.msg = base / "msg.txt"; self.msg.write_text("commit mine\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, *paths):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["QF_MUTATION_WINDOW"] = str(self.win)
        return subprocess.run([BASH, str(SCRIPT), "s1", "task", str(self.msg), *paths], cwd=self.repo,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)

    def test_commits_only_the_listed_path_and_leaves_the_peers_file_staged(self):
        r = self._run("mine.py")
        self.assertEqual(0, r.returncode, r.stdout + r.stderr)
        self.assertEqual("mine.py", _git(self.repo, "show", "--name-only", "--format=", "HEAD"))
        self.assertEqual("peer.py", _git(self.repo, "diff", "--cached", "--name-only"), "同伴暫存的檔要留在 index")
        self.assertFalse(list(self.win.iterdir()), "鎖要放掉")

    def test_refuses_dot_globs_absolute_paths_dirs_dups_and_unchanged_files_before_touching_the_index(self):
        (self.repo / "dir").mkdir(); (self.repo / "dir/a.py").write_text("a\n", encoding="utf-8"); (self.repo / "dir/b.py").write_text("b\n", encoding="utf-8")
        cases = [(".",), ("*.py",), (str(self.repo / "mine.py"),), ("other.py",), ("nope.py",),
                 ("./mine.py",), ("dir",), ("dir/",), ("dir", "dir"), ("mine.py", "mine.py"), ("dir/../mine.py",)]
        for bad in cases:
            r = self._run(*bad)
            self.assertEqual(5, r.returncode, (bad, r.stderr))
            self.assertEqual("peer.py", _git(self.repo, "diff", "--cached", "--name-only"), f"{bad}：被擋時 index 不能變")
        self.assertFalse(list(self.win.iterdir()))
        r = self._run("dir/a.py", "dir/b.py")
        self.assertEqual(0, r.returncode, r.stderr)
        self.assertEqual({"dir/a.py", "dir/b.py"}, set(_git(self.repo, "show", "--name-only", "--format=", "HEAD").split()))

    def test_waits_when_another_sessions_lock_is_present(self):
        (self.win / "precommit.lock").mkdir()
        r = self._run("mine.py")
        self.assertEqual(3, r.returncode, r.stderr)
        self.assertEqual("peer.py", _git(self.repo, "diff", "--cached", "--name-only"))
        self.assertTrue((self.win / "precommit.lock").exists(), "別人的鎖不能被動")

    def test_two_sessions_racing_for_the_window_only_one_commits(self):
        """Codex r2：各自 mkdir 不是互斥；改單一全域鎖後，兩個程序同時進來只有一個能提交。"""
        import concurrent.futures
        (self.repo / "two.py").write_text("v2\n", encoding="utf-8")
        with concurrent.futures.ThreadPoolExecutor(2) as ex:
            f1 = ex.submit(self._run, "mine.py"); f2 = ex.submit(self._run, "two.py")
            r1, r2 = f1.result(), f2.result()
        codes = sorted([r1.returncode, r2.returncode])
        self.assertEqual([0, 3], codes, (r1.stdout, r1.stderr, r2.stdout, r2.stderr))
        self.assertEqual("peer.py", _git(self.repo, "diff", "--cached", "--name-only"))
        self.assertFalse(list(self.win.iterdir()), "鎖要放掉")


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
