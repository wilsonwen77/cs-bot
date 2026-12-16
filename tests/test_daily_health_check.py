# -*- coding: utf-8 -*-
"""每日健康檢查的判定邏輯測試。

刻意不碰真實資料庫：所有情境都用假數字餵給純判定函式，
這樣測試在任何機器上結果都一樣，也才能測到「資料庫掛掉」這種情境。

唯一的例外是 CustomerShapeSqlDbTests：顧客形狀的過濾寫在 SQL 裡，假數字驗不出 SQL 對不對，
所以它把 QUERIES["traffic"] 原樣交給測試庫（*_test，經 db_guard）裡用完即丟的隔離 schema 跑。
"""
import base64
import hashlib
import hmac
import json
import pathlib
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # 直接執行時也找得到 db_isolated_schema

import db_isolated_schema  # noqa: E402
from app.service_hours import TAIPEI  # noqa: E402
from scripts import daily_health_check as hc  # noqa: E402


# 週二 14:00（人工服務時段內）與週日 14:00（時段外）
WORKDAY_NOON = datetime(2026, 9, 1, 14, 0, tzinfo=TAIPEI)
WEEKEND_NOON = datetime(2026, 8, 30, 14, 0, tzinfo=TAIPEI)
WORKDAY_MORNING = datetime(2026, 9, 1, 8, 0, tzinfo=TAIPEI)
# 排程真正跑的時點：週五 08:30（2026-09-18 是週五）
FRIDAY_0830 = datetime(2026, 9, 18, 8, 30, tzinfo=TAIPEI)
MONDAY_0830 = datetime(2026, 9, 14, 8, 30, tzinfo=TAIPEI)


def _healthy_db(now=WORKDAY_NOON):
    return {
        "connected": True,
        "handoffs": {"total": 10, "open_count": 1, "claimed": 9, "oldest_open_hours": 2.0},
        "presence": {"total": 2, "online": 2, "busy": 0, "stale": 0},
        "traffic": {"conversations_today": 30, "customer_messages_today": 90,
                    "all_messages_today": 90,
                    "last_customer_at": now - timedelta(minutes=30),
                    "customer_messages_baseline": 900, "all_messages_baseline": 900},
        "provider": {"total": 100, "failed": 0, "stuck_pending": 0},
        "gap_metric": {"raw": 474, "focus": 153, "noise": 321, "leak": 0},
        "member_core": {"members_total": 17, "events_24h": 5},
        "member_core_writable": True,
        "llm_errors": {"count_24h": 0},
        "jobs": {"active": 0, "blocked": 0, "stalled": 0, "failed_24h": 0},
    }


class ServiceCheckTests(unittest.TestCase):
    def test_200_is_healthy(self):
        check = hc.judge_service("s", "服務", "http://x/health", True, 200, None)
        self.assertEqual(check.status, hc.OK)

    def test_non_200_is_critical(self):
        check = hc.judge_service("s", "服務", "http://x/health", True, 503, None)
        self.assertEqual(check.status, hc.CRIT)
        self.assertIn("503", check.detail)

    def test_unreachable_is_critical_and_says_customers_are_affected(self):
        check = hc.judge_service("s", "服務", "http://x/health", False, None, "timeout")
        self.assertEqual(check.status, hc.CRIT)
        self.assertIn("顧客", check.detail)


class BacklogTests(unittest.TestCase):
    def test_no_open_ticket_is_ok(self):
        self.assertEqual(hc.judge_backlog(0, 0.0).status, hc.OK)

    def test_small_and_fresh_backlog_is_ok(self):
        self.assertEqual(hc.judge_backlog(2, 3.0).status, hc.OK)

    def test_over_a_day_old_is_warning(self):
        self.assertEqual(hc.judge_backlog(2, hc.BACKLOG_WARN_HOURS).status, hc.WARN)

    def test_many_open_tickets_is_warning_even_when_fresh(self):
        self.assertEqual(hc.judge_backlog(hc.BACKLOG_WARN_COUNT, 1.0).status, hc.WARN)

    def test_over_three_days_old_is_critical(self):
        check = hc.judge_backlog(44, 607.0)
        self.assertEqual(check.status, hc.CRIT)
        self.assertEqual(check.data["open"], 44)
        self.assertIn("沒有人在回", check.detail)


class ClaimRateTests(unittest.TestCase):
    def test_no_ticket_means_no_rate(self):
        check = hc.judge_claim_rate(0, 0)
        self.assertEqual(check.status, hc.OK)
        self.assertIsNone(check.data["rate"])

    def test_zero_claims_is_critical(self):
        """實測狀態：60 張工單、0 張接手。這是目前最刺眼的指標。"""
        check = hc.judge_claim_rate(60, 0)
        self.assertEqual(check.status, hc.CRIT)
        self.assertEqual(check.data["rate"], 0.0)
        self.assertIn("從來沒有被使用過", check.detail)

    def test_below_half_is_warning(self):
        self.assertEqual(hc.judge_claim_rate(10, 4).status, hc.WARN)

    def test_half_or_more_is_ok(self):
        self.assertEqual(hc.judge_claim_rate(10, 5).status, hc.OK)


class PresenceTests(unittest.TestCase):
    def test_nobody_online_outside_service_hours_is_ok(self):
        self.assertEqual(hc.judge_online_agents(0, 0, service_open=False).status, hc.OK)

    def test_nobody_online_during_service_hours_is_warning(self):
        check = hc.judge_online_agents(0, 0, service_open=True)
        self.assertEqual(check.status, hc.WARN)
        self.assertIn("等不到人", check.detail)

    def test_someone_busy_counts_as_present(self):
        self.assertEqual(hc.judge_online_agents(0, 1, service_open=True).status, hc.OK)

    def test_clean_presence_table_is_ok(self):
        self.assertEqual(hc.judge_stale_presence(0, 8).status, hc.OK)

    def test_stale_rows_are_warning_not_critical(self):
        """實測狀態：8 筆裡有數筆標著 online 卻早就沒心跳。

        顧客端不受影響（service_status 有 TTL 過濾），所以是 warn 不是 crit。
        """
        check = hc.judge_stale_presence(6, 8)
        self.assertEqual(check.status, hc.WARN)
        self.assertEqual(check.data["stale"], 6)


def _entry_ok():
    """五個入口探針、兩個目標，全部是預期的回應。"""
    good = {
        "entry_tunnel": {"reachable": True, "status_code": 200,
                         "body": json.dumps({"hit": True, "tenants_loaded": 3})},
        "entry_line_webhook": {"reachable": True, "status_code": 403,
                               "body": json.dumps({"detail": "signature verification failed"})},
        "entry_web_chat": {"reachable": True, "status_code": 422, "body": json.dumps({"detail": [
            {"type": "missing", "loc": ["body", "session_id"]},
            {"type": "missing", "loc": ["body", "message"]}]})},
        "entry_widget": {"reachable": True, "status_code": 200,
                         "body": '<html><script id="csbot-minimize"></script></html>'},
        "entry_embed_js": {"reachable": True, "status_code": 200,
                           "body": "if (window.__csbotEmbedLoaded) return;"},
    }
    return {key: {"本機": dict(raw), "公開網址": dict(raw)} for key, raw in good.items()}


