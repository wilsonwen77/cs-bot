"""隔離活證用的假服務：只回 GET /health。

不是測試模組（檔名不以 test_ 開頭，pytest 不會收集）。用法：

    python tests/ut_app_autorecover_stub.py --host 127.0.0.1 --port 8769

只准綁 127.0.0.1，而且拒絕 8000：活證要證明救援會把「沒在聽的埠」拉起來，
用正式埠做這件事等於在正式站演練停機。
"""
from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FORBIDDEN_PORTS = {8000}


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - http.server 介面
        if self.path != "/health":
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps({"status": "ok", "stub": "ut-app-autorecover"}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.host != "127.0.0.1":
        print(f"STUB_REFUSED host={args.host}（只准 127.0.0.1）", file=sys.stderr)
        return 2
    if args.port in FORBIDDEN_PORTS:
        print(f"STUB_REFUSED port={args.port}（正式埠）", file=sys.stderr)
        return 2
    server = ThreadingHTTPServer((args.host, args.port), _HealthHandler)
    print(f"STUB_LISTENING {args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
