"""Identity of an extraction. Agreement is equality of this hash, not of prose."""

from __future__ import annotations

import hashlib
import json

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import canon_decimal
from publicpapers.checks.pvalues import canonical_test_name
from publicpapers.checks.references import canonical_author, coerce_year, norm_doi, norm_title
from publicpapers.checks.rng.schema import canonical_rng
from publicpapers.checks.runner import infer_check
from publicpapers.checks.rounding import as_printed


def _canonical_regression_test(value: object) -> str:
    named = canonical_test_name(value)
    if named in {"t", "welch"}:
        return "t"
    if named == "z":
        return "z"
    raw = str(value or "z").strip().lower()
    return raw or "z"


def _canonical_p_method(value: object) -> str:
    from publicpapers.checks.ratio import _normalize_p_method

    try:
        method = _normalize_p_method(value)
    except ExtractionError:
        method = None
    if method:
        return method
    return str(value or "")


def _dec(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ExtractionError(
            f"{field}_must_be_string",
            f"{field} must be a string such as \"5.20\".",
        )
    return canon_decimal(value, p_value=field == "p")


def _int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ExtractionError(
            f"{field}_must_be_int",
            f"{field} must be an integer.",
        )
    return value


def canonical(extraction: dict, item_kind: str | None = None) -> dict:
    kind = infer_check(extraction, item_kind)
    if kind == "grim":
        payload: dict = {
            "check": "grim",
            "mean": _dec(extraction.get("mean"), "mean"),
            "n": _int(extraction.get("n"), "n"),
        }
    elif kind == "grimmer":
        payload = {
            "check": "grimmer",
            "mean": _dec(extraction.get("mean"), "mean"),
            "sd": _dec(extraction.get("sd"), "sd"),
            "n": _int(extraction.get("n"), "n"),
            "sd_kind": "population" if str(extraction.get("sd_kind") or "sample") == "population" else "sample",
        }
        if extraction.get("low") is not None:
            payload["low"] = _int(extraction.get("low"), "low")
        if extraction.get("high") is not None:
            payload["high"] = _int(extraction.get("high"), "high")
    elif kind == "pvalue":
        df = extraction.get("df")
        df2 = extraction.get("df2")
        test = canonical_test_name(extraction.get("test")) or str(extraction.get("test") or "").strip().lower()
        payload = {
            "check": "pvalue",
            "test": test,
            "statistic": _dec(extraction.get("statistic"), "statistic"),
            "p": _dec(extraction.get("p"), "p"),
            "comparison": str(extraction.get("comparison") or "="),
            "tails": extraction.get("tails", 2 if test not in {"f", "chi_square"} else 1),
        }
        if df is not None:
            payload["df"] = df if isinstance(df, str) else str(df)
        if df2 is not None:
            payload["df2"] = df2 if isinstance(df2, str) else str(df2)
        if extraction.get("n") is not None:
            payload["n"] = _int(extraction.get("n"), "n")
    elif kind == "rng_match":
        payload = canonical_rng(extraction)
    elif kind in {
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
    }:
        payload = _canonical_recompute(kind, extraction)
    elif kind in {"question_extraction", "discovery", "reproduction"}:
        payload = {"check": kind}
        if kind == "question_extraction":
            payload["questions"] = extraction.get("questions") or []
        else:
            payload["verdict"] = str(extraction.get("verdict") or "")
            if extraction.get("claim"):
                payload["claim"] = str(extraction.get("claim"))
    elif kind == "code_consistency":
        verdict = str(extraction.get("verdict") or "")
        if verdict == "not_applicable":
            # Same agreement key as a generic not_applicable extraction.
            payload = {"check": "not_applicable"}
        else:
            payload = {
                "check": "code_consistency",
                "verdict": verdict,
                "file": str(extraction.get("file") or ""),
                "line_start": extraction.get("line_start"),
                "line_end": extraction.get("line_end"),
            }
    elif kind == "not_applicable":
        # The free-text reason is stored as metadata. Agreement is the check itself.
        payload = {"check": "not_applicable"}
    elif kind == "reference":
        # One item is already one printed bibliography entry. Agreement is the
        # check of that entry. Title prefixes, a missing year, author forms,
        # and DOI spelling stay on the extraction and in the server label.
        payload = {"check": "reference"}
    else:
        raise ExtractionError(
            "incomplete",
            "The extraction is incomplete, so it has no fingerprint. See join.txt.",
        )
    return payload


def _canonical_df(value: object) -> int | str:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    shown = _num(value, "df")
    return int(shown) if "." not in shown else shown


def _num(value: object, field: str) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    return as_printed(value, field)


def _canonical_recompute(kind: str, extraction: dict) -> dict:
    location = " ".join(str(extraction.get("location") or "").split()).casefold()
    payload: dict = {"check": kind, "location": location}
    if kind == "pct_count":
        rows = []
        for row in extraction.get("rows") or []:
            item = {"count": _num(row.get("count"), "count")}
            if row.get("percent") not in (None, ""):
                item["percent"] = _num(row.get("percent"), "percent")
            rows.append(item)
        payload["rows"] = rows
        if extraction.get("total") not in (None, ""):
            payload["total"] = _num(extraction.get("total"), "total")
    elif kind == "flow_count":
        payload["relations"] = [
            {
                "count": _num(row.get("count"), "count"),
                "percent": _num(row.get("percent"), "percent"),
                "of": _num(row.get("of"), "of"),
            }
            for row in extraction.get("relations") or []
        ]
        payload["sums"] = [
            {
                "parts": [_num(part, "parts") for part in row.get("parts") or []],
                "total": _num(row.get("total"), "total"),
            }
            for row in extraction.get("sums") or []
        ]
    elif kind == "regression_row":
        payload["beta"] = _num(extraction.get("beta"), "beta")
        payload["test"] = _canonical_regression_test(extraction.get("test"))
        if extraction.get("se") not in (None, ""):
            payload["se"] = _num(extraction.get("se"), "se")
        for field in ("statistic", "ci_low", "ci_high"):
            if extraction.get(field) not in (None, ""):
                payload[field] = _num(extraction.get(field), field)
        if extraction.get("p") not in (None, ""):
            payload["p"] = str(extraction.get("p"))
        if extraction.get("df") not in (None, ""):
            payload["df"] = _canonical_df(extraction.get("df"))
        if extraction.get("method"):
            payload["method"] = str(extraction.get("method"))
    elif kind == "ratio_ci":
        payload["ratio"] = str(extraction.get("ratio") or "OR")
        payload["estimate"] = _num(extraction.get("estimate"), "estimate")
        for field in ("ci_low", "ci_high"):
            if extraction.get(field) not in (None, ""):
                payload[field] = _num(extraction.get(field), field)
        if extraction.get("p") not in (None, ""):
            payload["p"] = str(extraction.get("p"))
        if extraction.get("method"):
            payload["method"] = str(extraction.get("method"))
        if extraction.get("p_method"):
            payload["p_method"] = _canonical_p_method(extraction.get("p_method"))
    elif kind == "effect_ci":
        for field in ("estimate", "ci_low", "ci_high"):
            if extraction.get(field) not in (None, ""):
                payload[field] = _num(extraction.get(field), field)
    elif kind == "arm_sum":
        payload["parts"] = [_num(part, "parts") for part in extraction.get("parts") or []]
        if extraction.get("total") not in (None, ""):
            payload["total"] = _num(extraction.get("total"), "total")
    elif kind == "pooled_effect":
        if extraction.get("pooled") not in (None, ""):
            payload["pooled"] = _num(extraction.get("pooled"), "pooled")
        payload["subgroups"] = [_num(part, "subgroups") for part in extraction.get("subgroups") or []]
    elif kind == "diagnostic":
        for field in (
            "tp",
            "fp",
            "tn",
            "fn",
            "n",
            "sens",
            "spec",
            "ppv",
            "npv",
            "lr_pos",
            "lr_neg",
            "youden",
            "prevalence",
            "accuracy",
        ):
            if extraction.get(field) not in (None, ""):
                payload[field] = _num(extraction.get(field), field)
    elif kind == "f1":
        for field in ("f1", "precision", "recall"):
            if extraction.get(field) not in (None, ""):
                payload[field] = _num(extraction.get(field), field)
    elif kind == "segmentation":
        for field in ("iou", "dice"):
            if extraction.get(field) not in (None, ""):
                payload[field] = _num(extraction.get(field), field)
    elif kind == "trial_registry":
        payload["nct_id"] = str(extraction.get("nct_id") or "").upper()
        for field in ("enrollment", "arm_count", "primary_outcome_count"):
            if extraction.get(field) not in (None, ""):
                payload[field] = _num(extraction.get(field), field)
        if extraction.get("enrollment_type"):
            payload["enrollment_type"] = str(extraction.get("enrollment_type"))
    elif kind == "editorial_notice":
        pass
    elif kind == "sheet_pattern":
        payload["file_url"] = str(extraction.get("file_url") or "").strip()
        if extraction.get("columns"):
            payload["columns"] = [str(name).casefold() for name in extraction.get("columns") or []]
    else:
        payload["stars"] = str(extraction.get("stars") or "")
        legend = extraction.get("legend") or []
        payload["legend"] = [
            {"marker": row["marker"], "alpha": _num(row["alpha"], "legend")}
            for row in legend
        ]
        for field in ("r", "n", "beta", "se"):
            if extraction.get(field) not in (None, ""):
                payload[field] = _num(extraction.get(field), field)
        if extraction.get("p") not in (None, ""):
            payload["p"] = str(extraction.get("p"))
        if extraction.get("df") not in (None, ""):
            payload["df"] = int(extraction.get("df"))
    return payload


def canonical_reference_citation(extraction: dict) -> dict:
    """Parsed citation fields. Hidden-test accuracy still compares these."""
    authors = extraction.get("authors") or []
    if not isinstance(authors, list):
        raise ExtractionError(
            "incomplete",
            "authors must be a list of name strings.",
        )
    families = sorted({canonical_author(author) for author in authors if isinstance(author, str)})
    families = [name for name in families if name]
    return {
        "check": "reference",
        "title": norm_title(str(extraction.get("title") or "")),
        "authors": families,
        "year": coerce_year(extraction.get("year")),
        "doi": norm_doi(extraction.get("doi") if isinstance(extraction.get("doi"), str) else ""),
    }


def fingerprint(extraction: dict, item_kind: str | None = None) -> str:
    payload = canonical(extraction, item_kind)
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()
