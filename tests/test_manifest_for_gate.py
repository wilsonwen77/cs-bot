# -*- coding: utf-8 -*-
"""scripts/manifest_for_gate.py（E-12）：一列追蹤表＋cs-bot manifest＋本刀目標 → 全域閘門格式。

守的是（Codex r1 Critical／Major）：收據存在≠通過——只有寫著本刀且總評通過的收據才 pass、才能寫 verifiedBy；
scope 只放本刀目標且必須是 loop 的子集；測試檔要在目標裡；finalGate 永遠 conditional；缺件標 partial／n/a。
"""
from __future__ import annotations

import datetime
import json
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from scripts import knife_ledger as kl  # noqa: E402
from scripts import manifest_for_gate as mg  # noqa: E402

NOW = datetime.datetime(2026, 9, 14, 16, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
MANIFEST = {"taskId": "t", "owner": "cs-bot-27", "risk": "L", "scope": {"willChange": ["app/a.py", "tests/x.py", "tests/y.py"]},
            "closureAudit": {"worktreeStatus": "w", "untrackedArtifacts": "u", "legacyManifests": "l", "blockedGates": "b",
                             "deployment": "d"}}


class ConverterTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        (self.root / "devloop/reviews").mkdir(parents=True)
        (self.root / "tests").mkdir(); (self.root / "tests/x.py").write_text("# t\n", encoding="utf-8")
        (self.root / "docs").mkdir()
        self.passing = "devloop/reviews/2026-09-14-x-codex-r2.md"
        self.rejected = "devloop/reviews/2026-09-14-x-codex-r1.md"
        (self.root / self.passing).write_text("# 收據 — X 刀 r2\n...\n總評：通過（附非阻斷殘留）\n", encoding="utf-8")
        (self.root / self.rejected).write_text("# 收據 — X 刀 r1\n...\n總評：退修\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _row(self, s1, s4="需要 團隊 決定 r2", s6="precommit=3200 綠；殘留=a、b；突變=6/6"):
        return kl.Row(["X 刀", s1, "本表；deploymentPlan=不適用：驗收", "dc4e54c", s4, "不適用：驗收", s6])

    def _build(self, row, **kw):
        kw.setdefault("targets", ["app/a.py", "tests/x.py"]); kw.setdefault("test_path", "tests/x.py")
        kw.setdefault("committed_receipts_only", False)     # 暫存目錄不是 git；HEAD 讀取的規則在 test_knife_ledger 用真 git 測
        return mg.build(row, MANIFEST, started="2026-09-14T15:00:00+08:00", now=NOW, root=self.root, **kw)

    def test_only_a_receipt_that_names_the_knife_and_passes_counts_as_verified(self):
        d = self._build(self._row(f"{self.rejected}、-r2.md"))
        by_id = {e["id"]: e for e in d["evidence"]}
        self.assertEqual("partial", by_id["receipt-1"]["status"], "退修收據不是 pass")
        self.assertEqual("pass", by_id["receipt-2"]["status"], "寫著 X 刀、總評通過 → pass")
        self.assertEqual(mg.VERIFIER_WHEN_PASSED, d["roundDeltaTest"]["verifiedBy"])
        self.assertEqual([self.passing], d["roundDeltaTest"]["verifiedByReceipts"])
        self.assertEqual("receipt-2", d["roundDeltaTest"]["evidenceId"], "evidenceId 指向通過的那份")

    def test_without_a_passing_receipt_nothing_claims_verification(self):
        d = self._build(self._row(self.rejected))
        self.assertTrue(all(e["status"] == "partial" for e in d["evidence"] if e["kind"] == "review"))
        self.assertEqual(mg.VERIFIER_WHEN_NOT, d["roundDeltaTest"]["verifiedBy"])
        self.assertTrue(any("尚無通過的審查收據" in r for r in d["residuals"]))
        # 通過的收據但寫的是別把刀 → 也不算
        (self.root / self.passing).write_text("# 收據 — Y 刀\n總評：通過\n", encoding="utf-8")
        d = self._build(self._row(self.passing))
        self.assertEqual(mg.VERIFIER_WHEN_NOT, d["roundDeltaTest"]["verifiedBy"], "收據寫的是別把刀")
        # 兩個總評（不管順序）都不算：退修後追加通過、通過後追加退修，都是「恰好一個」的違反
        for body in ("# X 刀\n總評：通過\n總評：退修\n", "# X 刀\n總評：退修\n總評：通過\n"):
            (self.root / self.passing).write_text(body, encoding="utf-8")
            self.assertEqual(mg.VERIFIER_WHEN_NOT, self._build(self._row(self.passing))["roundDeltaTest"]["verifiedBy"], body)
        # 非逐字的通過類（附阻斷殘留）不算
        (self.root / self.passing).write_text("# X 刀\n總評：通過（附阻斷殘留）\n", encoding="utf-8")
        self.assertEqual(mg.VERIFIER_WHEN_NOT, self._build(self._row(self.passing))["roundDeltaTest"]["verifiedBy"])

    def test_coverage_is_declared_not_assumed(self):
        d = self._build(self._row(self.passing))
        self.assertEqual({"allow": False, "deny": False, "dependency": False, "mutation": True}, d["roundDeltaTest"]["coverage"],
                         "沒有 --coverage 就不宣稱 allow/deny/dependency")
        d = self._build(self._row(self.passing), coverage=("allow", "deny"))
        self.assertEqual((True, True, False), tuple(d["roundDeltaTest"]["coverage"][k] for k in ("allow", "deny", "dependency")))
        with self.assertRaises(ValueError):
            self._build(self._row(self.passing), coverage=("everything",))
        with self.assertRaises(ValueError):
            self._build(self._row(self.passing), targets=[])
        with self.assertRaises(ValueError):
            self._build(self._row(self.passing), targets=["app/a.py"], test_path="")
        with self.assertRaises(ValueError):
            self._build(self._row(self.passing), verdict_receipt="../outside.md")

    def test_scope_is_the_knifes_own_targets_and_must_stay_inside_the_loop(self):
        d = self._build(self._row(self.passing))
        self.assertEqual(["app/a.py", "tests/x.py"], d["scope"]["willChange"], "只放本刀目標，不抄整個 loop")
        with self.assertRaises(ValueError):
            self._build(self._row(self.passing), targets=["app/a.py", "app/not-in-loop.py"], test_path=None)
        with self.assertRaises(ValueError):
            self._build(self._row(self.passing), targets=["app/a.py"], test_path="tests/x.py")

    def test_every_field_the_gate_reads_is_present_and_honest(self):
        d = self._build(self._row(self.passing))
        self.assertEqual("quality-federation.v8", d["schemaVersion"])
        self.assertEqual(("X 刀", "L", ["T1"]), (d["task"]["title"], d["task"]["level"], d["task"]["types"]))
        for g in ("MT1", "MT2", "MT3"):
            cmd = d["requiredChecks"][g]["command"]
            self.assertEqual(["bash", "scripts/mt_run.sh"], cmd[:2], "閘門白名單：bare bash＋repo 內腳本")
            self.assertLessEqual(d["requiredChecks"][g]["timeoutSec"], 300)
        self.assertEqual(["a", "b"], d["residuals"])
        for f in ("worktreeStatus", "untrackedArtifacts", "legacyManifests", "blockedManifests", "deploymentStatus",
                  "residualDisposition", "nextAction"):
            self.assertTrue(d["closureAudit"][f], f)
        self.assertEqual("conditional", d["finalGate"]["status"], "轉換器永遠不寫 ready")
        self.assertTrue(d["roundDeltaTest"]["coverage"]["mutation"])
        self.assertEqual("added", d["roundDeltaTest"]["changeKind"]); self.assertNotIn("baselineSha256", d["roundDeltaTest"])
        d2 = self._build(self._row(self.passing), test_tracked=True, baseline_sha256="a" * 64)
        self.assertEqual(("strengthened", "a" * 64), (d2["roundDeltaTest"]["changeKind"], d2["roundDeltaTest"]["baselineSha256"]))

    def test_missing_pieces_are_marked_not_invented(self):
        row = kl.Row(["Y", "a", "deploymentPlan=要上線", "—", "—", "—", "—"])
        d = mg.build(row, MANIFEST, started="2026-09-14T15:00:00+08:00", targets=["app/a.py", "tests/x.py"], test_path="tests/x.py",
                     now=NOW, root=self.root, committed_receipts_only=False)
        self.assertIn("n/a（追蹤表第 6 格尚未填）", d["residuals"])
        self.assertFalse(d["roundDeltaTest"]["coverage"]["mutation"])
        self.assertEqual(["knife-test", "knife-ledger-row"], [e["id"] for e in d["evidence"]], "沒收據 → 只剩測試檔＋追蹤表列")
        self.assertEqual(mg.VERIFIER_WHEN_NOT, d["roundDeltaTest"]["verifiedBy"])
        self.assertIn("找不到定義", d["task"]["typesNote"])


class CliTests(unittest.TestCase):
    def test_refuses_unknown_knife_bad_time_out_of_scope_targets_and_manifest_lookalike_names(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            ledger = base / "l.md"; ledger.write_text(f"{kl.HEADING}\n\n{kl.HEADER}\n|---|---|---|---|---|---|---|\n"
                                                      "| K | a | deploymentPlan=要上線 | — | — | — | — |\n", encoding="utf-8")
            man = base / "m.json"; man.write_text(json.dumps(MANIFEST), encoding="utf-8")
            common = ["--ledger", str(ledger), "--manifest", str(man), "--started", "2026-09-14T15:00:00+08:00",
                      "--targets", "app/a.py,tests/x.py", "--test-path", "tests/x.py"]
            self.assertEqual(2, mg.main(["--knife", "Nope", *common, "--out", str(base / "o.json")]))
            self.assertEqual(2, mg.main(["--knife", "K", "--ledger", str(ledger), "--manifest", str(man), "--started", "yesterday",
                                         "--targets", "app/a.py,tests/x.py", "--test-path", "tests/x.py", "--out", str(base / "o.json")]))
            self.assertEqual(2, mg.main(["--knife", "K", "--ledger", str(ledger), "--manifest", str(man), "--started", "2026-09-14T15:00:00+08:00",
                                         "--targets", "app/elsewhere.py,tests/x.py", "--test-path", "tests/x.py", "--out", str(base / "o.json")]), "目標不在 loop 範圍")
            self.assertEqual(2, mg.main(["--knife", "K", "--ledger", str(ledger), "--manifest", str(man), "--started", "2026-09-14T15:00:00+08:00",
                                         "--targets", "", "--test-path", "tests/x.py", "--out", str(base / "o.json")]), "空目標")
            with self.assertRaises(SystemExit):
                mg.main(["--knife", "K", "--ledger", str(ledger), "--manifest", str(man), "--started", "2026-09-14T15:00:00+08:00",
                         "--targets", "app/a.py", "--out", str(base / "o.json")])     # 沒給 --test-path → argparse 拒
            self.assertEqual(2, mg.main(["--knife", "K", *common, "--out", str(base / "acceptance.manifest.fake.json")]), "輸出不可冒充 manifest 的名字")
            self.assertFalse((base / "acceptance.manifest.fake.json").exists())
            self.assertFalse((base / "o.json").exists(), "被拒時不寫檔")
            self.assertEqual(0, mg.main(["--knife", "K", *common, "--out", str(base / "acceptance.gate-view.k.json")]))
            out = json.loads((base / "acceptance.gate-view.k.json").read_text(encoding="utf-8"))
            self.assertEqual(("K", ["app/a.py", "tests/x.py"], mg.VERIFIER_WHEN_NOT),
                             (out["task"]["title"], out["scope"]["willChange"], out["roundDeltaTest"]["verifiedBy"]))
            self.assertEqual({"allow": False, "deny": False, "dependency": False, "mutation": False}, out["roundDeltaTest"]["coverage"])


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
