# -*- coding: utf-8 -*-
"""陳舊 presence 清理的行為測試。

刻意不碰真實資料庫：用一個會如實模擬 SQL 條件的假連線，
這樣「預設不寫入」這件事才能真的被證明，而不是靠人自己記得。
"""
import asyncio
import json
import shutil
import subprocess
import unittest
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from app.service_hours import PRESENCE_TTL_SECONDS, TAIPEI
from scripts import cleanup_stale_presence as cp


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 9, 1, 14, 0, tzinfo=TAIPEI)


def make_row(status="online", seconds_ago=3600, tenant_id=1, name="客服 A"):
    return {
        "session_id": uuid.uuid4(),
        "tenant_id": tenant_id,
        "display_name": name,
        "status": status,
        "last_seen_at": NOW - timedelta(seconds=seconds_ago),
    }


class FakeConn:
    """如實模擬 UPDATE_SQL 的每一條 WHERE 條件，包含防搶跑的心跳比對。"""

    def __init__(self, rows, force_zero=False):
        self.rows = [dict(r) for r in rows]
        self.executed = []
        self._force_zero = force_zero

    async def fetch(self, sql, *args):
        return [dict(r) for r in self.rows]

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        if self._force_zero:
            return "UPDATE 0"
        session_id, tenant_id, cutoff = args
        for row in self.rows:
            if (row["session_id"] == session_id and row["tenant_id"] == tenant_id
                    and row["status"] in cp.LIVE_STATUSES
                    and row["last_seen_at"] < cutoff):
                row["status"] = "offline"
                return "UPDATE 1"
        return "UPDATE 0"


class SelectStaleTests(unittest.TestCase):
    def test_expired_online_is_stale(self):
        rows = [make_row("online", seconds_ago=PRESENCE_TTL_SECONDS + 1)]
        self.assertEqual(len(cp.select_stale(rows, NOW)), 1)

    def test_expired_busy_is_stale(self):
        rows = [make_row("busy", seconds_ago=86400)]
        self.assertEqual(len(cp.select_stale(rows, NOW)), 1)

    def test_fresh_heartbeat_is_not_stale(self):
        rows = [make_row("online", seconds_ago=5)]
        self.assertEqual(cp.select_stale(rows, NOW), [])

    def test_already_offline_is_left_alone(self):
        # 已經是 offline 的沒有東西要修，不該被算進待清單裡製造假工作量。
        rows = [make_row("offline", seconds_ago=999999)]
        self.assertEqual(cp.select_stale(rows, NOW), [])

    def test_exactly_at_ttl_is_not_yet_stale(self):
        rows = [make_row("online", seconds_ago=PRESENCE_TTL_SECONDS)]
        self.assertEqual(cp.select_stale(rows, NOW), [])

    def test_threshold_comes_from_service_hours(self):
        # 顧客端與清理端必須用同一條線；這裡把門檻拉大就不該再有人被判離線。
        rows = [make_row("online", seconds_ago=PRESENCE_TTL_SECONDS + 1)]
        self.assertEqual(cp.select_stale(rows, NOW, ttl_seconds=86400), [])

    def test_mixed_rows_only_pick_the_stale_ones(self):
        rows = [make_row("online", seconds_ago=3600),
                make_row("online", seconds_ago=1),
                make_row("busy", seconds_ago=7200),
                make_row("offline", seconds_ago=3600)]
        self.assertEqual(len(cp.select_stale(rows, NOW)), 2)


class DryRunTests(unittest.TestCase):
    """驗收條件：不加參數絕對不會寫入。"""

    def test_dry_run_issues_no_write_at_all(self):
        conn = FakeConn([make_row("online", seconds_ago=3600),
                         make_row("busy", seconds_ago=7200)])
        report, stale = asyncio.run(cp.run(conn, now=NOW, apply=False))
        self.assertEqual(conn.executed, [])
        self.assertEqual(report["stale_before"], 2)
        self.assertEqual(report["updated"], 0)
        self.assertEqual(report["stale_after"], 2)
        self.assertFalse(report["applied"])
        self.assertEqual(len(stale), 2)

    def test_dry_run_leaves_every_status_untouched(self):
        conn = FakeConn([make_row("online", seconds_ago=3600)])
        asyncio.run(cp.run(conn, now=NOW, apply=False))
        self.assertEqual([r["status"] for r in conn.rows], ["online"])

    def test_dry_run_text_says_nothing_was_changed(self):
        conn = FakeConn([make_row("online", seconds_ago=3600)])
        report, stale = asyncio.run(cp.run(conn, now=NOW, apply=False))
        text = cp.render_text(report, NOW, stale)
        self.assertIn("試跑", text)
        self.assertIn("--apply", text)


