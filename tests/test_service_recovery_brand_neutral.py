"""守門：服務恢復 prompt 的自稱不得寫死特定品牌。

2026-11/12 發現 SERVICE_RECOVERY_PROMPT 寫死「尋易客服小幫手」與「帶回尋易服務」，
非 uttec 品牌掉進這條兜底路徑時會自稱錯品牌。改成中性後，品牌名由 chat_core
的「目前品牌：{brand}」append 提供（見 app/chat_core.py _service_recovery）。
這個測試防止有人把寫死的品牌名改回去。
"""
from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.prompts import SERVICE_RECOVERY_PROMPT  # noqa: E402


def test_self_intro_is_brand_neutral():
    assert "尋易客服小幫手" not in SERVICE_RECOVERY_PROMPT, (
        "服務恢復 prompt 的自稱又被寫死成尋易了；非 uttec 品牌會自稱錯品牌")
    assert "這個品牌" in SERVICE_RECOVERY_PROMPT


def test_chitchat_redirect_is_brand_neutral():
    assert "帶回尋易服務" not in SERVICE_RECOVERY_PROMPT
    assert "帶回本品牌的服務" in SERVICE_RECOVERY_PROMPT
