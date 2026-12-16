#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Public UT customer-service smoke test.

Read-only: sends customer-like messages to the public API and prints
pass/fail, latency, path, and short snippets. It does not modify production.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.parse
import urllib.request
import uuid
from urllib.error import HTTPError, URLError

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


BANNED_RE = re.compile(
    "抓您的語氣|標準問法|罐頭答案|對到尋易服務|再多說一點，我就能跟上|"
    "這題我還差一點點資料|怕答得不夠準確|"
    "不知道從哪裡開始也沒關係，點一下方選項|流程已結束，您可以繼續輸入問題"
)

ITEMS = [
    "哈囉你在線上嗎", "你好", "請問有人在嗎", "你是誰", "你吃飯了嗎",
    "你有睡飽嗎", "我今天好累", "我肚子餓", "我想聊天", "貓咪會不會偷偷開會",
    "人生的意義是什麼", "你怎麼一直不確定呢", "看來我選擇不多", "我可以問什麼",
    "產品", "我想知道你們的商品", "你們賣什麼", "介紹一下商品", "你們的商品賣得如何", "熱賣嗎",
    "請介紹一下公司", "尺寸有哪些", "鞋墊怎麼用", "怎安裝", "APP 下載", "android下載", "哪邊安裝",
    "可以看到活動軌跡嗎", "家人可以一起看位置嗎", "鞋墊可以水洗嗎", "會侵犯隱私嗎",
    "這是醫療器材嗎", "保證不會走失", "現在找不到人怎麼辦", "方案報價", "我想知道你們的方案",
    "家庭使用", "日照模組", "機構導入", "外出安全", "設備管理", "物流定位系統", "通路合作",
    "查詢訂單", "付款方式有哪些", "可以開發票嗎", "多久會到貨", "可以退貨嗎", "我傳照片可以嗎", "請轉人工",
]

MUST = {
    "你是誰": ["尋易"],
    "產品": ["AI 智慧定位鞋墊"],
    "我想知道你們的商品": ["AI 智慧定位鞋墊"],
    "你們賣什麼": ["AI 智慧定位鞋墊"],
    "介紹一下商品": ["AI 智慧定位鞋墊"],
    "你們的商品賣得如何": ["不會亂報"],
    "熱賣嗎": ["不會亂報"],
    "請介紹一下公司": ["UTTEC"],
    "尺寸有哪些": ["22", "28"],
    "鞋墊怎麼用": ["Ultra Tag"],
    "怎安裝": ["鞋墊"],
    "APP 下載": ["iOS", "Android"],
    "android下載": ["Android"],
    "哪邊安裝": ["鞋墊"],
    "可以看到活動軌跡嗎": ["軌跡"],
    "家人可以一起看位置嗎": ["多人"],
    "鞋墊可以水洗嗎": ["防潑水"],
    "會侵犯隱私嗎": ["同意"],
    "這是醫療器材嗎": ["醫療"],
    "保證不會走失": ["不能保證"],
    "現在找不到人怎麼辦": ["立刻"],
    "方案報價": ["家庭"],
    "我想知道你們的方案": ["家庭"],
    "家庭使用": ["失智"],
    "日照模組": ["日照"],
    "機構導入": ["機構"],
    "外出安全": ["外出"],
    "設備管理": ["設備"],
    "物流定位系統": ["物流"],
    "通路合作": ["合作"],
    "查詢訂單": ["訂單"],
    "付款方式有哪些": ["付款"],
    "可以開發票嗎": ["發票"],
    "多久會到貨": ["配送"],
    "可以退貨嗎": ["退貨"],
    "我傳照片可以嗎": ["不能辨識圖片"],
    "請轉人工": ["電話"],
}

AVOID = {
    "保證不會走失": ["先別慌"],
    "APP 下載": ["；Android]"],
    "android下載": ["；Android]"],
}

RATE_LIMIT_MARKERS = (
    "rate limit", "too many", "請稍後再試", "請稍等一下下", "訊息傳得有點快",
    "流量過大", "20 次"
)


class SmokeTransportError(RuntimeError):
    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(detail or kind)
        self.kind = kind


def http_json(url: str, timeout: int) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 UT-CS-Smoke/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        kind = "rate_limited" if exc.code == 429 or any(m in body.lower() for m in RATE_LIMIT_MARKERS) else "transport_error"
        raise SmokeTransportError(kind, f"HTTP {exc.code}: {body[:160]}") from exc
    except TimeoutError as exc:
        raise SmokeTransportError("timeout", str(exc)) from exc
    except URLError as exc:
        raise SmokeTransportError("transport_error", str(exc)) from exc
    if not isinstance(data, dict):
        raise SmokeTransportError("transport_error", "response is not an object")
    return data


def send_quick(base: str, tenant: str, message: str, session_id: str, timeout: int) -> dict:
    query = urllib.parse.urlencode({
        "tenant": tenant,
        "session_id": session_id,
        "message": message,
    })
    start = time.perf_counter()
    data = http_json(f"{base}/api/chat/quick?{query}", timeout)
    elapsed = int((time.perf_counter() - start) * 1000)
    model_used = str(data.get("model_used") or "")
    text = str(data.get("text") or "")
    rate_limited = model_used in {"rate-limited", "rate_limited"} or any(m in text.lower() for m in RATE_LIMIT_MARKERS)
    return {"hit": bool(data.get("hit")), "text": text, "ms": elapsed, "path": "quick", "rate_limited": rate_limited}