def _entry_checks(entry=None):
    by_key = {c.key: c for c in hc.build_checks(now=WORKDAY_NOON, services=[], db=_healthy_db(),
                                               entry=entry if entry is not None else _entry_ok())}
    return [by_key[k] for k in hc.ENTRY_PROBE_KEYS]


def _always_open(_t):
    return True


def _weekdays_9_to_18(t):
    local = t.astimezone(TAIPEI)
    return local.weekday() < 5 and 9 <= local.hour < 18


class TrafficTests(unittest.TestCase):
    """訊號 A（多久沒有顧客訊息）× 訊號 B（入口自測）的合判。"""

    def test_recent_customer_message_is_ok(self):
        check = hc.judge_traffic(30, 90, WORKDAY_NOON - timedelta(hours=2), 900, WORKDAY_NOON,
                                 _entry_checks())
        self.assertEqual(check.status, hc.OK)

    def test_the_0830_schedule_can_see_a_quiet_entrance(self):
        """意圖 §5.1：08:30 時點、最後一則在 40 小時前 → 不是 ok。
        舊判準要 ≥12 點，08:30 的排程 17 份報告一次都沒亮過。用真的服務時間表（不是假的）。"""
        check = hc.judge_traffic(0, 0, FRIDAY_0830 - timedelta(hours=40), 900, FRIDAY_0830,
                                 _entry_checks())
        self.assertNotEqual(check.status, hc.OK)
        self.assertEqual(check.data["quiet_state"], hc.QUIET_QUIET)

    def test_a_message_two_hours_ago_is_ok_at_0830(self):
        check = hc.judge_traffic(1, 1, FRIDAY_0830 - timedelta(hours=2), 900, FRIDAY_0830,
                                 _entry_checks())
        self.assertEqual(check.status, hc.OK)

    def test_a_quiet_weekend_is_not_an_alarm_on_monday_morning(self):
        """週六中午到週一 08:30 是 44 小時，但服務時數是 0——週末本來就安靜。"""
        check = hc.judge_traffic(0, 0, datetime(2026, 9, 12, 12, 51, tzinfo=TAIPEI), 900,
                                 MONDAY_0830, _entry_checks())
        self.assertEqual(check.status, hc.OK)
        self.assertEqual(check.data["service_hours_since_last_customer_message"], 0.0)

    def test_thirty_silent_days_are_an_explicit_state_not_ok_and_not_forgotten(self):
        """意圖 §5.1：近 30 天完全沒有資料 → 明確狀態。舊判準要求近 7 天 >0，壞超過一週警告自己消失。"""
        check = hc.judge_traffic(0, 0, None, 0, FRIDAY_0830, _entry_checks())
        self.assertNotEqual(check.status, hc.OK)
        self.assertEqual(check.data["quiet_state"], hc.QUIET_SILENT)
        self.assertIn("30 天", check.detail)

    def test_the_threshold_is_one_working_day_of_service_hours(self):
        start = datetime(2026, 9, 15, 9, 0, tzinfo=TAIPEI)   # 週二 09:00
        just_under = start + timedelta(hours=7, minutes=50)
        exactly = start + timedelta(hours=8)
        self.assertEqual(hc.quiet_state(start, just_under, _weekdays_9_to_18)[0], hc.QUIET_ACTIVE)
        self.assertEqual(hc.quiet_state(start, exactly, _weekdays_9_to_18)[0], hc.QUIET_QUIET)

    def test_service_hours_count_only_open_time(self):
        friday_evening = datetime(2026, 9, 11, 17, 0, tzinfo=TAIPEI)  # 週五 17:00
        monday_1000 = datetime(2026, 9, 14, 10, 0, tzinfo=TAIPEI)
        self.assertAlmostEqual(hc.service_hours_between(friday_evening, monday_1000, _weekdays_9_to_18), 2.0)
        self.assertEqual(hc.service_hours_between(monday_1000, friday_evening, _always_open), 0.0)

    # ---- 合判表（意圖 §4.3）
    def test_quiet_with_every_entrance_passing_is_a_warning_that_names_the_blind_spot(self):
        check = hc.judge_traffic(0, 0, None, 0, FRIDAY_0830, _entry_checks())
        self.assertEqual(check.status, hc.WARN)
        self.assertIn("門是開的", check.detail)
        self.assertIn("LINE", check.detail)

    def test_quiet_with_a_broken_entrance_is_critical_and_names_it(self):
        entry = _entry_ok()
        entry["entry_line_webhook"]["公開網址"] = {"reachable": True, "status_code": 403,
                                                "body": "<html>Attention Required! | Cloudflare</html>"}
        check = hc.judge_traffic(0, 0, None, 0, FRIDAY_0830, _entry_checks(entry))
        self.assertEqual(check.status, hc.CRIT)
        self.assertIn("LINE 收訊入口", check.detail)
        self.assertIn("沒有對話的原因", check.detail)

    def test_quiet_with_entrances_not_run_is_a_warning_that_says_it_cannot_tell(self):
        check = hc.judge_traffic(0, 0, None, 0, FRIDAY_0830, _entry_checks({}))
        self.assertEqual(check.status, hc.WARN)
        self.assertIn("分不出", check.detail)

    def test_traffic_present_is_ok_even_if_an_entrance_fails(self):
        """有流量時合判列正常；壞掉的入口在它自己那一行是嚴重，不會被這一行蓋掉。"""
        entry = _entry_ok()
        entry["entry_widget"]["本機"] = {"reachable": False, "error": "timeout"}
        checks = _entry_checks(entry)
        check = hc.judge_traffic(5, 9, WORKDAY_NOON - timedelta(hours=1), 900, WORKDAY_NOON, checks)
        self.assertEqual(check.status, hc.OK)
        self.assertEqual({c.key: c.status for c in checks}["entry_widget"], hc.CRIT)


