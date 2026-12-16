"""管理介面輸入邊界的離線測試，不需資料庫或外部 API。"""
from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.admin import _normalize_origins, _valid_slug  # noqa: E402


def test_slug_validation():
    assert _valid_slug("fit-notes")
    assert _valid_slug("service2")
    assert not _valid_slug("Fit Notes")
    assert not _valid_slug("../other")
    assert not _valid_slug("")


def test_origin_normalization():
    assert _normalize_origins("https://www.example.com, https://shop.example.com/") == [
        "https://www.example.com",
        "https://shop.example.com",
    ]
    assert _normalize_origins("javascript:alert(1), example.com") == []
    assert _normalize_origins("http://localhost:3000") == ["http://localhost:3000"]
