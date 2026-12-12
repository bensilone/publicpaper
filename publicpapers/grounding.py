"""Reject extractions whose quotes or numbers are not in the item text.

The server fetched the document. A submission has to quote that text and the
numbers it extracted have to be printed in the quote.
"""

from __future__ import annotations

import re

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.references import family_name, fold_text
from publicpapers.checks.runner import infer_check

_MIN_QUOTE = 8


def norm_ws(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _folded(value: str) -> str:
    return norm_ws(fold_text(value))


def _number_forms(raw: str) -> set[str]:
    text = raw.strip()
    forms = {text, text.lstrip("+")}
    if text.startswith("."):
        forms.add("0" + text)
    if text.startswith("0."):
        forms.add(text[1:])
    if text.startswith("-."):
        forms.add("-0" + text[1:])
    return {form for form in forms if form}


def appears(needle: str, haystack: str) -> bool:
    text = fold_text(needle.strip())
    folded_haystack = fold_text(haystack)
    if re.fullmatch(r"[+-]?\d+", text):
        token = text.lstrip("+")
        return re.search(rf"(?<!\d){re.escape(token)}(?!\d)", folded_haystack) is not None
    if re.fullmatch(r"[+-]?(?:\d+\.\d+|\.\d+)", text):
        # "5.2" must not count as printed when the paper says "5.20".
        for form in _number_forms(text):
            if re.search(rf"(?<![\d.]){re.escape(form)}(?![\d.])", folded_haystack):
                return True
        return False
    return _folded(text) in _folded(haystack)


def _missing_from_quote(field: str, value: object) -> ExtractionError:
    return ExtractionError(
        "number_not_in_quote",
        f"The {field} value {value!r} was not found in the quote.",
    )


def _require_in_quote(value: object, quote: str, field: str) -> None:
    if value is None:
        return
    if isinstance(value, bool):
        return
    if isinstance(value, int):
        if not appears(str(value), quote):
            raise _missing_from_quote(field, value)
        return
    if isinstance(value, str):
        if value.strip() and not appears(value, quote):
            raise _missing_from_quote(field, value)
        return
    if isinstance(value, list):
        for item in value:
            if not isinstance(item, str):
                raise ExtractionError("incomplete", "authors must be a list of name strings.")
            # Family names and title words are checked as a phrase for titles,
            # and per author string.
            if field == "authors":
                family = family_name(item)
                if family and not appears(family, quote):
                    raise _missing_from_quote(field, family)
            elif item.strip() and not appears(item, quote):
                raise _missing_from_quote(field, item)


def assert_grounded(extraction: dict, item_text: str, quote: str, item_kind: str | None) -> None:
    if not isinstance(quote, str) or len(norm_ws(quote)) < _MIN_QUOTE:
        raise ExtractionError(
            "quote_too_short",
            "The quote is too short. Quote a span that appears in item.text.",
        )
    if _folded(quote) not in _folded(item_text):
        raise ExtractionError(
            "quote_not_in_source",
            "The quote was not found in the item text.",
        )
    if not isinstance(extraction, dict):
        raise ExtractionError(
            "incomplete",
            "The extraction must be a JSON object. See the shapes in join.txt.",
        )
    kind = infer_check(extraction, item_kind)
    if kind == "not_applicable":
        return
    if kind == "reference":
        _require_in_quote(extraction.get("title"), quote, "title")
        _require_in_quote(extraction.get("year"), quote, "year")
        _require_in_quote(extraction.get("doi"), quote, "doi")
        _require_in_quote(extraction.get("authors"), quote, "authors")
        return
    if kind == "grim":
        _require_in_quote(extraction.get("mean"), quote, "mean")
        _require_in_quote(extraction.get("n"), quote, "n")
        return
    if kind == "grimmer":
        _require_in_quote(extraction.get("mean"), quote, "mean")
        _require_in_quote(extraction.get("sd"), quote, "sd")
        _require_in_quote(extraction.get("n"), quote, "n")
        return
    if kind == "pvalue":
        _require_in_quote(extraction.get("statistic"), quote, "statistic")
        _require_in_quote(extraction.get("p"), quote, "p")
        _require_in_quote(extraction.get("df"), quote, "df")
        _require_in_quote(extraction.get("df2"), quote, "df2")
        _require_in_quote(extraction.get("n"), quote, "n")
        return
    raise ExtractionError(
        "incomplete",
        "The extraction did not match grim, grimmer, pvalue, reference, or not_applicable.",
    )
