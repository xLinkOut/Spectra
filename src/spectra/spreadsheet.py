"""Neutralize text that a spreadsheet would run as a formula."""

from __future__ import annotations

import re
from typing import Any

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")
_NUMBER_RE = re.compile(r"[+-]?\d+(?:[.,]\d+)?")


def spreadsheet_safe(value: Any) -> Any:
    """Prefix formula-like text with an apostrophe; keep numbers unchanged."""
    if not isinstance(value, str):
        return value
    if not value.lstrip(" ").startswith(_FORMULA_PREFIXES) or _NUMBER_RE.fullmatch(value):
        return value
    return f"'{value}"
