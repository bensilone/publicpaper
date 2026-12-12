"""Identity normalization. Two records are the same study when any id matches."""

from __future__ import annotations

import re

from publicpapers.checks.references import norm_doi
from publicpapers.intake.fetch import PMCID_RE

_PMID_RE = re.compile(r"\d{1,9}")
_PMC_RE = re.compile(r"PMC\d+", re.I)


def clean_doi(value: str | None) -> str | None:
    text = norm_doi(value)
    if not text or not text.startswith("10."):
        return None
    return text


def clean_pmcid(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    match = _PMC_RE.search(text)
    if match:
        text = match.group(0)
    text = text.upper()
    if text.isdigit():
        text = "PMC" + text
    if not PMCID_RE.match(text):
        return None
    return text


def clean_pmid(value: str | None) -> str | None:
    if value is None:
        return None
    match = _PMID_RE.search(str(value))
    if not match:
        return None
    number = str(int(match.group(0)))
    if number == "0":
        return None
    return number


def same_study(
    left: tuple[str | None, str | None, str | None],
    right: tuple[str | None, str | None, str | None],
) -> bool:
    """True when DOI, PMCID, or PMID is present on both sides and equal."""
    for item, other in zip(left, right, strict=True):
        if item and other and item == other:
            return True
    return False
