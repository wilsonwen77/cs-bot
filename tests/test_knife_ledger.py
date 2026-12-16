# -*- coding: utf-8 -*-
"""每刀六步追蹤表的閘門（規則在 scripts/knife_ledger.py，表在 docs/WORK-ALLOCATION-PLAN-20260914.md 第五節）。

團隊 2026-09-14：之前每次分析都有方案，但有的沒進行、有的沒檢測、有的沒審核就部署、有的部署後沒再測。
這條測試在 pre-commit 全套裡讀那張表，**跳步就紅**；同一套規則也擋 scripts/deploy_files.py --apply。
Codex r1／r2（2026-09-14）補的洞都有一條 deny 測試在下面：子字串判決、無限逃生口、假雜湊、非祖先、誘餌表、
HTML 註解裡的表、刪列、計畫與部署不一致、假 override、第 6 格只有鍵沒有值。

直跑：PYTHONIOENCODING=utf-8 ./.venv/Scripts/python.exe tests/test_knife_ledger.py
"""
from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from scripts import knife_ledger as kl  # noqa: E402

H = kl.HEADING
HDR = kl.HEADER
SEP = "|---|---|---|---|---|---|---|"
GOOD6 = "revision=abc1234；時間=2026-09-14 12:00+08:00；探針=綠 4/4；precommit=3000 綠；突變=3/3；殘留=無；receipt=runtime-backup-x"


def table(*rows: str, header: str = HDR, sep: str = SEP, prefix: str = "") -> str:
    return f"{H}\n\n{prefix}{header}\n{sep}\n" + "\n".join(rows) + "\n"


def row(name="X", s1="a", s2="deploymentPlan=要上線", s3="1234567", s4="通過 r1",
        s5="已部署 abc1234 2026-09-14 12:00+08:00", s6=GOOD6) -> str:
    return f"| {name} | {s1} | {s2} | {s3} | {s4} | {s5} | {s6} |"


def check(text, **kw):
    kw.setdefault("git", False)
    return kl.check(text, **kw)


