"""Turn safely numeric strings into ints before a check runs.

A year of \"2006\" is the same claim as 2006. A year of \"spring\" is not,
and it is a 422, not a server error.
"""

from __future__ import annotations

from publicpapers.checks.counts import normalize_flow, normalize_pct
from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import ascii_number, split_p_operator
from publicpapers.checks.ratio import normalize_ratio
from publicpapers.checks.references import coerce_year
from publicpapers.checks.regression import normalize_regression
from publicpapers.checks.rng.schema import normalize_rng
from publicpapers.checks.runner import infer_check
from publicpapers.checks.stars import normalize_stars

_INT_FIELDS = ("n", "low", "high", "tails")


def _coerce_int(value: object, field: str) -> int:
    if isinstance(value, bool) or value is None:
        raise ExtractionError(
            f"bad_{field}",
            f"{field} must be an integer or a string of digits.",
        )
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = ascii_number(value)
        unsigned = text[1:] if text[:1] in "+-" else text
        if unsigned.isdigit():
            return int(text)
    raise ExtractionError(
        f"bad_{field}",
        f"{field} must be an integer. Thousands separators such as 1,050 are accepted.",
    )


def normalize_extraction(extraction: dict, item_kind: str | None) -> dict:
    if not isinstance(extraction, dict):
        raise ExtractionError("bad_extraction", "extraction must be a JSON object.")
    data = dict(extraction)
    kind = infer_check(data, item_kind)
    if kind in {"question_extraction", "discovery", "reproduction"}:
        from publicpapers.discovery import normalize_discovery

        return normalize_discovery(kind, data)
    if kind == "code_consistency":
        from publicpapers.checks.code_links import normalize_code_extraction

        return normalize_code_extraction(data)
    if kind == "not_applicable":
        reason = data.get("reason")
        if reason is None:
            reason = ""
        if not isinstance(reason, str):
            raise ExtractionError("bad_reason", "reason must be a string, or omit it.")
        return {"check": "not_applicable", "reason": reason.strip()}
    if kind == "rng_match":
        return normalize_rng(data, item_kind)
    if kind == "pct_count":
        return normalize_pct(data, item_kind)
    if kind == "flow_count":
        return normalize_flow(data, item_kind)
    if kind == "regression_row":
        return normalize_regression(data, item_kind)
    if kind == "ratio_ci":
        return normalize_ratio(data, item_kind)
    if kind == "sig_stars":
        return normalize_stars(data, item_kind)
    if kind == "effect_ci":
        from publicpapers.checks.arithmetic import normalize_effect

        return normalize_effect(data, item_kind)
    if kind == "arm_sum":
        from publicpapers.checks.arithmetic import normalize_arm

        return normalize_arm(data, item_kind)
    if kind == "pooled_effect":
        from publicpapers.checks.arithmetic import normalize_pooled

        return normalize_pooled(data, item_kind)
    if kind == "diagnostic":
        from publicpapers.checks.arithmetic import normalize_diagnostic

        return normalize_diagnostic(data, item_kind)
    if kind == "f1":
        from publicpapers.checks.arithmetic import normalize_f1

        return normalize_f1(data, item_kind)
    if kind == "segmentation":
        from publicpapers.checks.arithmetic import normalize_segmentation

        return normalize_segmentation(data, item_kind)
    if kind == "trial_registry":
        from publicpapers.checks.registry import normalize_trial

        return normalize_trial(data, item_kind)
    if kind == "editorial_notice":
        if item_kind not in {None, "statistic", "table"}:
            raise ExtractionError(
                "bad_check",
                "editorial_notice is for a statistic or a table in the paper, not a cited work.",
            )
        return {"check": "editorial_notice"}
    if kind == "sheet_pattern":
        from publicpapers.checks.sheets import normalize_sheet

        return normalize_sheet(data, item_kind)
    if kind == "reference":
        title = data.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ExtractionError(
                "title_required",
                "A reference extraction needs title as a string. doi is optional.",
            )
        if data.get("year") not in (None, ""):
            data["year"] = coerce_year(data.get("year"))
        doi = data.get("doi", None)
        if doi is not None and not isinstance(doi, str):
            raise ExtractionError(
                "bad_doi",
                "doi must be a string such as 10.1000/example, or omit the field.",
            )
        authors = data.get("authors", None)
        if authors is not None and (
            not isinstance(authors, list) or any(not isinstance(name, str) for name in authors)
        ):
            raise ExtractionError(
                "bad_authors",
                "authors must be a list of name strings, or omit the field.",
            )
        return data
    if kind == "pvalue" and isinstance(data.get("p"), str):
        operator, number = split_p_operator(data["p"])
        if operator is not None:
            explicit = data.get("comparison")
            if explicit not in (None, "") and str(explicit).strip() not in {operator, {"≤": "<=", "≥": ">="}.get(operator, operator)}:
                raise ExtractionError(
                    "bad_comparison",
                    f"p is printed with {operator}, which does not match comparison {explicit!r}.",
                )
            data["comparison"] = operator
            data["p"] = number
    for field in _INT_FIELDS:
        if data.get(field) not in (None, ""):
            data[field] = _coerce_int(data.get(field), field)
    for field in ("df", "df2"):
        value = data.get(field)
        if isinstance(value, str) and value.strip().isdigit():
            data[field] = int(value.strip())
    return data
