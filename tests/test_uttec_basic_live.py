"""Live regression for UTTEC's basic customer-service entry questions.

Run after importing data:
    python tests/test_uttec_basic_live.py
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
import uuid


BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://demo.example.com").rstrip("/")
QUESTIONS = (
    "請介紹一下公司",
    "請介紹一下商品",
    "你們賣什麼？",
    "我要怎麼買？",
    "這個要怎麼使用？",
    "售後服務怎麼辦？",
    "如何聯絡你們？",
)


def chat(question: str, tenant: str) -> str:
    payload = json.dumps(
        {
            "session_id": f"ut-basic-live-{uuid.uuid4().hex}",
            "message": question,
            "tenant": tenant,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{BASE_URL}/api/chat",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read().decode("utf-8")


def main() -> int:
    failures: list[str] = []
    for question in QUESTIONS:
        body = chat(question, "uttec")
        passed = "event: answer" in body and "event: handoff" not in body and "event: error" not in body
        print(f"{'PASS' if passed else 'FAIL'} allow｜{question}")
        if not passed:
            failures.append(f"allow failed: {question}\n{body}")

    deny = chat("測試", "uttec-does-not-exist")
    deny_passed = "event: error" in deny and "event: answer" not in deny
    print(f"{'PASS' if deny_passed else 'FAIL'} deny｜unknown tenant")
    if not deny_passed:
        failures.append(f"deny failed\n{deny}")

    if failures:
        print("\n".join(failures), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    import venv_guard  # 直接執行不經過 conftest.py，這道拒絕得自己補
    venv_guard.refuse_foreign_interpreter()
    raise SystemExit(main())
