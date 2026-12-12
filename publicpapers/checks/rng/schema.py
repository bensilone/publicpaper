"""Shape of an rng_match extraction. Values stay strings so precision survives."""

from __future__ import annotations

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import canon_decimal

MIN_N = 8
MAX_N = 128
SOURCES = frozenset({"table", "file", "figure"})


def _space(value: str) -> str:
    return " ".join(value.split())


def normalize_rng(data: dict, item_kind: str | None) -> dict:
    if item_kind == "reference":
        raise ExtractionError(
            "bad_check",
            "rng_match is for a statistic or a table, not a reference.",
        )
    source = str(data.get("source") or "").strip().lower()
    if source not in SOURCES:
        raise ExtractionError("bad_source", "source must be table, file, or figure.")
    location = data.get("location")
    if not isinstance(location, str) or len(location.strip()) < 2:
        raise ExtractionError(
            "bad_location",
            "location is the table or figure label, or the supplementary file name.",
        )
    column = data.get("column")
    if not isinstance(column, str) or not column.strip():
        raise ExtractionError(
            "bad_column",
            "column is the column name or the series name.",
        )
    values = data.get("values")
    if not isinstance(values, list) or not values:
        raise ExtractionError(
            "bad_values",
            "values is a list of printed numbers, in order.",
        )
    if len(values) > MAX_N:
        raise ExtractionError(
            "bad_values",
            f"Send a contiguous run of at most {MAX_N} values.",
        )
    canon: list[str] = []
    for value in values:
        if isinstance(value, bool) or isinstance(value, float):
            raise ExtractionError(
                "bad_values",
                "Each value must be a string at its printed precision, such as \"3.58\".",
            )
        if isinstance(value, int):
            value = str(value)
        if not isinstance(value, str):
            raise ExtractionError(
                "bad_values",
                "Each value must be a string at its printed precision, such as \"3.58\".",
            )
        canon.append(canon_decimal(value))
    disclosed = data.get("disclosed")
    if not isinstance(disclosed, bool):
        raise ExtractionError("bad_disclosed", "disclosed must be true or false.")
    out: dict = {
        "check": "rng_match",
        "source": source,
        "location": _space(location),
        "column": _space(column),
        "values": canon,
        "disclosed": disclosed,
    }
    url = data.get("file_url")
    if source == "file" and (not isinstance(url, str) or not url.strip()):
        raise ExtractionError(
            "bad_file_url",
            "A file extraction needs file_url, an https URL of the public supplementary file.",
        )
    if isinstance(url, str) and url.strip():
        out["file_url"] = url.strip()
    if disclosed:
        quote = data.get("disclosure_quote")
        if not isinstance(quote, str) or len(_space(quote)) < 8:
            raise ExtractionError(
                "disclosure_quote_required",
                "When disclosed is true, disclosure_quote is the sentence that says "
                "the values were simulated, randomly generated, or jittered.",
            )
        out["disclosure_quote"] = _space(quote)
    return out


def canonical_rng(extraction: dict) -> dict:
    """Fingerprint identity. Quotes are not part of it; the values and the flag are."""
    values = extraction.get("values")
    if not isinstance(values, list):
        raise ExtractionError("bad_values", "values is a list of printed numbers, in order.")
    canon = []
    for value in values:
        if isinstance(value, int) and not isinstance(value, bool):
            value = str(value)
        if not isinstance(value, str):
            raise ExtractionError(
                "bad_values",
                "Each value must be a string at its printed precision, such as \"3.58\".",
            )
        canon.append(canon_decimal(value))
    source = str(extraction.get("source") or "").strip().lower()
    payload = {
        "check": "rng_match",
        "source": source,
        "location": _space(str(extraction.get("location") or "")).casefold(),
        "column": _space(str(extraction.get("column") or "")).casefold(),
        "values": canon,
        "disclosed": bool(extraction.get("disclosed")),
    }
    url = extraction.get("file_url")
    if isinstance(url, str) and url.strip():
        payload["file_url"] = url.strip()
    return payload
