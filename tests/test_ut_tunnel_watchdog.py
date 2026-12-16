import json
import pathlib
import shutil
import subprocess
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ut-tunnel-watchdog.ps1"
FILTER = ROOT / "scripts" / "ut-tunnel-process-filter.ps1"
PROBE = ROOT / "tests" / "ut_tunnel_process_filter_probe.ps1"
DRYRUN_WRAPPER = ROOT / "scripts" / "verify_ut_tunnel_watchdog_dryrun.py"


def _powershell():
    for candidate in (
        shutil.which("powershell"),
        shutil.which("powershell.exe"),
        "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
        "C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
    ):
        if candidate:
            return str(candidate)
    return "powershell"


def _windows_path(path):
    raw = str(path)
    if raw.startswith("/mnt/"):
        result = subprocess.run(["wslpath", "-w", raw], capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            return result.stdout.strip()
    return raw


class UTTunnelWatchdogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SCRIPT.read_text(encoding="utf-8")
        cls.filter_source = FILTER.read_text(encoding="utf-8")

    def test_uses_d_drive_cloudflared_and_task(self):
        self.assertIn("D:\\cs-bot\\bin\\cloudflared-latest-windows-amd64.exe", self.source)
        self.assertIn("UT-CSBot-Cloudflared-HTTP2", self.source)
        self.assertIn("cloudflared-latest-windows-amd64.exe", self.source)

    def test_public_probes_cover_health_widget_and_tunnel(self):
        self.assertIn("https://demo.example.com", self.source)
        self.assertIn("/health", self.source)
        self.assertIn("/widget?tenant=uttec", self.source)
        self.assertIn('MustContain = "<html"', self.source)
        self.assertIn("/health/tunnel", self.source)
        self.assertIn('MustContain = "hit"', self.source)
        self.assertIn("$Probe.MustContain", self.source)
        self.assertIn("[pscustomobject]", self.source)

    def test_the_probe_does_not_create_conversations(self):
        """健康探針不可以打對話端點。

        2026-09-01 實測：原本每分鐘打 /api/chat/quick 送「選單」，
        七天累積 9,343 筆假對話、佔全部對話的 78.7%，
        害所有營運統計失真，而且每次都花一次 AI 呼叫。
        """
        self.assertNotIn("/api/chat/quick", self.source,
                         "監控若打對話端點，統計會再次被污染")
        self.assertNotIn("%E9%81%B8%E5%96%AE", self.source,
                         "那是送給對話端點的「選單」訊息，不該還留著")
        self.assertIn("9,343", self.source,
                      "要留下原因，否則下一個人會覺得打對話端點比較真實而改回去")

    def test_avoids_single_quote_parser_fragility(self):
        self.assertNotIn("'", self.source)
        self.assertNotIn("'", self.filter_source)

    def test_script_avoids_non_ascii_literals_for_windows_powershell(self):
        self.source.encode("ascii")
        self.filter_source.encode("ascii")

    def test_restart_is_thresholded_and_dry_run_safe(self):
        self.assertIn("[switch]$DryRun", self.source)
        self.assertIn("$FailureThreshold", self.source)
        self.assertIn("consecutive_unhealthy", self.source)
        self.assertIn("restart_requested", self.source)
        self.assertIn("if ($DryRun)", self.source)
        self.assertTrue(DRYRUN_WRAPPER.exists())

    def test_scope_does_not_restart_app_or_touch_data(self):
        forbidden = [
            "restart_port8000",
            "uvicorn",
            "DATABASE_URL",
            "DROP" + " TABLE",
            "DELETE FROM",
            "TRUNCATE",
            "LINE_CHANNEL",
            "LLM_API_KEY",
            "DEEPSEEK",
            "cloudflared tunnel token",
        ]
        upper_source = self.source.upper()
        for token in forbidden:
            self.assertNotIn(token.upper(), upper_source, token)

    def test_restart_uses_scheduled_task_and_ownership_policy_only(self):
        self.assertIn("Stop-ScheduledTask -TaskName $TaskName", self.source)
        self.assertIn("Start-ScheduledTask -TaskName $TaskName", self.source)
        self.assertIn("ut-tunnel-process-filter.ps1", self.source)
        self.assertIn("Get-UtTunnelProcessView", self.source)
        # Kills are driven by the ownership policy, never by a raw path comparison.
        self.assertIn("foreach ($proc in @($view.kill_targets))", self.source)
        self.assertNotIn("$LegacyExe", self.source)

    def test_legacy_cross_project_service_is_opt_in_only(self):
        # 2026-08-28: the Cloudflared service carries the changqing-sales config,
        # so UT must not disable another project service on every restart round.
        self.assertIn("[switch]$ManageLegacyService", self.source)
        self.assertIn("if ($ManageLegacyService) {", self.source)
        self.assertIn("legacy_service_untouched", self.source)
        service_actions = self.source.count("Set-Service -Name $LegacyService -StartupType Disabled")
        self.assertEqual(service_actions, 1, "service disable must exist only inside the opt-in branch")
        gate_index = self.source.index("if ($ManageLegacyService) {")
        self.assertGreater(
            self.source.index("Set-Service -Name $LegacyService -StartupType Disabled"),
            gate_index,
            "service disable must sit behind the opt-in gate",
        )

    def test_ownership_policy_matches_command_line_and_guards_flagship60b(self):
        self.assertIn("ut-csbot-config", self.filter_source)
        self.assertIn("run ut-csbot", self.filter_source)
        self.assertIn("D:\\flagship-60b\\bin\\cloudflared-60b.exe", self.filter_source)
        self.assertIn("flagship60b", self.filter_source)
        self.assertIn("Test-UtTunnelNeverKill", self.filter_source)

    def _run_probe(self):
        result = subprocess.run(
            [
                _powershell(),
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                _windows_path(PROBE),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_dry_run_foreign_cloudflared_is_never_a_kill_target(self):
        # Regression for the 2026-08-28 friendly-fire incident: a cloudflared
        # process on another path whose command line has no ut-csbot marker must
        # not be counted as legacy, must not flip process_mismatch, and must not
        # enter the Restart-Tunnel kill branch.
        report = self._run_probe()

        foreign_only = report["foreign_only"]
        self.assertEqual(foreign_only["legacy_count"], 0)
        self.assertEqual(foreign_only["kill_pids"], [])
        self.assertTrue(foreign_only["healthy"])
        self.assertIsNone(foreign_only["restart_reason"])
        self.assertEqual(foreign_only["foreign_count"], 2)
        self.assertEqual(foreign_only["guarded_count"], 1)

        # The kill branch still works for a genuine UT stray, and only for it.
        with_stray = report["with_ut_stray"]
        self.assertEqual(with_stray["legacy_count"], 1)
        self.assertEqual(with_stray["kill_pids"], [1004])
        self.assertFalse(with_stray["healthy"])
        self.assertEqual(with_stray["restart_reason"], "process_mismatch")

        # Even when the UT tunnel is missing and a restart is required, no
        # foreign or guarded process is stopped.
        ut_missing = report["ut_missing"]
        self.assertEqual(ut_missing["expected_count"], 0)
        self.assertFalse(ut_missing["healthy"])
        self.assertEqual(ut_missing["kill_pids"], [])


class TunnelProbeEndpointTests(unittest.TestCase):
    """監控改打的那個新端點：證明應用活著，但不留下垃圾資料。"""

    @staticmethod
    def _request(tenant_count):
        from types import SimpleNamespace
        tenants = SimpleNamespace(all=lambda: [object()] * tenant_count)
        return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(tenants=tenants)))

    def _call(self, tenant_count):
        import asyncio
        from app.main import tunnel_health
        return asyncio.run(tunnel_health(self._request(tenant_count)))

    def test_reports_healthy_once_brands_are_loaded(self):
        # 品牌註冊表載入完成＝startup 真的跑完了，這正是監控要確認的事。
        result = self._call(4)
        self.assertTrue(result["hit"])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["tenants_loaded"], 4)

    def test_reports_starting_before_brands_load(self):
        result = self._call(0)
        self.assertFalse(result["hit"])
        self.assertEqual(result["status"], "starting")

    def test_survives_a_request_without_tenant_state(self):
        # 監控自己壞掉是最糟的失敗模式，所以異常狀態也不能炸。
        import asyncio
        from types import SimpleNamespace
        from app.main import tunnel_health
        bare = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
        self.assertFalse(asyncio.run(tunnel_health(bare))["hit"])

    def test_keeps_the_word_the_watchdog_looks_for(self):
        # 監控只檢查回應含 "hit"；換端點不能順手改掉那個約定。
        self.assertIn("hit", self._call(1))

    def test_the_probe_touches_neither_the_database_nor_a_model(self):
        source = (pathlib.Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(encoding="utf-8")
        start = source.index("async def tunnel_health")
        # 切到下一個路由為止，不要吃進後面別的函式。
        body = source[start:source.index("@app.get", start + 10)]
        for forbidden in ("pool", "store", "acquire", "embed"):
            self.assertNotIn(forbidden, body,
                             f"探針不該碰 {forbidden}——那正是它要避免的成本")


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