class ApplyTests(unittest.TestCase):
    """驗收條件：--apply 的行為要有測試覆蓋。"""

    def test_apply_marks_stale_rows_offline(self):
        conn = FakeConn([make_row("online", seconds_ago=3600),
                         make_row("busy", seconds_ago=7200)])
        report, _ = asyncio.run(cp.run(conn, now=NOW, apply=True))
        self.assertEqual(len(conn.executed), 2)
        self.assertEqual(report["updated"], 2)
        self.assertEqual(report["stale_after"], 0)
        self.assertEqual(sorted(r["status"] for r in conn.rows), ["offline", "offline"])

    def test_apply_does_not_touch_fresh_or_offline_rows(self):
        fresh = make_row("online", seconds_ago=1)
        conn = FakeConn([fresh, make_row("offline", seconds_ago=99999),
                         make_row("online", seconds_ago=3600)])
        report, _ = asyncio.run(cp.run(conn, now=NOW, apply=True))
        self.assertEqual(len(conn.executed), 1)
        self.assertEqual(report["updated"], 1)
        still_online = [r for r in conn.rows if r["status"] == "online"]
        self.assertEqual([r["session_id"] for r in still_online], [fresh["session_id"]])

    def test_apply_with_nothing_stale_writes_nothing(self):
        conn = FakeConn([make_row("online", seconds_ago=1)])
        report, _ = asyncio.run(cp.run(conn, now=NOW, apply=True))
        self.assertEqual(conn.executed, [])
        self.assertEqual(report["updated"], 0)

    def test_apply_never_deletes_a_record(self):
        # 歷史要留：清理前後筆數必須一模一樣。
        conn = FakeConn([make_row("online", seconds_ago=3600) for _ in range(3)])
        report, _ = asyncio.run(cp.run(conn, now=NOW, apply=True))
        self.assertEqual(report["total_before"], report["total_after"])
        self.assertEqual(report["total_after"], 3)
        self.assertNotIn("DELETE", cp.UPDATE_SQL.upper())

    def test_apply_counts_only_rows_the_database_really_changed(self):
        # 有人在 SELECT 與 UPDATE 之間重新上線時，回報數字必須是 0，不能自己腦補。
        conn = FakeConn([make_row("online", seconds_ago=3600)], force_zero=True)
        report, _ = asyncio.run(cp.run(conn, now=NOW, apply=True))
        self.assertEqual(len(conn.executed), 1)
        self.assertEqual(report["updated"], 0)

    def test_update_sql_rechecks_status_and_heartbeat(self):
        sql = " ".join(cp.UPDATE_SQL.split())
        self.assertIn("SET status = 'offline'", sql)
        self.assertIn("status IN ('online', 'busy')", sql)
        self.assertIn("last_seen_at < $3", sql)
        self.assertNotIn("last_seen_at =", sql)   # last_seen_at 是證據，不准被蓋掉

    def test_affected_parses_asyncpg_tag(self):
        self.assertEqual(cp._affected("UPDATE 1"), 1)
        self.assertEqual(cp._affected("UPDATE 0"), 0)
        self.assertEqual(cp._affected(None), 0)


class ReportTests(unittest.TestCase):
    def test_report_is_json_serialisable_for_scheduling(self):
        conn = FakeConn([make_row("online", seconds_ago=3600)])
        report, _ = asyncio.run(cp.run(conn, now=NOW, apply=False))
        payload = json.loads(json.dumps(report, ensure_ascii=False))
        self.assertEqual(payload["ttl_seconds"], PRESENCE_TTL_SECONDS)
        self.assertEqual(len(payload["rows"]), 1)

    def test_text_shows_counts_before_and_after(self):
        conn = FakeConn([make_row("online", seconds_ago=3600)])
        report, stale = asyncio.run(cp.run(conn, now=NOW, apply=True))
        text = cp.render_text(report, NOW, stale)
        self.assertIn("清理前", text)
        self.assertIn("清理後", text)
        self.assertIn("一筆都沒有刪", text)


@unittest.skipUnless(shutil.which("powershell") or shutil.which("powershell.exe"),
                     "沒有 Windows PowerShell，排程安裝腳本的行為測試不適用")
class InstallScheduleDryRunTests(unittest.TestCase):
    """排程安裝腳本：試跑必須說清楚要建立什麼，而且不能真的動到機器。"""

    TASK_NAME = "UT-CSBot-Daily-Health-Check-SelfTest"

    def _run(self, *extra):
        script = ROOT / "scripts" / "install_health_schedule.ps1"
        return subprocess.run(
            [shutil.which("powershell") or "powershell", "-NoProfile",
             "-ExecutionPolicy", "Bypass", "-File", str(script),
             "-TaskName", self.TASK_NAME, *extra],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, cwd=str(ROOT))

    def _plan(self, stdout):
        line = next(l for l in stdout.splitlines() if l.startswith("plan {"))
        return json.loads(line[len("plan "):])

    def test_dry_run_explains_the_plan_and_creates_nothing(self):
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = self._plan(result.stdout)
        self.assertFalse(plan["apply"])
        self.assertEqual(plan["task_name"], self.TASK_NAME)
        self.assertIn("daily_health_check.py", plan["argument"])
        self.assertIn("--json", plan["argument"])
        self.assertGreaterEqual(plan["retention_days"], 1)

        # 真的沒有建立工作：查得到就是這支腳本在試跑模式下寫入了機器狀態。
        query = subprocess.run(
            [shutil.which("powershell") or "powershell", "-NoProfile", "-Command",
             f"if (Get-ScheduledTask -TaskName '{self.TASK_NAME}' "
             "-ErrorAction SilentlyContinue) { 'EXISTS' } else { 'ABSENT' }"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60)
        self.assertIn("ABSENT", query.stdout)

    def test_missing_dependency_fails_closed(self):
        result = self._run("-ProjectRoot", "D:\\no-such-project-for-tests")
        self.assertNotEqual(result.returncode, 0)

    def test_bad_time_fails_closed(self):
        result = self._run("-At", "25:99")
        self.assertNotEqual(result.returncode, 0)

    def test_mail_alert_is_off_unless_requested(self):
        self.assertNotIn("send-mail.py", self._plan(self._run().stdout)["argument"])


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
