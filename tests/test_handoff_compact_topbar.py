"""工單工作台頂部密度的行為契約。

這裡真的呼叫工作台 handler 產生 HTML；避免只檢查註解或一段沒有被頁面使用的 CSS。
"""
from __future__ import annotations

import re

from app import admin
from test_workbench_behaviour import FakeConn, _render_with_conn


def _render_empty_workbench() -> str:
    return _render_with_conn(FakeConn([]))


def test_page_class_is_opt_in_and_cannot_escape_the_body_attribute():
    ordinary = admin._page("一般頁", "內容").body.decode("utf-8")
    scoped = admin._page(
        "工作台", "內容", page_class='workbench-page\" onload=\"boom'
    ).body.decode("utf-8")

    assert "<body>" in ordinary
    assert '<body class="workbench-page&quot; onload=&quot;boom">' in scoped
    assert '<body class="workbench-page" onload="boom">' not in scoped


def test_handoff_page_renders_metrics_and_labelled_icon_controls():
    page = _render_empty_workbench()

    assert '<body class="workbench-page">' in page
    command = re.search(r'<div class="wb-commandbar">(.*?)</div>\s*<input', page, re.S)
    assert command is not None
    markup = command.group(1)
    assert 'class="card wb-topbar"' in markup
    assert "class='wb-toolbar'" in markup
    assert 'class="wb-signal"' in markup

    for anchor in ("等待接手", "我正在處理", "尚未結案", "最近已完成"):
        assert anchor in markup
    for anchor in (
        "class='wb-icon-menu wb-status-menu'",
        "aria-label='篩選工單狀態'",
        "class='wb-icon-menu wb-source-menu'",
        "aria-label='篩選工單來源'",
        "class='wb-icon-link wb-advanced-search'",
        "aria-label='跨時間搜尋工單、顧客名單'",
        "class='wb-icon-menu wb-roster-menu'",
        "aria-label='查看在線同事'",
        'class="wb-settings"',
        'class="wb-help"',
    ):
        assert anchor in markup
    assert ">進階搜尋 →</a>" not in markup
    assert "<svg" in markup


def test_desktop_rows_are_44px_sticky_and_empty_alert_has_zero_height():
    page = _render_empty_workbench()
    desktop = re.search(
        r"/\* handoff compact topbar \*/\s*@media\(min-width:1101px\)\{(.*?)\n\}",
        page,
        re.S,
    )

    assert desktop is not None
    css = desktop.group(1)
    assert "body.workbench-page header{" in css
    assert "height:44px" in css
    assert "top:0" in css
    assert "body.workbench-page .wb-commandbar{" in css
    assert "top:44px" in css
    assert "min-height:44px" in css
    assert ".wb-kpi .stat span{display:none}" not in page


def test_narrow_screen_touch_targets_keep_the_existing_44px_minimum():
    page = _render_empty_workbench()
    base_icon_css = page.split("/* handoff compact topbar */", 1)[0]

    assert ".wb-toolbar .actions a.pill{min-height:44px" in page
    assert "@media(max-width:1100px)" in page
    assert "body.workbench-page .wb-commandbar .wb-title{" in base_icon_css
    assert "body.workbench-page .wb-commandbar .wb-scope{display:none}" in base_icon_css
    assert "body.workbench-page .workbench-alert:empty{display:none}" in base_icon_css
    assert "body.workbench-page .wb-signal{flex:0 0 auto" in base_icon_css
    assert "body.workbench-page .workbench-alert:not(:empty){width:30px;height:30px" in base_icon_css
    assert (
        "body.workbench-page .wb-settings>summary,"
        "body.workbench-page .wb-help>summary{width:44px!important;height:44px!important}" in page
    )
    assert "body.workbench-page .wb-icon-menu>summary," in page
    assert "body.workbench-page .wb-icon-link{width:44px!important;height:44px!important" in page
    assert (
        "body.workbench-page .wb-source-options .srcbtn{min-height:44px" in page
    )