class EntryProbeVerdictTests(unittest.TestCase):
    """每個探針都要**狀態碼與內容一起比**。只看狀態碼的判定，會把 Cloudflare 擋門當成門鎖正常。"""

    def _v(self, key, code, body="", reachable=True):
        return hc.entry_verdict(key, {"reachable": reachable, "status_code": code, "body": body})[0]

    def test_line_signature_rejection_is_the_healthy_answer(self):
        self.assertEqual(self._v("entry_line_webhook", 403,
                                 json.dumps({"detail": "signature verification failed"})), hc.OK)

    def test_line_accepting_an_unsigned_request_is_critical(self):
        self.assertEqual(self._v("entry_line_webhook", 200, json.dumps({"ok": True})), hc.CRIT)

    def test_a_cloudflare_403_is_not_our_signature_check(self):
        self.assertEqual(self._v("entry_line_webhook", 403,
                                 "<!DOCTYPE html><title>Attention Required! | Cloudflare</title>"), hc.CRIT)

    def test_unknown_destination_means_the_brand_config_is_not_loaded(self):
        self.assertEqual(self._v("entry_line_webhook", 403, json.dumps({"detail": "unknown destination"})),
                         hc.CRIT)

    def test_a_malformed_probe_is_unknown_not_ok_and_not_broken(self):
        self.assertEqual(self._v("entry_line_webhook", 400, json.dumps({"detail": "invalid json"})),
                         hc.UNKNOWN)

    def test_a_missing_route_is_critical_for_every_probe(self):
        """等級之外還要說出「路由不見了」：看報告的人要知道是哪一層壞，不是只看到一個紅燈。"""
        for key in hc.ENTRY_PROBE_KEYS:
            for code in (404, 405):
                raw = {"reachable": True, "status_code": code, "body": json.dumps({"detail": "Not Found"})}
                status, text = hc.entry_verdict(key, raw)
                self.assertEqual(status, hc.CRIT, (key, code))
                self.assertIn("路由不見了", text, (key, code))

    def test_web_chat_422_must_name_the_missing_fields(self):
        good = json.dumps({"detail": [{"loc": ["body", "session_id"]}, {"loc": ["body", "message"]}]})
        drifted = json.dumps({"detail": [{"loc": ["body", "text"]}]})
        self.assertEqual(self._v("entry_web_chat", 422, good), hc.OK)
        self.assertEqual(self._v("entry_web_chat", 422, drifted), hc.WARN)
        self.assertEqual(self._v("entry_web_chat", 422, "<html>blocked</html>"), hc.CRIT)
        self.assertEqual(self._v("entry_web_chat", 200, "data: {}"), hc.CRIT)

    def test_tunnel_200_with_no_brands_loaded_is_critical(self):
        self.assertEqual(self._v("entry_tunnel", 200, json.dumps({"tenants_loaded": 2})), hc.OK)
        self.assertEqual(self._v("entry_tunnel", 200, json.dumps({"tenants_loaded": 0})), hc.CRIT)
        self.assertEqual(self._v("entry_tunnel", 200, "<html>cached page</html>"), hc.CRIT)

    def test_widget_and_embed_must_be_our_files(self):
        self.assertEqual(self._v("entry_widget", 200, '<script id="csbot-minimize">'), hc.OK)
        self.assertEqual(self._v("entry_widget", 200, "<html>some other page</html>"), hc.CRIT)
        self.assertEqual(self._v("entry_embed_js", 200, "window.__csbotEmbedLoaded = true"), hc.OK)
        self.assertEqual(self._v("entry_embed_js", 200, "console.log(1)"), hc.CRIT)

    def test_unreachable_is_critical_and_skipped_is_unknown(self):
        self.assertEqual(hc.entry_verdict("entry_widget", {"reachable": False, "error": "timeout"})[0], hc.CRIT)
        self.assertEqual(hc.entry_verdict("entry_widget", {"skipped": "no destination"})[0], hc.UNKNOWN)

    def test_the_worst_target_decides_and_the_advice_points_at_the_right_layer(self):
        results = _entry_ok()["entry_widget"]
        results["公開網址"] = {"reachable": False, "error": "timeout"}
        check = hc.judge_entry_probe("entry_widget", "聊天視窗", results)
        self.assertEqual(check.status, hc.CRIT)
        self.assertIn("Cloudflare", check.advice)


