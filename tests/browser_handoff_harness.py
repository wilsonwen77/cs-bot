# -*- coding: utf-8 -*-
"""Loopback-only browser fixture for the UT handoff UI; no production DB or secrets."""
from __future__ import annotations

import json
import pathlib
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_workbench_behaviour import FakeConn, _render_with_conn, make_row  # noqa: E402

HOST = "127.0.0.1"
PORT = 8765
MODE = "ut-old"

QA_PANEL = r"""
<aside id="qa-fixture" style="position:fixed;right:8px;bottom:8px;z-index:99;background:#fff;
border:2px solid #163c69;border-radius:10px;padding:8px;max-width:280px;font:13px sans-serif">
<b>隔離瀏覽器驗收（假資料）</b><br>
<span id="qa-mode">模式：ut-old</span><br>
<span id="qa-audio">音符 0｜語音 0｜Audio 尚未啟用</span><br>
<button type="button" onclick="qaMode('fit-only')">僅他牌新單</button>
<button type="button" onclick="qaMode('ut-new')">尋易新單</button>
<button type="button" onclick="qaMode('ut-assigned')">近期轉派</button>
</aside>
<script>
window.__qaStarts = 0; window.__qaVoices = 0; window.__qaAudioState = '尚未啟用';
window.qaRefresh = function() {
  const el = document.getElementById('qa-audio');
  if (el) el.textContent = '音符 ' + window.__qaStarts + '｜語音 ' +
    window.__qaVoices + '｜Audio ' + window.__qaAudioState;
};
window.qaMode = async function(mode) {
  await fetch('/qa/set?mode=' + encodeURIComponent(mode));
  document.getElementById('qa-mode').textContent = '模式：' + mode;
  await csbotAlertPoll();
};
const QA_NativeAudio = window.AudioContext || window.webkitAudioContext;
if (QA_NativeAudio) {
  const QA_oldCreate = QA_NativeAudio.prototype.createOscillator;
  QA_NativeAudio.prototype.createOscillator = function() {
    const osc = QA_oldCreate.call(this);
    const originalStart = osc.start.bind(osc);
    osc.start = function(...args) {
      window.__qaStarts++;
      window.__qaAudioState = osc.context ? osc.context.state : 'running';
      window.qaRefresh();
      return originalStart(...args);
    };
    return osc;
  };
}
if (window.speechSynthesis) {
  const QA_oldSpeak = speechSynthesis.speak.bind(speechSynthesis);
  speechSynthesis.speak = function(utterance) {
    window.__qaVoices++;
    window.qaRefresh();
    return QA_oldSpeak(utterance);
  };
}
</script>
"""


def fake_page(page: str = "1", status: str = "") -> bytes:
    row = make_row(0, hours_ago=1)
    row["transcript"] = (
        "顧客：想了解定位鞋墊給長輩使用\n"
        "智能客服：可以的，我先幫您整理需求。\n"
        "顧客：也想知道日照方案\n"
    )
    rows = ([make_row(i, hours_ago=1) for i in range(21)]
            if page == "2" else [row])
    html = _render_with_conn(FakeConn(rows), page=page, status=status).replace(
        "</body>", QA_PANEL + "</body>")
    return html.encode("utf-8")


def counts(tenant: str) -> dict:
    now = int(time.time())
    selected = tenant == "uttec"
    if MODE == "fit-only":
        global_count, ut_count, ut_id, ut_latest, assignment = 1, 0, 0, 0, 0
    elif MODE == "ut-new":
        global_count, ut_count, ut_id, ut_latest, assignment = 2, 1, 1001, now, 0
    elif MODE == "ut-assigned":
        global_count, ut_count, ut_id, ut_latest, assignment = 2, 1, 1000, now - 500, now
    else:
        global_count, ut_count, ut_id, ut_latest, assignment = 2, 1, 1000, now - 500, 0
    return {
        "server_now": now,
        "open_count": global_count, "max_id": max(ut_id, 2000), "oldest_minutes": 12,
        "alert_open_count": ut_count if selected else global_count,
        "alert_max_id": ut_id if selected else max(ut_id, 2000),
        "alert_oldest_minutes": 3 if ut_count else 0,
        "alert_latest_created_at": ut_latest if selected else now - 500,
        "my_assigned_at": assignment if selected else 0,
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass  # No browser headers, cookies or test content in terminal output.

    def send_json(self, value: dict, status: int = 200):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        global MODE
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if url.path in {"/", "/admin/handoffs"}:
            page = query.get("page", ["1"])[0]
            body = fake_page(page if page in {"1", "2"} else "1",
                             query.get("status", [""])[0])
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif url.path == "/admin/presence/tenants":
            self.send_json({"tenants": [{"slug": "uttec", "name": "尋易"},
                                        {"slug": "fit-notes", "name": "Fit-Notes"}]})
        elif url.path == "/admin/handoffs/open-count":
            self.send_json(counts(query.get("tenant", [""])[0]))
        elif url.path == "/qa/set":
            mode = query.get("mode", [""])[0]
            if mode not in {"ut-old", "fit-only", "ut-new", "ut-assigned"}:
                self.send_json({"error": "mode forbidden"}, 400)
                return
            MODE = mode
            self.send_json({"mode": MODE})
        elif url.path in {"/admin/conversations/500", "/admin/conversations/520"}:
            proposed = query.get("return_to", [""])[0]
            back = (proposed if proposed.startswith("/admin/handoffs?page=")
                    and "\\" not in proposed and "\n" not in proposed
                    else "/admin/conversations")
            body = ("<!doctype html><html lang='zh-Hant'><meta charset='utf-8'>"
                    "<title>完整對話・隔離測試</title><body><h1>完整對話・假資料</h1>"
                    f"<a href='{back}'>← 回人工工單</a>"
                    "<p>顧客：想了解定位鞋墊給長輩使用</p>"
                    "<p>智能客服：可以的，我先幫您整理需求。</p>"
                    "<p>顧客：也想知道日照方案</p></body></html>").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_json({"error": "not a fixture route"}, 404)

    def do_POST(self):
        if urlsplit(self.path).path == "/admin/presence/heartbeat":
            length = min(int(self.headers.get("Content-Length", "0")), 1024)
            data = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
            if data.get("tenant", [""])[0] not in {"uttec", "fit-notes"}:
                self.send_json({"error": "tenant not selected"}, 400)
            else:
                self.send_json({"last_seen_at": "2026-09-15T09:00:00Z"})
        else:
            self.send_json({"error": "writes disabled"}, 405)


if __name__ == "__main__":
    print(f"UT browser-only fake fixture at http://{HOST}:{PORT}/admin/handoffs", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
