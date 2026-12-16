"""團隊 2026-11-20：AGENT_SESSION_INVALID 的人話提示改成「動作優先」。

守兩件事：
  1. 新文案到位（選品牌 → 切在線 → 重做），舊的長句不再出現。
  2. 括號內的 code 標記保留——現場截圖回報時靠它對 log，拿掉就斷線索（故意違規守門）。

為什麼讀檔而不是 import app.admin：source 工作樹目前掛著 Wave 8 P2 未提交改動，
`import app.admin` 會沿 line_channel → handoff_flow 撞到 runtime 才有的符號
（start_contact_flow）。字串層斷言跟 test_admin_inline_auto_reply_toggle.py 同一套路；
Wave 8 P2 收尾後可改回 import 真值。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ADMIN_SRC = Path(__file__).resolve().parents[1] / "app" / "admin.py"

NEW_TEXT = "請先選擇品牌，再把「客服狀態」切成「在線」，然後重新操作。（AGENT_SESSION_INVALID）"
OLD_FRAGMENT = "找不到您的客服工作階段（可能已過期或還沒上線）"


def _help_text(src: str, code: str) -> str:
    """抽 CLAIM_FAILURE_HELP 裡 `"<code>":` 之後、到第一個逗號為止的相鄰字串常數並合併。"""
    pat = re.compile(
        r'"%s":\s*\n((?:[ \t]*"[^"\n]*"[ \t]*\n)*?[ \t]*"[^"\n]*"),' % re.escape(code)
    )
    m = pat.search(src)
    assert m, f"{code} entry not found in admin.py"
    return "".join(re.findall(r'"([^"\n]*)"', m.group(1)))


@pytest.fixture(scope="module")
def session_invalid_text() -> str:
    return _help_text(ADMIN_SRC.read_text(encoding="utf-8"), "AGENT_SESSION_INVALID")


def test_session_invalid_help_is_action_first(session_invalid_text):
    assert session_invalid_text == NEW_TEXT


def test_old_long_copy_is_gone(session_invalid_text):
    assert OLD_FRAGMENT not in session_invalid_text


def test_code_tag_kept_for_debugging(session_invalid_text):
    assert session_invalid_text.endswith("（AGENT_SESSION_INVALID）"), (
        "keep the code tag at the end; support staff paste this text when reporting, "
        "and ops greps the log by it"
    )


def test_action_order_brand_before_online(session_invalid_text):
    assert session_invalid_text.index("選擇品牌") < session_invalid_text.index("「在線」"), (
        "brand must come before online: switching online without a brand selected is the "
        "exact mistake 團隊 hit on 2026-11-20"
    )


def test_extractor_does_not_bleed_into_next_key():
    """守住抽取器本身：不能把下一個 key（AGENT_SESSION_MISMATCH）吃進來。"""
    src = ADMIN_SRC.read_text(encoding="utf-8")
    assert "AGENT_SESSION_MISMATCH" not in _help_text(src, "AGENT_SESSION_INVALID")
