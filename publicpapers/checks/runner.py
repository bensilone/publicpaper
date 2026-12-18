"""Run the deterministic check implied by an extraction."""

from __future__ import annotations

from publicpapers.checks.counts import flow_result, pct_result
from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.grim import grim_result
from publicpapers.checks.grimmer import grimmer_result
from publicpapers.checks.pvalues import pvalue_result
from publicpapers.checks.ratio import ratio_result
from publicpapers.checks.references import ResolvedWork, reference_result
from publicpapers.checks.regression import regression_result
from publicpapers.checks.rng.result import rng_result
from publicpapers.checks.stars import stars_result
from publicpapers.labels import NOT_APPLICABLE

_CHECKS = {
    "grim",
    "grimmer",
    "pvalue",
    "reference",
    "rng_match",
    "pct_count",
    "flow_count",
    "regression_row",
    "ratio_ci",
    "sig_stars",
    "effect_ci",
    "arm_sum",
    "pooled_effect",
    "diagnostic",
    "f1",
    "segmentation",
    "trial_registry",
    "editorial_notice",
    "sheet_pattern",
    "code_consistency",
    "not_applicable",
    "none",
}
_INCOMPLETE = (
    "The extraction is incomplete. Send the grim, grimmer, pvalue, rng_match, "
    "pct_count, flow_count, regression_row, ratio_ci, sig_stars, effect_ci, "
    "arm_sum, pooled_effect, diagnostic, f1, segmentation, trial_registry, "
    "editorial_notice, sheet_pattern, or reference "
    "fields from join.txt, or {\"check\":\"not_applicable\",\"reason\":\"...\"} "
    "when the snippet has nothing those checks can recompute."
)


def infer_check(extraction: dict, item_kind: str | None = None) -> str:
    named = extraction.get("check")
    if isinstance(named, str) and named.strip().lower() in _CHECKS:
        kind = named.strip().lower()
        return "not_applicable" if kind == "none" else kind
    if item_kind in {"question_extraction", "discovery", "reproduction"}:
        return item_kind
    if item_kind == "code_consistency":
        return "code_consistency"
    if item_kind == "reference" or extraction.get("doi") or extraction.get("title"):
        return "reference"
    if extraction.get("test") or extraction.get("statistic") or extraction.get("p"):
        return "pvalue"
    if extraction.get("mean") and extraction.get("sd"):
        return "grimmer"
    if extraction.get("mean"):
        return "grim"
    raise ExtractionError("incomplete", _INCOMPLETE)


def run_check(
    extraction: dict,
    *,
    item_kind: str | None = None,
    work: ResolvedWork | None = None,
    quote: str | None = None,
    item_text: str | None = None,
    client=None,
    paper_doi: str | None = None,
) -> tuple[str, dict]:
    if not isinstance(extraction, dict):
        raise ExtractionError("incomplete", _INCOMPLETE)
    kind = infer_check(extraction, item_kind)
    if kind == "not_applicable":
        reason = extraction.get("reason")
        if reason is None:
            reason = ""
        if not isinstance(reason, str):
            raise ExtractionError("bad_reason", "reason must be a string, or omit it.")
        return NOT_APPLICABLE, {"check": "not_applicable", "reason": reason.strip() or "nothing_checkable"}
    if kind == "grim":
        return grim_result(extraction)
    if kind == "grimmer":
        return grimmer_result(extraction)
    if kind == "pvalue":
        return pvalue_result(extraction)
    if kind == "reference":
        return reference_result(extraction, work, quote=quote, citation=item_text)
    if kind == "rng_match":
        return rng_result(extraction, item_kind=item_kind)
    if kind == "pct_count":
        return pct_result(extraction)
    if kind == "flow_count":
        return flow_result(extraction)
    if kind == "regression_row":
        return regression_result(extraction, quote=quote)
    if kind == "ratio_ci":
        return ratio_result(extraction, quote=quote)
    if kind == "sig_stars":
        return stars_result(extraction)
    if kind == "effect_ci":
        from publicpapers.checks.arithmetic import effect_result

        return effect_result(extraction)
    if kind == "arm_sum":
        from publicpapers.checks.arithmetic import arm_result

        return arm_result(extraction)
    if kind == "pooled_effect":
        from publicpapers.checks.arithmetic import pooled_result

        return pooled_result(extraction)
    if kind == "diagnostic":
        from publicpapers.checks.arithmetic import diagnostic_result

        return diagnostic_result(extraction)
    if kind == "f1":
        from publicpapers.checks.arithmetic import f1_result

        return f1_result(extraction)
    if kind == "segmentation":
        from publicpapers.checks.arithmetic import segmentation_result

        return segmentation_result(extraction)
    if kind == "trial_registry":
        from publicpapers.checks.registry import trial_outcome

        return trial_outcome(extraction, client)
    if kind == "editorial_notice":
        from publicpapers.notices import notice_outcome

        return notice_outcome(paper_doi, client)
    if kind == "sheet_pattern":
        from publicpapers.checks.sheets import sheet_result

        return sheet_result(extraction)
    if kind == "code_consistency":
        from publicpapers.checks.code_links import evaluate_code_claim

        return evaluate_code_claim(extraction, item_text or "")
    if kind in {"question_extraction", "discovery", "reproduction"}:
        from publicpapers.discovery import evaluate_discovery

        return evaluate_discovery(kind, extraction)
    return NOT_APPLICABLE, {"check": kind, "reason": "not_integer_data"}
