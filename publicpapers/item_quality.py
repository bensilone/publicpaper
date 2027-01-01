"""Detect stored items whose text is too incomplete to assign."""

from __future__ import annotations

import re

from publicpapers.intake.jats import (
    _MALFORMED_P,
    _TRUNCATED_P,
    _table_has_body,
    reference_is_assignable,
)
from publicpapers.models import Item

_EMPTY_REF = re.compile(r"\(\s*\)|\[\s*\]")
_TRUNCATED_NUMBER = re.compile(r"(?:[pP]\s*)?[<>=≤≥]\s*\d+\.\s*$")


def incomplete_reason(kind: str, text: str | None) -> str | None:
    """None when the item can be assigned. Otherwise a short reason."""
    cleaned = (text or "").strip()
    if not cleaned:
        return "empty"
    if _EMPTY_REF.search(cleaned):
        return "empty_reference"
    if kind == "table" and not _table_has_body(cleaned):
        return "caption_only_table"
    if kind == "reference" and not reference_is_assignable(cleaned):
        return "untitled_reference"
    if kind in {"statistic", "table"}:
        if _TRUNCATED_P.search(cleaned) or _TRUNCATED_NUMBER.search(cleaned):
            return "truncated_number"
        if _MALFORMED_P.search(cleaned):
            return "malformed_p_value"
        if re.search(r"\b[pP]\s*[<>=≤≥]\s*\d+\.\s+\d+", cleaned):
            return "split_decimal"
    return None


def item_is_complete(item: Item) -> bool:
    if item.is_hidden_test:
        return bool((item.text or "").strip())
    return incomplete_reason(item.kind, item.text) is None
