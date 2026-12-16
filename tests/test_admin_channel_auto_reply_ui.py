"""Admin UI 頁的最小測試 (團隊 2026-11-20 ut-channel-auto-reply-20261118)."""
from __future__ import annotations

from app.admin_channel_auto_reply import _PAGE_HTML, router


class TestRouterShape:
    def test_ui_routes_registered(self):
        paths = {r.path for r in router.routes}
        # 既有 API
        assert "/admin/tenants/{tenant_id}/auto-reply" in paths
        # 新 UI
        assert "/admin/channel-auto-reply" in paths
        assert "/admin/channel-auto-reply/tenants" in paths

    def test_patch_endpoint_is_patch(self):
        matched = [r for r in router.routes
                   if r.path == "/admin/tenants/{tenant_id}/auto-reply"]
        assert matched, "PATCH endpoint missing"
        patch_methods = [m for r in matched for m in getattr(r, "methods", set())]
        assert "PATCH" in patch_methods
        assert "GET" in patch_methods

    def test_ui_page_is_get_only(self):
        matched = [r for r in router.routes if r.path == "/admin/channel-auto-reply"]
        assert matched
        for r in matched:
            assert r.methods == {"GET"}, f"UI page must be GET only, got {r.methods}"


class TestPageHtmlShape:
    def test_has_title(self):
        assert "<title>" in _PAGE_HTML
        assert "自動回覆" in _PAGE_HTML

    def test_fetches_tenants_list(self):
        # UI 必須呼 tenants list endpoint
        assert "/admin/channel-auto-reply/tenants" in _PAGE_HTML

    def test_patch_endpoint_wired(self):
        # 切換動作走 PATCH /admin/tenants/{id}/auto-reply
        assert "PATCH" in _PAGE_HTML
        assert "/admin/tenants/" in _PAGE_HTML
        assert "/auto-reply" in _PAGE_HTML

    def test_handles_both_channels(self):
        assert "'line'" in _PAGE_HTML or '"line"' in _PAGE_HTML
        assert "'web'" in _PAGE_HTML or '"web"' in _PAGE_HTML

    def test_escapes_html_in_tenant_name(self):
        """守向後相容：tenant.name 若含 HTML 特殊字元、必須被 escape"""
        assert "escapeHtml" in _PAGE_HTML
        # 故意違規實測：如果有人改成直接插 name 而不 escape、下一行會 FAIL
        assert "innerHTML" in _PAGE_HTML and "escapeHtml(t.name)" in _PAGE_HTML, \
            "tenant.name must be escaped before injecting into innerHTML"
