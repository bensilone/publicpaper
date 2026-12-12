"""Run the deterministic check implied by an extraction."""

from __future__ import annotations

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.grim import grim_result
from publicpapers.checks.grimmer import grimmer_result
from publicpapers.checks.pvalues import pvalue_result
from publicpapers.checks.references import ResolvedWork, reference_result
from publicpapers.labels import NOT_APPLICABLE

_CHECKS = {"grim", "grimmer", "pvalue", "reference"}


def infer_check(extraction: dict, item_kind: str | None = None) -> str:
    named = extraction.get("check")
    if isinstance(named, str) and named.strip().lower() in _CHECKS:
        return named.strip().lower()
    if item_kind == "reference" or extraction.get("doi") or extraction.get("title"):
        return "reference"
    if extraction.get("test") or extraction.get("statistic") or extraction.get("p"):
        return "pvalue"
    if extraction.get("mean") and extraction.get("sd"):
        return "grimmer"
    if extraction.get("mean"):
        return "grim"
    raise ExtractionError("incomplete")


def run_check(
    extraction: dict,
    *,
    item_kind: str | None = None,
    work: ResolvedWork | None = None,
) -> tuple[str, dict]:
    if not isinstance(extraction, dict):
        raise ExtractionError("incomplete")
    kind = infer_check(extraction, item_kind)
    if kind == "grim":
        return grim_result(extraction)
    if kind == "grimmer":
        return grimmer_result(extraction)
    if kind == "pvalue":
        return pvalue_result(extraction)
    if kind == "reference":
        return reference_result(extraction, work)
    return NOT_APPLICABLE, {"check": kind, "reason": "not_integer_data"}