class KnifeLedgerGate(unittest.TestCase):
    def test_git_is_available_or_the_gate_fails_closed(self):
        self.assertTrue(kl.commit_exists("HEAD"), "閘門要能問 git；問不到就不能說表是對的")

    def test_the_real_ledger_has_no_skipped_steps_and_matches_the_manifest_knife_list(self):
        violations, notes = kl.check(kl.LEDGER.read_text(encoding="utf-8"), ids=kl.knife_ids())
        for n in notes:
            print("提醒：", n)
        self.assertEqual([], violations, "\n".join(violations))

    # ---- allow ----
    def test_a_clean_deployed_row_and_a_clean_not_applicable_row_pass(self):
        self.assertEqual(([], []), check(table(row())))
        v, n = check(table(row(s2="deploymentPlan=不適用：文件", s5="不適用：文件", s6="precommit=3000 綠；殘留=無")))
        self.assertEqual(([], []), (v, n))

    def test_blocked_and_stuck_rows_are_allowed_but_reported(self):
        v, n = check(table(row(s4="有條件 r3（治理鏈）", s5="受阻：G0", s6="—"), row(name="Y", s4="—", s5="—", s6="—")))
        self.assertEqual([], v)
        self.assertEqual(2, len(n), n)

    # ---- deny：判決 ----
    def test_only_anchored_pass_verdicts_can_deploy(self):
        for s4 in ("退修 r1", "未通過 r1", "通過（附非阻斷殘留）未審核 r1", "有條件 r1", "需要 團隊 決定 r2", "通過", "通過 rX"):
            v, _ = check(table(row(s4=s4)))
            self.assertTrue(v, s4)

    def test_wilson_override_needs_a_real_receipt_naming_the_knife_and_revision(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            (root / "devloop/decisions").mkdir(parents=True)
            good = "devloop/decisions/ok.md"
            (root / good).write_text("刀 X；revision abc1234；團隊 原話…", encoding="utf-8")
            ok = f"有條件 r4（治理鏈）；團隊 override：overrideReceipt={good}"
            self.assertEqual([], check(table(row(s4=ok)), root=root)[0], "有效 override 可部署")
            for s4, why in ((f"拒絕 r1；團隊 override：overrideReceipt={good}", "拒絕不能 override"),
                            ("有條件 r4；團隊 override：overrideReceipt=devloop/decisions/none.md", "收據不存在"),
                            ("有條件 r4；團隊 override 隨便寫", "格式不對")):
                self.assertTrue(check(table(row(s4=s4)), root=root)[0], why)
            (root / good).write_text("別把刀 Y；revision abc1234", encoding="utf-8")
            self.assertTrue(any("沒有寫這把刀" in x for x in check(table(row(s4=ok)), root=root)[0]))
            (root / good).write_text("刀 X；沒有 revision", encoding="utf-8")
            self.assertTrue(any("沒有寫部署的 revision" in x for x in check(table(row(s4=ok)), root=root)[0]))

    # ---- deny：部署格與計畫 ----
    def test_step5_has_three_shapes_and_must_match_the_plan_fixed_in_step2(self):
        for s5 in ("已部署", "不部署（暫緩）", "不適用：暫緩", "已部署 abc1234 2026-09-14", "已部署 abc1234 2026-09-14 12:00"):
            self.assertTrue(check(table(row(s5=s5)))[0], s5)
        self.assertTrue(any("計畫是 不適用：工具" in x for x in check(table(row(s2="deploymentPlan=不適用：工具")))[0]))
        self.assertTrue(any("計畫是 要上線" in x for x in check(table(row(s5="不適用：工具", s6="precommit=1 綠；殘留=無")))[0]))
        self.assertTrue(any("沒有「受阻」" in x for x in check(table(row(s2="deploymentPlan=不適用：文件", s5="受阻：G0", s6="—")))[0]))
        self.assertTrue(any("deploymentPlan" in x for x in check(table(row(s2="本表")))[0]), "第 2 格沒定部署時機")

    # ---- deny：第 6 格 ----
    def test_step6_values_are_validated_not_just_keys(self):
        self.assertTrue(any("第 6 格" in x for x in check(table(row(s6="—")))[0]))
        self.assertTrue(any("缺鍵" in x for x in check(table(row(s6="綠")))[0]))
        for bad in ("precommit=綠", "突變=未跑", "時間=2026-09-14"):
            k = bad.split("=")[0]
            s6 = "；".join(p if not p.startswith(k + "=") else bad for p in GOOD6.split("；"))
            self.assertTrue(any("不是規定格式" in x for x in check(table(row(s6=s6)))[0]), bad)
        self.assertTrue(any("不同" in x for x in check(table(row(s6=GOOD6.replace("abc1234", "fff0000"))))[0]))
        self.assertTrue(any("缺鍵" in x for x in check(table(row(s6=GOOD6.replace("；receipt=runtime-backup-x", ""))))[0]), "已部署列 receipt 必填")
        v, n = check(table(row(s6=GOOD6.replace("突變=3/3", "突變=未記") + "；legacy=2026-09-12 沒記突變")))
        self.assertEqual([], v, "legacy 列免驗值")
        self.assertTrue(any("legacy" in x for x in n))

    # ---- deny：結構 ----
    def test_skipped_steps_bad_commit_cells_decoys_and_comments_are_rejected(self):
        self.assertTrue(any("跳步" in x for x in check(table("| X | a | — | 1234567 | — | — | — |"))[0]))
        self.assertTrue(any("不是提交雜湊" in x for x in check(table(row(s3="施工中", s4="—", s5="—", s6="—")))[0]))
        with self.assertRaises(AssertionError):
            check(table(row(), header="| 刀 | 1 | 2 | 3 | 4 | 5 | 6 |"))
        with self.assertRaises(AssertionError):
            check(H + "\n" + table(row()))
        with self.assertRaises(AssertionError):
            check(table(row(), sep="|---|---|"))
        # HTML 註解裡藏一張合格表、人看到的是壞表：剝掉註解後讀到的是壞表
        hidden = f"<!--\n{HDR}\n{SEP}\n{row()}\n-->\n"
        v, _ = check(table(row(s4="退修 r1"), prefix=hidden))
        self.assertTrue(v, "註解裡的合格表不能替人看到的壞表背書")
        # 連續才算同一張表：隔了一行的列不讀
        v, _ = check(table(row()) + "\n" + row(name="Z", s4="退修 r1"), ids=["X", "Z"])
        self.assertTrue(any("「Z」在表裡出現 0 次" in x for x in v), v)

    def test_every_knife_in_the_manifest_list_appears_exactly_once(self):
        v, _ = check(table(row(), row(name="X", s4="—", s5="—", s6="—")), ids=["X", "Y"])
        self.assertTrue(any("出現 2 次" in x for x in v), v)
        self.assertTrue(any("「Y」在表裡出現 0 次" in x for x in v), "刪掉一列也要紅")
        self.assertTrue(any("不在 manifest 的刀號清單" in x for x in check(table(row(name="Q")), ids=["X"])[0]))

    def test_fake_commits_and_non_ancestors_are_caught_by_git(self):
        v, _ = kl.check(table(row(s3="deadbee", s5="已部署 deadbee 2026-09-14 12:00+08:00", s6=GOOD6.replace("abc1234", "deadbee"))))
        self.assertTrue(any("不在 git 裡" in x for x in v), v)
        head = kl._git(ROOT, "rev-parse", "--short=7", "HEAD").stdout.strip()
        root = kl._git(ROOT, "rev-list", "--max-parents=0", "--abbrev-commit", "--abbrev=7", "HEAD").stdout.split()[0]
        v, _ = kl.check(table(row(s3=head, s5=f"已部署 {root} 2026-09-14 12:00+08:00", s6=GOOD6.replace("abc1234", root))))
        self.assertTrue(any("不是部署 revision" in x for x in v), v)


class PreDeployCheck(unittest.TestCase):
    """部署工具在 --apply 前問的那一題：這把刀現在能不能上。用自己的暫存 git repo（真 git：HEAD 收據、祖先、blob）。"""

    RECEIPT = "devloop/reviews/x-r1.md"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.ledger, self.manifest = self.root / "ledger.md", self.root / "m.json"
        kl._git(self.root, "init", "-q"); kl._git(self.root, "config", "user.email", "t@example.com"); kl._git(self.root, "config", "user.name", "t")
        (self.root / "app").mkdir(); (self.root / "devloop/reviews").mkdir(parents=True)
        (self.root / "app/x.py").write_text("v1\n", encoding="utf-8")
        kl._git(self.root, "add", "-A"); kl._git(self.root, "commit", "-q", "-m", "v1")
        self.parent = kl._git(self.root, "rev-parse", "--short=7", "HEAD").stdout.strip()
        (self.root / "app/x.py").write_text("v2\n", encoding="utf-8")
        (self.root / self.RECEIPT).write_text("# 收據 — X（r1）\n\n總評：通過\n", encoding="utf-8")   # 已提交的通過收據
        kl._git(self.root, "add", "-A"); kl._git(self.root, "commit", "-q", "-m", "v2")
        self.head = kl._git(self.root, "rev-parse", "--short=7", "HEAD").stdout.strip()

    def tearDown(self):
        self._tmp.cleanup()

    def _set(self, *rows: str, ids=("X",)):
        self.ledger.write_text(table(*rows), encoding="utf-8")
        self.manifest.write_text('{"ledger": {"knives": %s}}' % list(ids).__repr__().replace("'", '"'), encoding="utf-8")

    def _check(self, knife="X", rev=None, commits=None, paths=None):
        return kl.predeploy_check(knife, rev or self.head, commits or [self.head], paths=paths,
                                  ledger=self.ledger, manifest=self.manifest, root=self.root)

    def _touched_by_head(self) -> str:
        return "app/x.py"

    def _row(self, **kw):
        kw.setdefault("s1", f"a；{self.RECEIPT}")       # 第 1 格指到已提交的通過收據
        return row(**kw)

    def test_a_reviewed_planned_knife_deploying_exactly_the_registered_content_may_deploy(self):
        self._set(self._row(s3=self.head, s5="—", s6="—"))
        self.assertEqual([], self._check(paths=[self._touched_by_head()]))

    def test_a_pass_verdict_without_a_committed_passing_receipt_is_refused(self):
        """Codex E-12 r2 Critical：第 4 格寫「通過 r1」誰都能寫；要有已提交、寫著本刀、恰好一個總評、逐字通過的收據。"""
        self._set(row(s3=self.head, s5="—", s6="—"))                                   # 第 1 格沒有收據
        self.assertTrue(any("找不到已提交" in p for p in self._check()))
        untracked = "devloop/reviews/x-r2.md"
        (self.root / untracked).write_text("# X\n總評：通過\n", encoding="utf-8")        # 工作樹有、沒提交
        self._set(row(s1=untracked, s3=self.head, s5="—", s6="—"))
        self.assertTrue(any("未提交" in p for p in self._check()), "沒提交的收據不算")
        # 已提交的收據被原地追加第二個總評（並提交）→ 不算
        (self.root / self.RECEIPT).write_text("# 收據 — X（r1）\n\n總評：退修\n總評：通過\n", encoding="utf-8")
        kl._git(self.root, "add", "-A"); kl._git(self.root, "commit", "-q", "-m", "append")
        head2 = kl._git(self.root, "rev-parse", "--short=7", "HEAD").stdout.strip()
        self._set(self._row(s3=f"{self.head},{head2}", s5="—", s6="—"))
        self.assertTrue(any("恰好 1 個" in p for p in self._check(rev=head2, commits=[self.head, head2])))
        # 工作樹改回一個通過，但 HEAD 還是兩個 → 仍不算（讀的是 HEAD）
        (self.root / self.RECEIPT).write_text("# 收據 — X（r1）\n\n總評：通過\n", encoding="utf-8")
        self.assertTrue(any("恰好 1 個" in p for p in self._check(rev=head2, commits=[self.head, head2])), "工作樹改了沒用，讀 HEAD")

    def test_receipt_passes_reads_head_and_demands_exact_verdicts(self):
        ok, why = kl.receipt_passes(self.RECEIPT, "X", self.root)
        self.assertTrue(ok, why)
        self.assertFalse(kl.receipt_passes(self.RECEIPT, "Y", self.root)[0], "寫的是別把刀")
        (self.root / self.RECEIPT).write_text("# X\n總評：通過（附阻斷殘留）\n", encoding="utf-8")
        kl._git(self.root, "add", "-A"); kl._git(self.root, "commit", "-q", "-m", "v3")
        self.assertFalse(kl.receipt_passes(self.RECEIPT, "X", self.root)[0], "不是逐字的兩種通過")

    def test_everything_else_is_refused(self):
        self._set(row(s3=self.head, s5="—", s6="—"))
        self.assertTrue(any("不在追蹤表" in p for p in self._check(knife="Nope")))
        self._set(row(s3=self.head, s4="退修 r2", s5="—", s6="—"))
        self.assertTrue(any("不是可部署" in p for p in self._check()))
        self._set(row(s2="deploymentPlan=不適用：文件", s3=self.head, s5="—", s6="—"))
        self.assertTrue(any("不是「要上線」" in p for p in self._check()))
        self._set(row(s3=self.head, s5=f"已部署 {self.head} 2026-09-14 12:00+08:00", s6=GOOD6.replace("abc1234", self.head)))
        self.assertTrue(any("不重複部署" in p for p in self._check()))
        self._set(row(s3=self.parent, s5="—", s6="—"))
        self.assertTrue(any("不在第 3 格" in p for p in self._check(commits=[self.head])), "要部署的 commit 沒登記")
        self._set(row(s3=self.head, s5="—", s6="—"))
        self.assertTrue(any("不是 --rev" in p for p in self._check(rev=self.parent, commits=[self.head])), "非祖先")
        self._set(row(s3="1234567", s5="—", s6="—"))
        problems = self._check(commits=["1234567"])
        self.assertTrue(any("解析不到" in p or "不在 git 裡" in p for p in problems), ("不存在的短雜湊 fail-closed（全表檢查先擋）", problems))

    def test_an_unregistered_descendant_that_touched_the_same_file_is_refused(self):
        """Codex r3 Critical：只驗祖先擋不住「A 登記、B 未登記但改同檔、以 --commits A --rev B 部署 B 的內容」。"""
        path = self._touched_by_head()
        self._set(self._row(s3=self.parent, s5="—", s6="—"))
        problems = self._check(rev=self.head, commits=[self.parent], paths=[path])
        self.assertTrue(any("不等於任何已登記 commit" in p for p in problems), problems)
        self.assertEqual([], self._check(rev=self.head, commits=[self.parent], paths=["docs/does-not-exist.md"]),
                         "rev 上不存在的檔不部署也不擋")

    def test_override_d_needs_wilsons_fixed_sentence_a_timestamp_and_seven_days(self):
        """團隊 2026-09-14「override 用 D」：部署前的 override 收據要有固定句型、團隊 訊息時間戳、7 天內；legacy 收據永不放行。"""
        import datetime
        rel = "devloop/decisions/ok.md"
        (self.root / "devloop/decisions").mkdir(parents=True)
        s4 = f"有條件 r2（治理鏈）；團隊 override：overrideReceipt={rel}"
        self._set(row(s3=self.head, s4=s4, s5="—", s6="—"))
        good = (f"# 收據\n- 刀：X\n- revision {self.head}\n\noverride ok X {self.head} 2026-09-14\nwilson_message_at=2026-09-14T15:00:00+08:00\n")
        (self.root / rel).write_text(good, encoding="utf-8")
        ok_today = datetime.date(2026, 9, 20)
        rows = {r.name: r for r in kl.parse_rows(self.ledger.read_text(encoding="utf-8"))}
        self.assertEqual([], kl.override_receipt(rows["X"], self.root, strict=True, today=ok_today)[1], "7 天內、句型與時間戳齊全 → 放行")
        self.assertTrue(any("已過期" in p for p in kl.override_receipt(rows["X"], self.root, strict=True, today=datetime.date(2026, 9, 22))[1]))
        for body, why in ((good.replace("override ok X", "override ok Y"), "句型刀名不是這一列"),
                          (good.replace("\nwilson_message_at=2026-09-14T15:00:00+08:00", ""), "沒有時間戳"),
                          ("# 收據\n- 刀：X\n- revision " + self.head + "\n團隊 說照舊部署\n", "沒有固定句型"),
                          (good + "legacy=原話非固定句型\n", "legacy 收據不放行"),
                          (good.replace(f"override ok X {self.head}", f"override ok X {self.parent}"), "句型裡的 rev 是舊的（Codex：舊 rev 的 override 套到新 rev）"),
                          (good.replace("2026-09-14\n", "2099-01-01\n"), "授權日期在未來"),
                          (good.replace("wilson_message_at=2026-09-14T15:00:00+08:00", "wilson_message_at=2026-09-13T15:00:00+08:00"), "時間戳日期與授權日期不同"),
                          (good.replace("wilson_message_at=2026-09-14T15:00:00+08:00", "wilson_message_at=2026-13-99T99:99:00+08:00"), "時間戳不合法")):
            (self.root / rel).write_text(body, encoding="utf-8")
            problems = kl.override_receipt(rows["X"], self.root, strict=True, today=ok_today, rev=self.head)[1]
            self.assertTrue(problems, why)
        (self.root / rel).write_text(good, encoding="utf-8")
        self.assertTrue(kl.override_receipt(rows["X"], self.root, strict=True, today=ok_today, rev=self.parent)[1],
                        "收據給的是 HEAD 的 override，卻要部署 parent → 擋")
        # 同一天、但時間戳晚於「現在」也不行（Codex r2：比到秒）
        tz = datetime.timezone(datetime.timedelta(hours=8))
        morning = datetime.datetime(2026, 9, 14, 10, 0, tzinfo=tz)
        late = good.replace("wilson_message_at=2026-09-14T15:00:00+08:00", "wilson_message_at=2026-09-14T23:59:00+08:00")
        (self.root / rel).write_text(late, encoding="utf-8")
        problems = kl.override_receipt(rows["X"], self.root, strict=True, today=datetime.date(2026, 9, 14), rev=self.head, now=morning)[1]
        self.assertTrue(any("晚於現在" in p for p in problems), problems)
        (self.root / rel).write_text(good, encoding="utf-8")
        self.assertEqual([], kl.override_receipt(rows["X"], self.root, strict=True, today=datetime.date(2026, 9, 14), rev=self.head,
                                                 now=datetime.datetime(2026, 9, 14, 15, 0, 1, tzinfo=tz))[1], "時間戳早於現在一秒 → 放行")
        # 整張表的檢查（非 strict）對 legacy 收據仍放行：歷史列不因制度換代翻紅
        self.assertEqual([], kl.override_receipt(rows["X"], self.root, strict=False)[1])

    def test_the_whole_table_is_checked_first_and_duplicate_rows_never_win(self):
        """Codex r3 Major：--no-verify 之後同名兩列不能取後者；別把刀的違規也要擋。"""
        self._set(row(s3=self.head, s4="退修 r1", s5="—", s6="—"), row(s3=self.head, s5="—", s6="—"))
        self.assertTrue(any("出現 2 次" in p for p in self._check()))
        self._set(row(s3=self.head, s5="—", s6="—"), row(name="Y", s1="a", s2="deploymentPlan=要上線", s3="施工中", s4="—", s5="—", s6="—"), ids=("X", "Y"))
        self.assertTrue(any("先修表再部署" in p for p in self._check()))


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main(verbosity=2)
