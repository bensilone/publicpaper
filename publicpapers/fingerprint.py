"""Identity of an extraction. Agreement is equality of this hash, not of prose."""

from __future__ import annotations

import hashlib
import json

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import canon_decimal
from publicpapers.checks.references import canonical_author, coerce_year, norm_doi, norm_title
from publicpapers.checks.rng.schema import canonical_rng
from publicpapers.checks.runner import infer_check


def _dec(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ExtractionError(
            f"{field}_must_be_string",
            f"{field} must be a string such as \"5.20\".",
        )
    return canon_decimal(value)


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
        payload = {
            "check": "pvalue",
            "test": str(extraction.get("test") or "").strip().lower(),
            "statistic": _dec(extraction.get("statistic"), "statistic"),
            "p": _dec(extraction.get("p"), "p"),
            "comparison": str(extraction.get("comparison") or "="),
            "tails": extraction.get("tails", 2 if str(extraction.get("test")).lower() not in {"f", "chi_square"} else 1),
        }
        if df is not None:
            payload["df"] = df if isinstance(df, str) else str(df)
        if df2 is not None:
            payload["df2"] = df2 if isinstance(df2, str) else str(df2)
        if extraction.get("n") is not None:
            payload["n"] = _int(extraction.get("n"), "n")
    elif kind == "rng_match":
        payload = canonical_rng(extraction)
    elif kind == "not_applicable":
        reason = extraction.get("reason")
        payload = {
            "check": "not_applicable",
            "reason": reason.strip() if isinstance(reason, str) else "",
        }
    elif kind == "reference":
        authors = extraction.get("authors") or []
        if not isinstance(authors, list):
            raise ExtractionError(
                "incomplete",
                "authors must be a list of name strings.",
            )
        families = sorted({canonical_author(author) for author in authors if isinstance(author, str)})
        families = [name for name in families if name]
        payload = {
            "check": "reference",
            "title": norm_title(str(extraction.get("title") or "")),
            "authors": families,
            "year": coerce_year(extraction.get("year")),
            "doi": norm_doi(extraction.get("doi") if isinstance(extraction.get("doi"), str) else ""),
        }
    else:
        raise ExtractionError(
            "incomplete",
            "The extraction is incomplete, so it has no fingerprint. See join.txt.",
        )
    return payload


def fingerprint(extraction: dict, item_kind: str | None = None) -> str:
    payload = canonical(extraction, item_kind)
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()
