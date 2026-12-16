"""Conservative normalization for short customer-service input.

Only repair a typo when its surrounding words make the intended phrase clear.
Broad edit-distance correction is deliberately avoided because product names,
people's names, and order identifiers must remain untouched.
"""
from __future__ import annotations

import re
import unicodedata


_CONTEXTUAL_REPAIRS = (
    (re.compile(r"我像(?=知道|了解|詢問|問|看看)"), "我想"),
    (re.compile(r"安著(?=版|手機|系統|app|APP|下載|載點|連結|$)"), "安卓"),
    (re.compile(r"(?<=下載)連節|連節(?=在哪|給我|下載)"), "連結"),
)


def normalize_basic_input(text: str) -> str:
    value = unicodedata.normalize("NFKC", text).strip()
    for pattern, replacement in _CONTEXTUAL_REPAIRS:
        value = pattern.sub(replacement, value)
    return value