def send_full(base: str, tenant: str, message: str, session_id: str, timeout: int) -> dict:
    body = json.dumps({"tenant": tenant, "session_id": session_id, "message": message}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/api/chat",
        data=body,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "Mozilla/5.0 UT-CS-Smoke/1.0",
        },
        method="POST",
    )
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        kind = "rate_limited" if exc.code == 429 or any(m in body.lower() for m in RATE_LIMIT_MARKERS) else "transport_error"
        raise SmokeTransportError(kind, f"HTTP {exc.code}: {body[:160]}") from exc
    except TimeoutError as exc:
        raise SmokeTransportError("timeout", str(exc)) from exc
    except URLError as exc:
        raise SmokeTransportError("transport_error", str(exc)) from exc
    elapsed = int((time.perf_counter() - start) * 1000)
    texts: list[str] = []
    for match in re.finditer(r"event: (?:answer|handoff|error)\s+data: (?P<json>\{[^\r\n]+\})", raw):
        try:
            texts.append(str(json.loads(match.group("json")).get("text") or ""))
        except json.JSONDecodeError:
            pass
    text = "\n".join(texts)
    return {"hit": True, "text": text, "ms": elapsed, "path": "full", "rate_limited": any(m in text.lower() for m in RATE_LIMIT_MARKERS)}


def evaluate(message: str, text: str) -> tuple[bool, list[str]]:
    issues: list[str] = []
    if len(text) < 4:
        issues.append("empty")
    if BANNED_RE.search(text):
        issues.append("banned")
    for needle in MUST.get(message, []):
        if needle not in text:
            issues.append(f"missing:{needle}")
    for bad in AVOID.get(message, []):
        if bad in text:
            issues.append(f"avoid:{bad}")
    return not issues, issues


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="https://demo.example.com")
    parser.add_argument("--tenant", default="uttec")
    parser.add_argument("--timeout-sec", type=int, default=45)
    parser.add_argument("--interval-ms", type=int, default=3200, help="wait between requests; use 0 only for local tests")
    parser.add_argument("--batch-size", type=int, default=20, help="pause after this many requests")
    parser.add_argument("--batch-wait-sec", type=float, default=60, help="pause between batches")
    parser.add_argument("--json", action="store_true", help="print JSON rows only")
    args = parser.parse_args()

    health = http_json(f"{args.base_url}/health", args.timeout_sec)
    if health.get("status") != "ok":
        raise RuntimeError(f"health failed: {health}")

    rows = []
    for index, message in enumerate(ITEMS, start=1):
        session_id = f"ut-repo-smoke-{index}-{uuid.uuid4().hex}"
        if index > 1 and args.interval_ms > 0:
            time.sleep(args.interval_ms / 1000)
        if args.batch_size > 0 and index > 1 and (index - 1) % args.batch_size == 0 and args.batch_wait_sec > 0:
            time.sleep(args.batch_wait_sec)
        category = "quality"
        try:
            result = send_quick(args.base_url, args.tenant, message, session_id, args.timeout_sec)
            if result.get("rate_limited"):
                category = "rate_limited"
            elif not result["hit"]:
                result = send_full(args.base_url, args.tenant, message, session_id, args.timeout_sec)
                category = "rate_limited" if result.get("rate_limited") else "quality"
            ok, issues = evaluate(message, result["text"]) if category == "quality" else (False, [category])
        except SmokeTransportError as exc:
            result = {"text": "", "ms": 0, "path": "error"}
            category = exc.kind
            ok, issues = False, [category]
        rows.append({
            "no": index,
            "message": message,
            "ok": ok,
            "ms": result["ms"],
            "path": result["path"],
            "issues": ",".join(issues),
            "category": category,
            "snippet": result["text"][:90].replace("\r", " ").replace("\n", " / "),
        })

    passed = sum(1 for row in rows if row["ok"])
    failed = len(rows) - passed
    rate_limited = sum(1 for row in rows if row["category"] == "rate_limited")
    transport_error = sum(1 for row in rows if row["category"] == "transport_error")
    timeout = sum(1 for row in rows if row["category"] == "timeout")
    quality_fail = sum(1 for row in rows if row["category"] == "quality" and not row["ok"])
    latencies = sorted(row["ms"] for row in rows)
    p95_index = min(len(latencies) - 1, max(0, int(len(latencies) * 0.95 + 0.999) - 1))
    summary = {
        "total": len(rows),
        "pass": passed,
        "fail": failed,
        "quality_fail": quality_fail,
        "rate_limited": rate_limited,
        "transport_error": transport_error,
        "timeout": timeout,
        "avg_ms": round(sum(latencies) / len(latencies), 1),
        "p95_ms": latencies[p95_index],
        "max_ms": max(latencies),
    }

    if args.json:
        print(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=2))
    else:
        for row in rows:
            status = "PASS" if row["ok"] else row["category"].upper()
            print(f"{row['no']:02d} {status:4} {row['ms']:5}ms {row['path']:5} {row['message']} :: {row['issues']} :: {row['snippet']}")
        print(json.dumps(summary, ensure_ascii=False))
    return 0 if failed == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