class EntryProbeCensusTests(unittest.TestCase):
    """少跑一項不准長得跟全部通過一樣。"""

    def test_every_probe_appears_in_the_report_even_when_none_ran(self):
        keys = [c.key for c in hc.build_checks(now=WORKDAY_NOON, services=[], db=_healthy_db())]
        for key in hc.ENTRY_PROBE_KEYS:
            self.assertEqual(keys.count(key), 1, key)
        by_key = {c.key: c for c in hc.build_checks(now=WORKDAY_NOON, services=[], db=_healthy_db())}
        self.assertTrue(all(by_key[k].status == hc.UNKNOWN for k in hc.ENTRY_PROBE_KEYS))

    def test_the_request_list_is_exactly_the_configured_probe_list(self):
        self.assertEqual(tuple(r["key"] for r in hc.entry_probe_requests("Uabc", "uttec")),
                         hc.ENTRY_PROBE_KEYS)
        self.assertEqual(len(hc.ENTRY_PROBE_KEYS), 5)

    def test_collect_hits_every_probe_on_every_target_and_a_crash_is_unknown(self):
        calls = []

        def fake_probe(base, req, timeout):
            calls.append((base, req["key"]))
            if req["key"] == "entry_embed_js" and base == "https://pub":
                raise RuntimeError("boom")
            return {"reachable": True, "status_code": 200, "body": ""}

        with patch.object(hc, "probe_entry", fake_probe):
            out = hc.collect_entry([("本機", "http://127.0.0.1:8000"), ("公開網址", "https://pub")],
                                   "Uabc", "uttec", 1.0)
        self.assertEqual(set(out), set(hc.ENTRY_PROBE_KEYS))
        for key in hc.ENTRY_PROBE_KEYS:
            self.assertEqual(set(out[key]), {"本機", "公開網址"}, key)
        self.assertEqual(len(calls), 10)
        crashed = hc.judge_entry_probe("entry_embed_js", "嵌入腳本", out["entry_embed_js"])
        self.assertEqual(hc.entry_verdict("entry_embed_js", out["entry_embed_js"]["公開網址"])[0], hc.UNKNOWN)
        self.assertNotEqual(crashed.status, hc.OK)

    def test_a_marker_deep_in_a_real_http_response_is_still_found(self):
        """回歸：第一版只讀 4 KB，widget.html 的標記在第 6,498 位元組，2026-09-18 隔離實跑時
        兩個目標都被誤判成「不是我們的檔案」。這裡起一個真的本機 HTTP 伺服器，標記放在 20 KB 之後，
        走真的 probe_entry（真 socket、真 urllib），不是餵假的字串。"""
        import http.server
        import threading

        page = ("<!doctype html>" + "x" * 20000 + '<script id="csbot-minimize"></script>').encode("utf-8")

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)

            def log_message(self, *_args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            req = {r["key"]: r for r in hc.entry_probe_requests("Uabc", "uttec")}["entry_widget"]
            raw = hc.probe_entry(f"http://127.0.0.1:{server.server_address[1]}", req, 5.0)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(raw["status_code"], 200)
        self.assertEqual(hc.entry_verdict("entry_widget", raw)[0], hc.OK, raw["body"][-80:])

    def test_an_unset_public_url_is_a_visible_unknown_not_a_missing_column(self):
        """Grok Minor 1：沒設 PUBLIC_BASE_URL 時，只打本機、五行全綠，Cloudflare 或隧道掛了也看不出來。
        顧客走的是公開網址，那一格要以「無法確認」出現，不能整格消失。"""
        targets = hc.entry_targets(None, "")
        self.assertEqual([label for label, _ in targets], ["本機", hc.PUBLIC_LABEL])
        self.assertIsNone(dict(targets)[hc.PUBLIC_LABEL])
        self.assertIsNone(dict(hc.entry_targets(None, "http://127.0.0.1:8000"))[hc.PUBLIC_LABEL])
        ok_local = {"reachable": True, "status_code": 200, "body": '<script id="csbot-minimize">'}
        with patch.object(hc, "probe_entry", lambda base, req, timeout: dict(ok_local)):
            out = hc.collect_entry(targets, "Uabc", "uttec", 1.0)
        check = hc.judge_entry_probe("entry_widget", "聊天視窗", out["entry_widget"])
        self.assertEqual(check.status, hc.UNKNOWN)
        self.assertIn("PUBLIC_BASE_URL", check.detail)

    def test_base_url_mode_probes_only_the_given_url(self):
        self.assertEqual(hc.entry_targets("https://x.example/", "https://pub"), [("指定網址", "https://x.example")])
        self.assertEqual(dict(hc.entry_targets(None, "https://pub/"))[hc.PUBLIC_LABEL], "https://pub")

    def test_get_probes_bypass_edge_caches_and_posts_are_untouched(self):
        """Grok Minor 3：邊緣快取的舊回應會讓 /health/tunnel、/embed.js 空綠。GET 帶每次不同的 probe= 與 no-cache。"""
        reqs = {r["key"]: r for r in hc.entry_probe_requests("Uabc", "uttec", nonce="20260918084500")}
        for key in ("entry_tunnel", "entry_widget", "entry_embed_js"):
            self.assertIn("probe=20260918084500", reqs[key]["path"], key)
            self.assertEqual(reqs[key]["headers"].get("Cache-Control"), "no-cache", key)
        self.assertEqual(reqs["entry_widget"]["path"], "/widget?tenant=uttec&probe=20260918084500")
        self.assertEqual(reqs["entry_line_webhook"]["path"], "/webhook/line")
        self.assertEqual(reqs["entry_web_chat"]["path"], "/api/chat")

    def test_no_line_destination_means_the_line_probe_is_skipped_as_unknown(self):
        req = {r["key"]: r for r in hc.entry_probe_requests(None, "uttec")}["entry_line_webhook"]
        self.assertEqual(hc.probe_entry("http://127.0.0.1:1", req, 0.1), {"skipped": req["skip_reason"]})

    def test_the_identifier_query_never_reads_credentials(self):
        sql = hc.QUERIES["entrance"]
        self.assertIn("'destination'", sql)
        for secret in ("channel_secret", "channel_token", "access_token"):
            self.assertNotIn(secret, sql)
        self.assertNotIn("c.credentials AS", sql)


class EntryProbeWritesNothingContractTests(unittest.TestCase):
    """意圖 §5.3／§5.4：探針的**原樣**請求打真的路由程式，資料層換成「一碰就丟例外、還會記帳」的替身。

    防的是未來的改動：哪天有人把「建立對話」搬到驗證之前，探針就會開始每天寫假對話——
    09-01 以前 9,382 筆假對話就是監控打顧客端點留下的。
    """
    DESTINATION = "Uprobe0000000000000000000000000000"
    SECRET = "probe-test-channel-secret"

    class _RaisingStore:
        def __init__(self):
            self.touched = []

        def __getattr__(self, name):
            self.touched.append(name)
            raise AssertionError(f"入口探針碰到了資料層：store.{name}")

    def _client(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.channels import line_channel, web_channel

        tenant = SimpleNamespace(id=1, slug="uttec", name="UT", settings={})
        creds = {"channel_secret": self.SECRET, "channel_token": "t", "_account_id": 0}
        app = FastAPI()
        app.include_router(line_channel.router)
        app.include_router(web_channel.router)
        self.store = self._RaisingStore()
        app.state.store = self.store
        app.state.pool = self.store
        app.state.core = self.store
        app.state.tenants = SimpleNamespace(
            by_line_destination=lambda d: (tenant, creds) if d == self.DESTINATION else None,
            by_slug=lambda s: tenant if s == "uttec" else None,
            all=lambda: [tenant])
        return TestClient(app)

    def _send(self, client, req, headers=None):
        return client.request(req["method"], req["path"], content=req["body"],
                              headers=headers if headers is not None else req["headers"])

    def _requests(self):
        return {r["key"]: r for r in hc.entry_probe_requests(self.DESTINATION, "uttec")}

    def test_the_line_probe_is_rejected_by_the_signature_check_and_writes_nothing(self):
        client = self._client()
        resp = self._send(client, self._requests()["entry_line_webhook"])
        raw = {"reachable": True, "status_code": resp.status_code, "body": resp.text}
        self.assertEqual(hc.entry_verdict("entry_line_webhook", raw)[0], hc.OK, resp.text)
        self.assertEqual(self.store.touched, [])

    def test_the_chat_probe_is_rejected_before_the_handler_and_writes_nothing(self):
        client = self._client()
        resp = self._send(client, self._requests()["entry_web_chat"])
        raw = {"reachable": True, "status_code": resp.status_code, "body": resp.text}
        self.assertEqual(hc.entry_verdict("entry_web_chat", raw)[0], hc.OK, resp.text)
        self.assertEqual(self.store.touched, [])

    def test_positive_control_the_same_payload_correctly_signed_is_accepted(self):
        """正對照：同一個 payload 用正確的 secret 簽章 → 200。證明正式站的 403 真的來自簽章，
        不是 payload 形狀錯了（那樣的話探針證明的是別的東西）。"""
        client = self._client()
        req = self._requests()["entry_line_webhook"]
        good = base64.b64encode(hmac.new(self.SECRET.encode(), req["body"], hashlib.sha256).digest()).decode()
        resp = self._send(client, req, headers={**req["headers"], "X-Line-Signature": good})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self.store.touched, [], "空事件清單也不該碰到資料層")


class ProviderErrorTests(unittest.TestCase):
    def test_no_calls_is_ok(self):
        self.assertEqual(hc.judge_provider_errors(0, 0, 0).status, hc.OK)

    def test_clean_calls_are_ok(self):
        self.assertEqual(hc.judge_provider_errors(100, 1, 0).status, hc.OK)

    def test_five_percent_failure_is_warning(self):
        self.assertEqual(hc.judge_provider_errors(100, 5, 0).status, hc.WARN)

    def test_stuck_pending_alone_is_warning(self):
        self.assertEqual(hc.judge_provider_errors(100, 0, 3).status, hc.WARN)

    def test_twenty_percent_failure_is_critical(self):
        check = hc.judge_provider_errors(100, 20, 0)
        self.assertEqual(check.status, hc.CRIT)
        self.assertEqual(check.data["failure_rate"], 0.2)


class MemberCoreSentinelTests(unittest.TestCase):
    """會員地基失效不能只剩一行 warning（Codex 2026-09-04 審查 C3）。

    members 的寫入掛在顧客訊息的旁路上、失敗一律吞掉——那個取捨是對的，
    顧客不該因為統計寫不進去而收不到回覆。但代價是遷移沒套、權限掉了會
    安靜到沒人發現，而會員資料是補不回來的。熱路徑降級，這裡負責喊。
    """

    def test_an_unwritable_table_is_critical(self):
        check = hc.judge_member_core(17, 5, writable=False, error="UndefinedTableError")
        self.assertEqual(check.status, hc.CRIT)
        self.assertIn("補不回來", check.detail)

    def test_an_empty_table_is_only_a_warning(self):
        # 剛上線時就是空的，那不是故障；但有對話卻沒有會員就是接線掉了。
        self.assertEqual(hc.judge_member_core(0, 0, writable=True).status, hc.WARN)

    def test_a_populated_writable_table_is_ok(self):
        check = hc.judge_member_core(17, 5, writable=True)
        self.assertEqual(check.status, hc.OK)
        self.assertEqual(check.data["members"], 17)

    def test_the_write_probe_always_rolls_back(self):
        """探針是這支唯讀腳本唯一的寫入語句，它永遠不能 COMMIT。

        釘住原始碼：試寫之後必須 rollback，而且不准出現 commit。
        """
        source = (pathlib.Path(hc.__file__)).read_text(encoding="utf-8")
        probe = source[source.index("member_core_writable"):]
        self.assertIn("tx.rollback()", probe, "寫入探針沒有回滾")
        self.assertNotIn("tx.commit()", probe, "健檢腳本永遠不該 commit")


class GapMetricAuditTests(unittest.TestCase):
    """缺口量表每天要被問一次「你的帳還平嗎」。

    2026-09-03 這張表說過謊：「474 條知識缺口」的第一名其實是照設計轉接的
    「請轉人工」。降噪修好之後，手動測謊器（scripts/sample_gap_metric.py）
    只有人想到才會跑——同一組查詢接進日檢，才叫真的裝上。
    """

    def test_a_balanced_ledger_is_ok(self):
        self.assertEqual(hc.judge_gap_metric(474, 153, 321, 0).status, hc.OK)

    def test_a_mismatch_is_critical(self):
        # 少一筆都算漏帳：後台顯示的缺口數字會失去意義。
        check = hc.judge_gap_metric(474, 153, 320, 0)
        self.assertEqual(check.status, hc.CRIT)
        self.assertIn("對不上帳", check.detail)

    def test_leakage_is_critical_even_when_totals_add_up(self):
        # 總數湊得起來但雜訊混進 focus，是更陰險的一種說謊。
        self.assertEqual(hc.judge_gap_metric(474, 153, 321, 3).status, hc.CRIT)

    def test_the_query_shares_the_noise_list_with_the_admin_page(self):
        # 兩份清單各自演化＝兩邊都自稱正確。這裡釘住同一個事實源。
        from app.admin import GAP_NOISE_REASONS
        self.assertIs(hc.GAP_NOISE_REASONS, GAP_NOISE_REASONS)
        self.assertIn("gap_metric", hc.QUERIES)


class LlmErrorSentinelTests(unittest.TestCase):
    """8/25 那次 48 筆 llm_error 是一週後在缺口解剖裡才被看見的。

    體檢裁定（2026-09-03）：不立案、留哨兵——再爆要當天知道。
    """

    def test_zero_is_ok(self):
        self.assertEqual(hc.judge_llm_error_handoffs(0).status, hc.OK)

    def test_a_few_are_a_warning(self):
        self.assertEqual(hc.judge_llm_error_handoffs(1).status, hc.WARN)
        self.assertEqual(hc.judge_llm_error_handoffs(5).status, hc.WARN)

    def test_more_than_five_is_critical(self):
        check = hc.judge_llm_error_handoffs(6)
        self.assertEqual(check.status, hc.CRIT)
        self.assertEqual(check.data["llm_error_24h"], 6)

    def test_the_query_is_actually_wired_into_collection(self):
        # 判定函式存在但沒接進 QUERIES ＝哨兵沒站崗。
        self.assertIn("llm_errors", hc.QUERIES)
        self.assertIn("handoff_reason = 'llm_error'", hc.QUERIES["llm_errors"])


class BackgroundJobTests(unittest.TestCase):
    def test_quiet_queue_is_ok(self):
        self.assertEqual(hc.judge_jobs(0, 0, 0, 0).status, hc.OK)

    def test_blocked_job_is_warning(self):
        self.assertEqual(hc.judge_jobs(1, 1, 0, 0).status, hc.WARN)

    def test_expired_lease_is_warning(self):
        self.assertEqual(hc.judge_jobs(1, 0, 1, 0).status, hc.WARN)


class OverallStatusTests(unittest.TestCase):
    def _checks(self, *statuses):
        return [hc.Check(f"k{i}", "t", s, "d") for i, s in enumerate(statuses)]

    def test_all_ok_exits_zero(self):
        self.assertEqual(hc.exit_code(self._checks(hc.OK, hc.OK)), 0)

    def test_warning_exits_one(self):
        self.assertEqual(hc.exit_code(self._checks(hc.OK, hc.WARN)), 1)

    def test_unknown_also_exits_one(self):
        self.assertEqual(hc.exit_code(self._checks(hc.OK, hc.UNKNOWN)), 1)

    def test_critical_exits_two(self):
        self.assertEqual(hc.exit_code(self._checks(hc.WARN, hc.CRIT, hc.OK)), 2)

    def test_summary_prefers_warn_over_unknown_at_the_same_exit_code(self):
        self.assertEqual(hc.overall_status(self._checks(hc.UNKNOWN, hc.WARN)), hc.WARN)

    def test_critical_wins_the_summary(self):
        self.assertEqual(hc.overall_status(self._checks(hc.UNKNOWN, hc.WARN, hc.CRIT)), hc.CRIT)


class BuildChecksTests(unittest.TestCase):
    def test_healthy_system_reports_zero(self):
        checks = hc.build_checks(
            now=WEEKEND_NOON,
            services=[{"key": "s", "title": "服務", "url": "http://x/health",
                       "reachable": True, "status_code": 200}],
            db=_healthy_db(WEEKEND_NOON),
            entry=_entry_ok(),
        )
        self.assertEqual(hc.exit_code(checks), 0)
        self.assertEqual(hc.overall_status(checks), hc.OK)

    def test_dead_database_marks_every_metric_unknown_and_never_crashes(self):
        checks = hc.build_checks(now=WORKDAY_NOON, services=[],
                                 db={"connected": False, "error": "ConnectionRefusedError"})
        by_key = {c.key: c for c in checks}
        self.assertEqual(by_key["database"].status, hc.CRIT)
        for key in ("handoff_backlog", "handoff_claim_rate", "agents_online",
                    "stale_presence", "traffic", "provider_errors", "gap_metric",
                    "member_core",
                    "llm_error_handoffs", "background_jobs"):
            self.assertEqual(by_key[key].status, hc.UNKNOWN, key)
        self.assertNotEqual(hc.exit_code(checks), 0)

    def test_the_archived_jobs_table_is_expected_absence_not_failure(self):
        """背景匯入 2026-09-01 封存（表刻意不建）。天天報「無法確認」＝假訊號，
        會把真的無法確認淹掉——量表不准對一個決策後果喊狼來了。"""
        db = _healthy_db(WEEKEND_NOON)
        db["jobs"] = {"error": 'UndefinedTableError: relation "background_provider_jobs" does not exist'}
        by_key = {c.key: c for c in hc.build_checks(now=WEEKEND_NOON, services=[], db=db)}
        self.assertEqual(by_key["background_jobs"].status, hc.OK)
        self.assertIn("封存", by_key["background_jobs"].detail)
        self.assertEqual(by_key["handoff_claim_rate"].status, hc.OK)
        self.assertEqual(by_key["traffic"].status, hc.OK)

    def test_other_jobs_errors_still_fail_closed(self):
        # 只有「查無此表」是預期；連線斷線等一律維持無法確認。
        db = _healthy_db(WEEKEND_NOON)
        db["jobs"] = {"error": "ConnectionRefusedError: ..."}
        by_key = {c.key: c for c in hc.build_checks(now=WEEKEND_NOON, services=[], db=db)}
        self.assertEqual(by_key["background_jobs"].status, hc.UNKNOWN)

    def test_every_abnormal_check_tells_the_reader_what_to_do(self):
        """報告的價值在『該做什麼』，不是數字。異常項不准只給數字。"""
        db = _healthy_db()
        db["handoffs"] = {"total": 60, "open_count": 44, "claimed": 0,
                          "oldest_open_hours": 607.0}
        db["presence"] = {"total": 8, "online": 0, "busy": 0, "stale": 6}
        checks = hc.build_checks(now=WORKDAY_NOON, services=[], db=db)
        abnormal = [c for c in checks if c.status != hc.OK]
        self.assertTrue(abnormal)
        for check in abnormal:
            self.assertTrue(check.advice.strip(), f"{check.key} 少了『該做什麼』")
            self.assertTrue(check.detail.strip(), f"{check.key} 少了『現況』")


class JsonOutputTests(unittest.TestCase):
    def _payload(self):
        checks = hc.build_checks(
            now=WORKDAY_NOON,
            services=[{"key": "s", "title": "服務", "url": "http://x/health",
                       "reachable": False, "error": "timeout"}],
            db=_healthy_db(),
        )
        return hc.to_payload(checks, WORKDAY_NOON)

    def test_payload_is_serialisable_and_has_the_agreed_shape(self):
        payload = json.loads(json.dumps(self._payload(), ensure_ascii=False))
        self.assertEqual(set(payload), {"generated_at", "overall", "checks"})
        self.assertEqual(set(payload["overall"]), {"status", "exit_code", "counts"})
        self.assertEqual(payload["overall"]["exit_code"], 2)
        for check in payload["checks"]:
            self.assertEqual(set(check), {"key", "title", "status", "detail", "advice", "data"})
            self.assertIn(check["status"], (hc.OK, hc.WARN, hc.CRIT, hc.UNKNOWN))

    def test_counts_add_up_to_the_number_of_checks(self):
        payload = self._payload()
        self.assertEqual(sum(payload["overall"]["counts"].values()), len(payload["checks"]))

    def test_text_report_renders_without_the_database(self):
        text = hc.render_text(self._payload())
        self.assertIn("健康檢查", text)
        self.assertIn("離開碼", text)


# 二月（距年底遠）與十月（年底前三個月，缺次年要升級）
FEBRUARY = datetime(2026, 2, 1, 9, 0, tzinfo=TAIPEI)
OCTOBER = datetime(2026, 10, 1, 9, 0, tzinfo=TAIPEI)


def _calendar(*years):
    return {year: {f"{year}-01-01": "元旦"} for year in years}


class CalendarCacheTests(unittest.TestCase):
    """行事曆快取缺年要在客人吃到「國定假日照常上班」之前被健檢看見。

    客服上班時間（c8997c9）用快取判斷國定假日，查不到那一年會退化成
    照常上班——機器人在假日承諾有真人。設計與案例由 Codex 產出，
    主線驗證錨點與 API 後落地。
    """

    def test_current_and_next_year_present_is_ok(self):
        check = hc.judge_calendar_cache(_calendar(2026, 2027), FEBRUARY)

        self.assertEqual(check.key, "taiwan_calendar_cache")
        self.assertEqual(check.status, hc.OK)
        self.assertEqual(check.advice, "")
        self.assertEqual(check.data["current_year"], 2026)
        self.assertEqual(check.data["next_year"], 2027)
        self.assertTrue(check.data["has_current_year"])
        self.assertTrue(check.data["has_next_year"])

    def test_missing_current_year_is_critical(self):
        check = hc.judge_calendar_cache(_calendar(2027), FEBRUARY)
        payload = hc.to_payload([check], FEBRUARY)

        self.assertEqual(check.status, hc.CRIT)
        self.assertEqual(payload["overall"]["exit_code"], 2)
        self.assertEqual(payload["overall"]["counts"][hc.CRIT], 1)
        self.assertTrue(check.data["has_next_year"])
        self.assertFalse(check.data["has_current_year"])
        self.assertTrue(check.advice.strip())

    def test_missing_next_year_far_from_year_end_is_warning(self):
        check = hc.judge_calendar_cache(_calendar(2026), FEBRUARY)
        payload = json.loads(json.dumps(hc.to_payload([check], FEBRUARY), ensure_ascii=False))

        self.assertEqual(check.status, hc.WARN)
        self.assertEqual(payload["overall"]["exit_code"], 1)
        self.assertEqual(payload["checks"][0]["status"], hc.WARN)
        self.assertFalse(check.data["has_next_year"])
        self.assertFalse(check.data["year_end_escalation"])
        self.assertTrue(check.advice.strip())

    def test_missing_next_year_in_final_three_months_is_critical(self):
        check = hc.judge_calendar_cache(_calendar(2026), OCTOBER)
        payload = hc.to_payload([check], OCTOBER)

        self.assertEqual(check.status, hc.CRIT)
        self.assertEqual(payload["overall"]["exit_code"], 2)
        self.assertTrue(check.data["has_current_year"])
        self.assertFalse(check.data["has_next_year"])
        self.assertTrue(check.data["year_end_escalation"])

    def test_build_checks_includes_calendar_cache_check(self):
        checks = hc.build_checks(
            now=FEBRUARY,
            services=[],
            db={"connected": False, "error": "offline"},
            calendar_cache=_calendar(2026, 2027),
        )

        by_key = {check.key: check for check in checks}
        self.assertEqual(by_key["taiwan_calendar_cache"].status, hc.OK)


UUID_SESSION = "web-3f1c2a9e-8b4d-4c7a-9e2f-1a2b3c4d5e6f"


class CustomerShapeTests(unittest.TestCase):
    """訊號 A 只數顧客形狀（intent ut-traffic-customer-shape-20260918 §4r2）。"""

    def test_only_the_current_widget_uuid_session_is_customer_shaped(self):
        self.assertTrue(hc.is_customer_web_session(UUID_SESSION))
        for script_like in (
            "ut-skill-smoke-3-0f0e0d0c0b0a09080706050403020100",   # 09-16 那批
            "ut-repo-smoke-0-0f0e0d0c0b0a09080706050403020100",    # scripts/run_ut_public_smoke.py
            "controller-selftest-20260918",                         # 13:35 控制者自測
            "web-obs-fallback-1",                                   # 冒用 web- 前綴的腳本
            "web-9v6srpv5abcd",                                     # 08-24 以前的 base36（不列入）
            UUID_SESSION.upper().replace("WEB-", "web-"),           # 大寫 uuid 不是 randomUUID 的輸出
            UUID_SESSION + "-x",
            "",
        ):
            self.assertFalse(hc.is_customer_web_session(script_like), script_like)

    def test_sql_and_python_use_the_same_pattern_and_signal_a_uses_it_four_times(self):
        self.assertIn(hc.CUSTOMER_WEB_SESSION_PATTERN, hc.CUSTOMER_SHAPE_SQL)
        sql = hc.QUERIES["traffic"]
        # 今日對話、今日顧客訊息、last_customer_at、基準筆數＝4；top_message 的兩個子查詢**不**套。
        self.assertEqual(sql.count(hc.CUSTOMER_SHAPE_SQL), 4)

    def test_exclusions_are_written_into_the_report_never_silent(self):
        check = hc.judge_traffic(1, 2, WORKDAY_NOON - timedelta(hours=1), 5, WORKDAY_NOON, _entry_checks(),
                                 excluded_today=141, excluded_baseline=830)
        self.assertEqual(check.data["excluded_messages_today"], 141)
        self.assertEqual(check.data[f"excluded_messages_{hc.BASELINE_DAYS}d"], 830)
        self.assertIn("141", check.detail)
        self.assertIn("830", check.detail)
        self.assertIn("沒有算進來", check.detail)

    def test_a_script_flood_leaves_signal_a_alone_and_is_still_caught_by_message_diversity(self):
        """intent r2 的驗收：腳本洗版時，訊號 A 只看顧客形狀的那 2 則；message_diversity 看全部 200 則，判得出洗版。"""
        db = _healthy_db()
        db["traffic"] = {"conversations_today": 1, "customer_messages_today": 2, "all_messages_today": 200,
                         "last_customer_at": WORKDAY_NOON - timedelta(hours=1),
                         "customer_messages_baseline": 40, "all_messages_baseline": 3000,
                         "top_message": "你好", "top_message_count": 150}
        by_key = {c.key: c for c in hc.build_checks(now=WORKDAY_NOON, services=[], db=db, entry=_entry_ok())}
        self.assertEqual(by_key["traffic"].data["customer_messages_today"], 2)
        self.assertEqual(by_key["traffic"].data["excluded_messages_today"], 198)
        self.assertEqual(by_key["message_diversity"].status, hc.CRIT, by_key["message_diversity"].detail)
        self.assertEqual(by_key["message_diversity"].data["total"], 200)


    def test_message_diversity_does_not_call_all_traffic_customer_messages(self):
        """分母是全部流量，就不能叫「顧客訊息」——否則洗版那天報告上兩個「顧客訊息」一個 2、一個 200（Grok 審查 Minor）。"""
        # 三種會寫出則數的分支：樣本太少（total<50）、洗版（≥40%）、偏集中（≥20%）
        for top, count, total in (("你好", 1, 5), ("你好", 150, 200), ("產品", 30, 100)):
            detail = hc.judge_message_diversity(top, count, total).detail
            self.assertNotIn("顧客訊息", detail, detail)
            self.assertIn("打進顧客端點的訊息", detail, detail)


class CustomerShapeSqlDbTests(db_isolated_schema.IsolatedSchemaTestCase):
    """把 QUERIES["traffic"] **原樣**交給真的 PostgreSQL 跑（隔離 schema、跑完即丟），不是比對 SQL 字串。

    夾具照 2026-09-18 唯讀實測的真實形狀造：09-16 那種腳本洗版、web-obs 冒用前綴、08-24 以前的 base36、
    控制者自測、標成 staff 的內部 LINE；以及真正該算的 widget uuid、一般 LINE、沒有會員列的 LINE。
    """
    WHAT = "訊號 A 的顧客形狀過濾（scripts/daily_health_check.py QUERIES['traffic']）"
    PREFIX = "qf_traffic_shape"

    async def _conv(self, conn, channel, external_id, created_at):
        return await conn.fetchval(
            "INSERT INTO conversations(tenant_id, channel, external_user_id, created_at, updated_at)"
            " VALUES($1,$2,$3,$4,$4) RETURNING id", self.tenant, channel, external_id, created_at)

    async def _msg(self, conn, conv, content, created_at):
        await conn.execute("INSERT INTO messages(conversation_id, role, content, created_at)"
                           " VALUES($1,'user',$2,$3)", conv, content, created_at)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        from datetime import timezone
        self.now = datetime.now(timezone.utc)
        h = lambda hours: self.now - timedelta(hours=hours)  # noqa: E731
        async with self.pool.acquire() as conn:
            service = await conn.fetchval("SELECT id FROM services ORDER BY id LIMIT 1")
            self.tenant = await conn.fetchval(
                "INSERT INTO tenants(service_id,slug,name,allowed_origins)"
                " VALUES($1,'shape-a','Shape A','{}') RETURNING id", service)
            # 顧客形狀：4 則今天、1 則 10 天前
            web = await self._conv(conn, "web", UUID_SESSION, h(3))
            await self._msg(conn, web, "請問鞋墊怎麼用", h(3))
            await self._msg(conn, web, "謝謝", h(2))
            line = await self._conv(conn, "line", "Ucustomer000000000000000000000001", h(4))
            await conn.execute("INSERT INTO members(tenant_id, channel, external_user_id, kind)"
                               " VALUES($1,'line','Ucustomer000000000000000000000001',NULL)", self.tenant)
            await self._msg(conn, line, "想問方案", h(4))
            bare_line = await self._conv(conn, "line", "Unomember0000000000000000000000002", h(5))
            await self._msg(conn, bare_line, "有人在嗎", h(5))
            old = await self._conv(conn, "web", "web-00000000-1111-4222-8333-444444444444", h(240))
            await self._msg(conn, old, "舊的顧客訊息", h(240))
            # 不是顧客形狀：全部比顧客的訊息晚，排除失效的話 last_customer_at 會被它們蓋掉
            staff = await self._conv(conn, "line", "Ustaff00000000000000000000000000003", h(1))
            await conn.execute("INSERT INTO members(tenant_id, channel, external_user_id, kind)"
                               " VALUES($1,'line','Ustaff00000000000000000000000000003','staff')", self.tenant)
            await self._msg(conn, staff, "內部測試", h(0.5))
            flood = await self._conv(conn, "web", "ut-skill-smoke-1-0f0e0d0c0b0a09080706050403020100", h(0.4))
            for _ in range(60):
                await self._msg(conn, flood, "你好", h(0.3))
            obs = await self._conv(conn, "web", "web-obs-fallback-1", h(0.2))
            await self._msg(conn, obs, "觀測", h(0.2))
            await self._msg(conn, obs, "觀測二", h(0.2))
            b36 = await self._conv(conn, "web", "web-9v6srpv5abcd", h(0.15))
            await self._msg(conn, b36, "舊格式", h(0.15))
            selftest = await self._conv(conn, "web", "controller-selftest-20260918", h(0.1))
            await self._msg(conn, selftest, "（系統入口自測，請忽略）", h(0.1))
        self.expected_last_customer = h(2)

    async def _run_traffic_query(self):
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(hc.QUERIES["traffic"], self.now - timedelta(hours=12),
                                      self.now - timedelta(days=hc.BASELINE_DAYS))
        return dict(row)

    async def test_signal_a_counts_only_customer_shaped_messages(self):
        row = await self._run_traffic_query()
        self.assertEqual(row["customer_messages_today"], 4, row)     # widget 2 + LINE 1 + 沒會員列的 LINE 1
        self.assertEqual(row["conversations_today"], 3, row)
        self.assertEqual(row["customer_messages_baseline"], 5, row)  # 再加 10 天前那則
        self.assertEqual(row["last_customer_at"], self.expected_last_customer, row)

    async def test_totals_still_see_everything_so_the_exclusion_is_reported(self):
        row = await self._run_traffic_query()
        self.assertEqual(row["all_messages_today"], 4 + 1 + 60 + 2 + 1 + 1, row)
        self.assertEqual(row["all_messages_baseline"], 5 + 1 + 60 + 2 + 1 + 1, row)

    async def test_message_diversity_still_sees_the_script_flood(self):
        row = await self._run_traffic_query()
        self.assertEqual((row["top_message"], row["top_message_count"]), ("你好", 60), row)
        db = _healthy_db()
        db["traffic"] = row
        by_key = {c.key: c for c in hc.build_checks(now=self.now, services=[], db=db, entry=_entry_ok())}
        self.assertEqual(by_key["message_diversity"].status, hc.CRIT, by_key["message_diversity"].detail)
        self.assertEqual(by_key["traffic"].data["excluded_messages_today"], 65)
        self.assertIn("65", by_key["traffic"].detail)


class SmokeScriptSessionContractTests(unittest.TestCase):
    """repo 內會寫正式站的 smoke 腳本，產生的 session 永遠不會被判成顧客形狀（intent §4.2）。

    普查：scripts/ 底下字串裡出現 "/api/chat" 的 .py 檔，集合必須**等於**下面兩張清單的聯集——
    新增一支打聊天端點的腳本卻沒登記，這條就紅。只看字串常數（AST），不看註解。
    擋不住的（誠實列出）：repo 外的一次性腳本（09-16 的 ut-skill-smoke 本體就不在 repo）、
    執行時才決定的 session、用真的聊天視窗或 LINE 自測。
    取樣只認三種寫法：`session_id = <字串或 f-string>`、dict 的 "session_id" 鍵、呼叫的 `session_id=` 關鍵字參數；
    `.format()`、字串相加、先存進別的變數名再傳，都看不到（Grok 審查 Minor）。一支腳本若一個都取不到，這條會紅。
    """
    SCRIPTS = pathlib.Path(__file__).resolve().parents[1] / "scripts"
    WRITERS = {"run_ut_public_smoke.py", "verify_ut_ending_segment_final_closure.py"}
    # 字串裡有 /api/chat 但不產生 session、也不寫資料：入口探針送空 body，在驗證關卡就被 422 擋下。
    NON_WRITERS = {"daily_health_check.py"}
    # 動態片段一律代入一個完整的 uuid——最壞的情況：就算動態那段剛好長得像 randomUUID 也不能被當顧客。
    WORST_CASE = "3f1c2a9e-8b4d-4c7a-9e2f-1a2b3c4d5e6f"

    @staticmethod
    def _strings(tree):
        import ast
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                yield node.value

    def _session_samples(self, tree):
        import ast

        def render(value):
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                return value.value
            if isinstance(value, ast.JoinedStr):
                return "".join(part.value if isinstance(part, ast.Constant) else self.WORST_CASE
                               for part in value.values)
            return None

        samples = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "session_id":
                        samples.append(render(node.value))
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and key.value == "session_id":
                        samples.append(render(value))
            elif isinstance(node, ast.Call):
                # send_quick(..., session_id=f"...") 這種寫法（Grok 審查 Minor）
                for keyword in node.keywords:
                    if keyword.arg == "session_id":
                        samples.append(render(keyword.value))
        return [s for s in samples if s is not None]

    def test_every_script_that_hits_the_chat_endpoints_is_registered(self):
        import ast
        found = set()
        for path in self.SCRIPTS.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8-sig"))
            if any("/api/chat" in s for s in self._strings(tree)):
                found.add(path.relative_to(self.SCRIPTS).as_posix())
        self.assertEqual(found, self.WRITERS | self.NON_WRITERS)

    def test_writer_sessions_are_never_customer_shaped(self):
        import ast
        for name in sorted(self.WRITERS):
            tree = ast.parse((self.SCRIPTS / name).read_text(encoding="utf-8-sig"))
            samples = self._session_samples(tree)
            self.assertTrue(samples, f"{name}：找不到任何 session 產生處，這條契約就沒有在驗東西")
            for sample in samples:
                self.assertFalse(sample.startswith("web-"), (name, sample))
                self.assertFalse(hc.is_customer_web_session(sample), (name, sample))


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
