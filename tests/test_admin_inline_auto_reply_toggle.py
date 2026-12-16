"""團隊 2026-11-20 ut-channel-auto-reply-20261118: admin.py LINE 區塊 inline toggle。

因為 admin.py 的 render 函數是回傳 HTML 字串 + 依賴整個 app 啟動（fixtures、
auth、db 連線），直接端到端跑太重；本測試用檔案層字串斷言守住關鍵不變量：
JS helper 存在、計算變數存在、toggle UI 掛在 LINE section 內、預設 True 不改。
"""
from __future__ import annotations

from pathlib import Path

import pytest

ADMIN_SRC = Path(__file__).parent.parent / "app" / "admin.py"


@pytest.fixture(scope="module")
def admin_text() -> str:
    return ADMIN_SRC.read_text(encoding="utf-8")


class TestJSHelper:
    def test_js_function_exists(self, admin_text):
        assert "function csbotToggleAutoReply" in admin_text

    def test_js_calls_patch_endpoint(self, admin_text):
        assert "/admin/tenants/' + id + '/auto-reply'" in admin_text
        assert "method: 'PATCH'" in admin_text

    def test_js_reverts_checkbox_on_failure(self, admin_text):
        assert "cb.checked = !next" in admin_text


class TestComputedVars:
    def test_vars_in_block_fn(self, admin_text):
        assert "ar_line_on" in admin_text
        assert "ar_line_checked" in admin_text
        assert "ar_line_label" in admin_text

    def test_backward_compat_default_true(self, admin_text):
        """故意違規實測：如果有人改成預設 False、既有所有品牌的 LINE 會意外關 AI。"""
        assert (
            "ar_line_on = True if _ar_line_val is None else bool(_ar_line_val)"
            in admin_text
        ), (
            "default must be True (backward compat); if this flips to False, "
            "every existing brand with no auto_reply.line setting silently loses LINE AI reply"
        )


class TestToggleInLineSection:
    def test_toggle_inside_line_block(self, admin_text):
        idx_line_start = admin_text.find('<h2 style="margin-top:18px">LINE 官方帳號</h2>')
        assert idx_line_start > 0, "LINE 官方帳號 h2 not found"
        idx_next_section = admin_text.find('<h2 style="margin-top:20px">網站嵌入碼</h2>', idx_line_start)
        assert idx_next_section > 0, "next <h2> 網站嵌入碼 not found"
        idx_toggle = admin_text.find("ar-line-{r['id']}", idx_line_start)
        assert idx_toggle > 0, "toggle anchor not found"
        assert idx_toggle < idx_next_section, (
            "toggle must live inside the LINE 官方帳號 section, before 網站嵌入碼"
        )

    def test_toggle_wired_to_js(self, admin_text):
        assert "csbotToggleAutoReply({r['id']}, 'line', this" in admin_text
