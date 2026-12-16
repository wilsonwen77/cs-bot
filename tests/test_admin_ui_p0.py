"""Task-linked, dependency-free checks for the UT workbench P0 UI contract."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ADMIN = ROOT / "app" / "admin.py"


def _source() -> str:
    return ADMIN.read_text(encoding="utf-8")


def test_workbench_has_semantic_heading_and_scope_guidance():
    source = _source()
    assert '<h1>線上客服工作台</h1>' in source
    assert 'class="wb-scope"' in source
    # 2026-10-06 ① 標題縮一行：scope 精簡成「全部可管理品牌」、原 wb-context 長導引與
    # 「統計涵蓋…」句移除；處理順序／服務姿態改收進標題列「?」彈出（wb-help）。
    assert "全部可管理品牌" in source
    assert 'aria-label="目前工單範圍"' in source
    assert 'class="wb-help"' in source
    assert "處理順序" in source
    assert 'aria-label="服務品牌"' in source
    assert 'id="agent-presence-select" aria-label="客服狀態"' in source


def test_primary_navigation_and_alert_control_have_touch_target_contract():
    source = _source()
    assert ".nav-group a,.sidebar a.nav-home{min-height:44px;display:flex;align-items:center}" in source
    assert ".nav-toggle{display:none" in source and "min-height:44px" in source
    assert "#alert-sound-toggle" in source
    assert "min-width:44px;min-height:44px" in source
    assert ".wb-toolbar .actions a.pill{min-height:44px" in source


def test_ui_p0_does_not_change_runtime_or_external_integration_contract():
    source = _source()
    # This P0 is intentionally a server-rendered presentation change only.
    assert "線上客服工作台" in source
    assert "handoff-live-alert" in source
    assert "id=\"enable-voice\"" in source


def test_right_rail_uses_compact_vertical_spacing_without_removing_content():
    source = _source()
    # 2026-10-06 ②③：在線同事併進頁籤列（wb-roster）、處理順序改成標題列「?」彈出（wb-help）——
    # 右側兩張大 aside（wb-posture／wb-guide）收掉，但內容沒有被移除、只是搬家。
    # 用不綁引號風格的子字串比對（原始碼 f-string 單雙引號混用）。
    assert "wb-roster" in source
    assert "在線同事：" in source
    assert "wb-help" in source
    assert "先接手等待最久或需求最清楚的顧客。" in source
    assert "服務姿態" in source
