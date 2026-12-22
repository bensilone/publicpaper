"""Ground an rng_match extraction in the item text or a public file."""

from __future__ import annotations

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.rng.sources import fetch_public_url, values_in_payload
from publicpapers.grounding import appears, location_in_quote, number_spans


def ground_rng(extraction: dict, item_text: str, quote: str, *, check_files: bool = True) -> None:
    source = extraction.get("source")
    location = str(extraction.get("location") or "")
    column = str(extraction.get("column") or "")
    values = extraction.get("values") or []
    if not isinstance(values, list):
        raise ExtractionError("bad_values", "values is a list of printed numbers, in order.")
    if not location_in_quote(location, quote):
        raise ExtractionError(
            "quote_not_in_source",
            "The quote must include the table or figure label from location.",
        )
    if not appears(column, quote):
        raise ExtractionError(
            "column_not_in_quote",
            f"The column name {column!r} was not found in the quote. Copy it as printed.",
        )
    file_text = ""
    if source == "table":
        _require_in_order(values, quote)
    elif source == "figure":
        if _in_order(values, quote):
            pass
        elif extraction.get("file_url"):
            file_text = _confirm_file(extraction, check_files)
        else:
            raise ExtractionError(
                "values_not_grounded",
                "Put the figure values in the quote, or send file_url for the public figure file.",
            )
    elif source == "file":
        file_text = _confirm_file(extraction, check_files)
    else:
        raise ExtractionError("bad_source", "source must be table, file, or figure.")
    if extraction.get("disclosed"):
        _ground_disclosure(extraction, item_text, file_text, check_files=check_files)


def _confirm_file(extraction: dict, check_files: bool) -> str:
    if not check_files:
        return ""
    url = extraction.get("file_url")
    if not isinstance(url, str) or not url.strip():
        raise ExtractionError(
            "bad_file_url",
            "file_url is the https URL of the public file that contains the values.",
        )
    payload = fetch_public_url(url)
    values = list(extraction.get("values") or [])
    column = str(extraction.get("column") or "")
    if not values_in_payload(payload, column, values):
        raise ExtractionError(
            "values_not_in_file",
            "The public file does not contain those values in that column or series.",
        )
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return payload.decode("latin-1", errors="replace")


def _ground_disclosure(extraction: dict, item_text: str, file_text: str, *, check_files: bool) -> None:
    quote = str(extraction.get("disclosure_quote") or "")
    if appears(quote, item_text) or (file_text and appears(quote, file_text)):
        return
    if not check_files and extraction.get("file_url"):
        return
    raise ExtractionError(
        "quote_not_in_source",
        "The disclosure quote was not found in the item text or the public file.",
    )


def _require_in_order(values: list, quote: str) -> None:
    cursor = 0
    for value in values:
        spans = number_spans(str(value), quote)
        span = next((item for item in spans if item[0] >= cursor), None)
        if span is None:
            raise ExtractionError(
                "number_not_in_quote",
                f"The value {value!r} was not found in the quote in printed order.",
            )
        cursor = span[1]


def _in_order(values: list, quote: str) -> bool:
    cursor = 0
    for value in values:
        spans = number_spans(str(value), quote)
        span = next((item for item in spans if item[0] >= cursor), None)
        if span is None:
            return False
        cursor = span[1]
    return True
