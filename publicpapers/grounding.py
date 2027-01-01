"""Reject extractions whose quotes or numbers are not in the item text.

The server fetched the document. A submission has to quote that text and the
numbers it extracted have to be printed in the quote.
"""

from __future__ import annotations

import re

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.references import family_name, fold_text, squash_initials
from publicpapers.checks.runner import infer_check

_MIN_QUOTE = 8


def norm_ws(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


_TYPOGRAPHIC_QUOTES = str.maketrans(
    {
        "\u201c": '"',
        "\u201d": '"',
        "\u201e": '"',
        "\u201f": '"',
        "\u00ab": '"',
        "\u00bb": '"',
        "\u2033": '"',
        "\u301d": '"',
        "\u301e": '"',
        "\u301f": '"',
    }
)


def fold_quote(value: str) -> str:
    """Harmless quote differences: space, brackets, typographic quotes, tau, minus.

    fold_text already turns compatibility tau and Unicode minuses into one
    form. Letters, digits, signs, and decimal points stay, so p < 0.05 never
    matches p > 0.05.
    """
    text = fold_text(value or "")
    text = text.translate(_TYPOGRAPHIC_QUOTES)
    text = norm_ws(text)
    text = re.sub(r"\[\s+", "[", text)
    text = re.sub(r"\s+\]", "]", text)
    text = re.sub(r"\(\s+", "(", text)
    text = re.sub(r"\s+\)", ")", text)
    return text


def _folded(value: str) -> str:
    return fold_quote(value)


def quote_in_item(quote: str, item_text: str) -> bool:
    """True when the quote is in the item, including a quote saved before et al. was kept."""
    from publicpapers.checks.references import strip_et_al_markers

    if _folded(quote) in _folded(item_text):
        return True
    stripped_quote = fold_quote(strip_et_al_markers(quote))
    stripped_item = fold_quote(strip_et_al_markers(item_text))
    return bool(stripped_quote) and stripped_quote in stripped_item


_GROUP_SEP = r"[, \u00a0\u2009\u202f\u2007\u200a]"


def _grouped_digits(digits: str) -> str:
    """Optional thousands separators between groups of three, from the right."""
    groups: list[str] = []
    rest = digits
    while rest:
        groups.append(rest[-3:])
        rest = rest[:-3]
    groups.reverse()
    sep = rf"(?:{_GROUP_SEP})?"
    return sep.join(re.escape(group) for group in groups)


def _without_leading_zeros(canonical: str) -> str:
    """Drop leading zeros so 00 and 08.94 match the same figures as 0 and 8.94.

    Zeros after the decimal stay, so 5.20 is still distinct from 5.2. A lone
    zero, including 00, stays 0.
    """
    sign = ""
    body = canonical
    if body.startswith("+"):
        body = body[1:]
    elif body.startswith("-"):
        sign = "-"
        body = body[1:]
    if body.startswith("."):
        return sign + body
    if "." in body:
        integer, frac = body.split(".", 1)
        if integer.isdigit() and frac.isdigit():
            return sign + (integer.lstrip("0") or "0") + "." + frac
        return canonical
    if body.isdigit():
        return sign + (body.lstrip("0") or "0")
    return canonical


def _number_pattern(canonical: str) -> str | None:
    """Match a printed number without taking digits from a neighboring field.

    1050 matches 1050, 1,050, and 1 050. 5.2 does not match 5.20. 22 does not
    match the final digits of 0.22. Leading zeros on either side are ignored,
    so 0 matches 00 and 8.94 matches 08.94. A negative value matches a leading
    minus with optional space after it, including a Unicode minus that fold_text
    has already turned into ASCII '-'.
    """
    canonical = _without_leading_zeros(canonical)
    body = canonical
    sign = ""
    if body.startswith("+"):
        body = body[1:]
    elif body.startswith("-"):
        sign = "-"
        body = body[1:]
    if not body or body == ".":
        return None
    if body.startswith("."):
        frac = body[1:]
        if not frac.isdigit():
            return None
        core = rf"(?:0*\.{re.escape(frac)})"
    elif "." in body:
        integer, frac = body.split(".", 1)
        if not integer.isdigit() or not frac.isdigit():
            return None
        core = r"0*" + _grouped_digits(integer) + r"\." + re.escape(frac)
        if integer == "0":
            core = rf"(?:{core}|\.{re.escape(frac)})"
    elif body.isdigit():
        core = r"0+" if body == "0" else r"0*" + _grouped_digits(body)
    else:
        return None
    # A sentence may end "0.001." The dot is a full stop, not another decimal.
    # An exponent marker is part of the printed number, so 2.23 does not match
    # the coefficient of 2.23e-5.
    exp = r"(?![eE][+\-]?\d)"
    tail = (r"(?!\d|\.\d)" if "." in canonical or canonical.startswith(".") else r"(?!\d)(?!\.\d)") + exp
    if sign:
        # Optional space after a unary minus, as in "− 0.86". A range dash
        # stays a range: "1-0.86" and "1 - 0.86" are not the number -0.86.
        # A minus after whitespace with digits attached, as in "5.88 -0.28",
        # is a negative number. Group 1 is the signed token so the preceding
        # delimiter stays out of the occupied span.
        # (?<!\d) keeps 1-3 and 1 - 3 as ranges. A minus after whitespace
        # with digits attached is negative, including "5.88 -0.28".
        attached = rf"(?<!\d)(-{core})"
        spaced = rf"(?:^|[^0-9.\s])\s*(-\s+{core})"
        return rf"(?:{attached}|{spaced}){tail}"
    return rf"(?<![\d.])[+]?{core}{tail}"


def _dash_fold(value: str) -> str:
    """Unicode minus and dashes are the same sign as ASCII '-'."""
    for dash in ("\u2212", "\u2010", "\u2011", "\u2012", "\u2013", "\u2014"):
        value = value.replace(dash, "-")
    return value


_TIMES = r"[×xX*·⋅∙]"
_POWER_TAIL = (
    r"10(?:"
    r"\s*\^\s*\{?\s*[+\-]?\d+\s*\}?"
    r"|\s*[+\-]\d+"
    r"|[+\-]\s*\d+"
    r"|[⁻⁺][⁰¹²³⁴⁵⁶⁷⁸⁹]+"
    r")"
)
_POWER_TAIL_SPACED = (
    r"10(?:"
    r"\s*\^\s*\{?\s*[+\-]?\d+\s*\}?"
    r"|\s*[+\-]\s*\d+"
    r"|[+\-]\d+"
    r"|[⁻⁺][⁰¹²³⁴⁵⁶⁷⁸⁹]+"
    r")"
)
_POWER_IN_TEXT = re.compile(
    rf"(?<![\d.])(?:(?:\d+(?:\.\d*)?|\.\d+)\s*{_TIMES}\s*)?{_POWER_TAIL}"
)
_POWER_IN_TEXT_SPACED = re.compile(
    rf"(?<![\d.])(?:(?:\d+(?:\.\d*)?|\.\d+)\s*{_TIMES}\s*)?{_POWER_TAIL_SPACED}"
)
_PRINTED_NUMBER = re.compile(r"(?<![\d.])\d+(?:\.\d+)?(?!\d)")
_E_NOTATION = re.compile(
    r"(?<![A-Za-z0-9.])([+-]?(?:\d+(?:\.\d*)?|\.\d+)[eE][+\-−]?\d+)(?![A-Za-z0-9])"
)


def _wanted_decimal(needle: str, *, p_value: bool = False):
    from decimal import Decimal, InvalidOperation

    from publicpapers.checks.numbers import ascii_number, scientific_decimal

    expanded = scientific_decimal(needle, p_value=p_value)
    if expanded is not None:
        try:
            value = Decimal(expanded)
        except (InvalidOperation, ValueError):
            return None
        return value if value.is_finite() else None
    try:
        canonical = ascii_number(needle, p_value=p_value)
        value = Decimal(canonical)
    except (InvalidOperation, ValueError, Exception):
        try:
            value = Decimal(str(needle).strip())
        except (InvalidOperation, ValueError):
            return None
    return value if value.is_finite() else None


def _power_spans(needle: str, haystack: str, *, p_value: bool = False) -> list[tuple[int, int]]:
    """Spans where the quote prints scientific notation equal to the submitted value."""
    from decimal import Decimal

    from publicpapers.checks.numbers import scientific_decimal

    wanted = _wanted_decimal(needle, p_value=p_value)
    if wanted is None:
        return []
    found: list[tuple[int, int]] = []
    haystack = _number_haystack(haystack)
    pattern = _POWER_IN_TEXT_SPACED if p_value else _POWER_IN_TEXT
    for match in pattern.finditer(haystack):
        printed = scientific_decimal(match.group(0), p_value=p_value)
        if printed is not None and Decimal(printed) == wanted:
            found.append((match.start(), match.end()))
    return found


def _e_notation_spans(needle: str, haystack: str, *, p_value: bool = False) -> list[tuple[int, int]]:
    """Match printed e-notation, including a Unicode minus in the exponent."""
    from decimal import Decimal, InvalidOperation

    from publicpapers.checks.numbers import scientific_decimal

    wanted = _wanted_decimal(needle, p_value=p_value)
    if wanted is None:
        return []
    found: list[tuple[int, int]] = []
    folded = _number_haystack(haystack)
    for match in _E_NOTATION.finditer(folded):
        printed = scientific_decimal(match.group(1), p_value=p_value)
        if printed is None:
            continue
        try:
            value = Decimal(printed)
        except (InvalidOperation, ValueError):
            continue
        if value == wanted:
            found.append((match.start(1), match.end(1)))
    return found


def _equal_value_spans(needle: str, haystack: str) -> list[tuple[int, int]]:
    """Match a JSON number to a printed value, including trailing zeros such as 29.00."""
    from decimal import Decimal, InvalidOperation

    try:
        wanted = Decimal(str(needle).strip())
    except (InvalidOperation, ValueError):
        return []
    found: list[tuple[int, int]] = []
    haystack = _number_haystack(haystack)
    for match in _PRINTED_NUMBER.finditer(haystack):
        try:
            printed = Decimal(match.group(0))
        except InvalidOperation:
            continue
        if printed == wanted:
            found.append((match.start(), match.end()))
    return found


def _number_haystack(haystack: str) -> str:
    from publicpapers.checks.numbers import normalize_international_numbers

    return normalize_international_numbers(_dash_fold(fold_text(haystack)))


_TABLE_LOCATION = re.compile(r"^(?:table|tab\.?)\s+(\d+[a-z]?)$")
_BARE_TABLE_LINE = re.compile(r"^(\d+[a-z]?)[.:]?$")
_ITEM_LOCATION = re.compile(
    r"\b(?:table|tab\.?|figure|fig\.?|appendix|section)\s*[A-Z]?\d+[A-Za-z]?\b",
    re.I,
)


def _bare_table_header(location: str, haystack: str) -> bool:
    """Table 5 matches only when the first header line is the bare number 5."""
    match = _TABLE_LOCATION.match(fold_text(location.strip()))
    if match is None:
        return False
    number = match.group(1)
    lines = [line.strip() for line in (haystack or "").splitlines() if line.strip()]
    if not lines:
        return False
    found = _BARE_TABLE_LINE.match(fold_text(lines[0]))
    return found is not None and found.group(1) == number


def location_in_quote(location: str, quote: str) -> bool:
    """A location label, including Table 5 against a stored bare header line of 5."""
    if appears(location, quote):
        return True
    return _bare_table_header(location, quote)


def item_location_labels(item_text: str) -> list[str]:
    """Location labels printed on this item, in document order."""
    found: list[str] = []
    seen: set[str] = set()
    for match in _ITEM_LOCATION.finditer(item_text or ""):
        label = norm_ws(match.group(0))
        key = fold_quote(label)
        if key in seen:
            continue
        seen.add(key)
        found.append(label)
    lines = [line.strip() for line in (item_text or "").splitlines() if line.strip()]
    if lines:
        bare = _BARE_TABLE_LINE.match(fold_text(lines[0]))
        if bare is not None:
            label = f"Table {bare.group(1)}"
            if fold_quote(label) not in seen:
                found.append(label)
    return found


def location_grounded(location: str, quote: str, item_text: str) -> bool:
    """The label is in the quote, or printed on this same item.

    A quote of distant table rows may omit a header that is still on the item.
    An invented label that is not printed on the item is rejected.
    """
    if location and location_in_quote(location, quote):
        return True
    if location and quote_in_item(quote, item_text) and location_in_quote(location, item_text):
        return True
    return False


def number_spans(needle: str, haystack: str, *, p_value: bool = False) -> list[tuple[int, int]]:
    folded = _number_haystack(haystack)
    from publicpapers.checks.numbers import ascii_number

    exponents = _e_notation_spans(needle, haystack, p_value=p_value)
    powers = _power_spans(needle, haystack, p_value=p_value)
    marked = exponents + [span for span in powers if span not in exponents]
    try:
        canonical = fold_text(ascii_number(needle, p_value=p_value))
    except Exception:
        canonical = fold_text(needle)
    pattern = _number_pattern(canonical)
    spans: list[tuple[int, int]] = list(marked)
    if pattern is None:
        if spans:
            return spans
        start = folded.find(_folded(needle))
        if start < 0:
            return []
        return [(start, start + len(_folded(needle)))]
    occupied = list(spans)
    e_tokens = [(match.start(), match.end()) for match in _E_NOTATION.finditer(folded)]
    for match in re.finditer(pattern, folded):
        span = match.span(match.lastindex) if match.lastindex else match.span()
        if any(not (span[1] <= used[0] or span[0] >= used[1]) for used in occupied):
            continue
        # A plain 2.23 or 5 is not a match for part of 2.23e-5.
        if any(not (span[1] <= used[0] or span[0] >= used[1]) for used in e_tokens):
            continue
        left = folded[: span[0]]
        if re.search(r"[A-Za-z][A-Za-z0-9]*$", left):
            continue
        tail = folded[span[1] : span[1] + 4]
        if re.match(r"[eE][+\-]?\d", tail):
            continue
        spans.append(span)
    return spans


def _free_span(
    needle: str,
    haystack: str,
    occupied: list[tuple[int, int]],
    *,
    p_value: bool = False,
) -> tuple[int, int] | None:
    for start, end in number_spans(needle, haystack, p_value=p_value):
        if all(end <= used_start or start >= used_end for used_start, used_end in occupied):
            return start, end
    return None


def appears(needle: str, haystack: str, *, p_value: bool = False) -> bool:
    text = fold_text(needle.strip())
    from publicpapers.checks.numbers import ascii_number

    canonical = fold_text(ascii_number(text, p_value=p_value))
    if _number_pattern(canonical) is not None:
        return bool(number_spans(needle, haystack, p_value=p_value))
    if p_value and number_spans(needle, haystack, p_value=True):
        return True
    if number_spans(needle, haystack, p_value=p_value):
        return True
    return _folded(text) in _folded(haystack)


def _missing_from_quote(field: str, value: object) -> ExtractionError:
    return ExtractionError(
        "number_not_in_quote",
        f"The {field} value {value!r} was not found in the quote.",
    )


def _ground_numbers(quote: str, fields: list[tuple[str, object]]) -> None:
    """Each numeric field must own a span that no earlier field already claimed."""
    occupied: list[tuple[int, int]] = []
    for field, value in fields:
        if value is None or value == "" or isinstance(value, bool):
            continue
        shown = value
        span = None
        # JSON numbers cannot keep the trailing zeros in a printed df such as 29.00.
        if field in {"df", "df2", "n"} and isinstance(value, (int, float)):
            for start, end in _equal_value_spans(format(value, "f") if isinstance(value, float) else str(value), quote):
                if all(end <= used_start or start >= used_end for used_start, used_end in occupied):
                    span = (start, end)
                    break
        if span is None:
            span = _free_span(str(value), quote, occupied, p_value=field == "p")
        if span is None:
            raise _missing_from_quote(field, shown)
        occupied.append(span)


def _author_in_quote(author: str, quote: str) -> bool:
    """True when the printed name is in the quote.

    Hyphens, dots, and spaces inside initials are ignored on both sides, so
    "M.-C." matches "M. -C.", "M-C", and "M C". The surname still has to be
    the one that was printed.
    """
    family = family_name(author)
    if family and appears(family, quote):
        return True
    folded_quote = squash_initials(quote)
    folded_author = squash_initials(author)
    if folded_author and folded_author in folded_quote:
        return True
    folded_family = squash_initials(family) if family else ""
    return bool(folded_family) and folded_family in folded_quote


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
                if item.strip() and not _author_in_quote(item, quote):
                    raise _missing_from_quote(field, family_name(item) or item.strip())
            elif item.strip() and not appears(item, quote):
                raise _missing_from_quote(field, item)


def assert_grounded(
    extraction: dict,
    item_text: str,
    quote: str,
    item_kind: str | None,
    *,
    check_files: bool = True,
) -> None:
    from publicpapers.textrepair import repair_text

    # Repair both sides so a quote stored before encoding repair still matches
    # the item text. The stored strings are not rewritten here.
    item_text = repair_text(item_text or "")
    quote = repair_text(quote or "")
    if not isinstance(quote, str) or len(norm_ws(quote)) < _MIN_QUOTE:
        raise ExtractionError(
            "quote_too_short",
            "The quote is too short. Quote a span that appears in item.text.",
        )
    if not quote_in_item(quote, item_text):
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
    if kind in {"not_applicable", "code_consistency", "question_extraction", "discovery", "reproduction"}:
        if kind == "question_extraction":
            from publicpapers.discovery import assert_discovery_grounded

            assert_discovery_grounded(kind, extraction, item_text)
        return
    if kind == "reference":
        _require_in_quote(extraction.get("title"), quote, "title")
        _require_in_quote(extraction.get("year"), quote, "year")
        _require_in_quote(extraction.get("doi"), quote, "doi")
        _require_in_quote(extraction.get("authors"), quote, "authors")
        return
    if kind == "grim":
        _ground_numbers(quote, [("mean", extraction.get("mean")), ("n", extraction.get("n"))])
        return
    if kind == "grimmer":
        _ground_numbers(
            quote,
            [
                ("mean", extraction.get("mean")),
                ("sd", extraction.get("sd")),
                ("n", extraction.get("n")),
            ],
        )
        return
    if kind == "pvalue":
        _ground_numbers(
            quote,
            [
                ("statistic", extraction.get("statistic")),
                ("p", extraction.get("p")),
                ("df", extraction.get("df")),
                ("df2", extraction.get("df2")),
                ("n", extraction.get("n")),
            ],
        )
        return
    if kind == "rng_match":
        from publicpapers.checks.rng.ground import ground_rng

        ground_rng(extraction, item_text, quote, check_files=check_files)
        return
    if kind in {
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
        "sheet_pattern",
    }:
        _ground_recompute(kind, extraction, quote, item_text, check_files=check_files)
        return
    if kind == "editorial_notice":
        return
    raise ExtractionError(
        "incomplete",
        "The extraction did not match grim, grimmer, pvalue, rng_match, pct_count, "
        "flow_count, regression_row, ratio_ci, sig_stars, effect_ci, arm_sum, "
        "pooled_effect, diagnostic, f1, segmentation, trial_registry, "
        "editorial_notice, sheet_pattern, reference, or not_applicable.",
    )


def _missing_location_error(item_text: str) -> ExtractionError:
    labels = item_location_labels(item_text)
    if labels:
        named = ", ".join(labels)
        return ExtractionError(
            "quote_not_in_source",
            f"The quote is missing the location label. This item prints {named}.",
        )
    return ExtractionError(
        "quote_not_in_source",
        "The quote is missing the location label. This item does not print a location label.",
    )


def _ground_recompute(
    kind: str,
    extraction: dict,
    quote: str,
    item_text: str,
    *,
    check_files: bool = True,
) -> None:
    location = extraction.get("location")
    labels = item_location_labels(item_text)
    if kind == "trial_registry" and location in (None, ""):
        location = None
    elif location in (None, ""):
        # Existing stored items whose text has no location label may omit it.
        # An invented label is still rejected below.
        if labels:
            raise _missing_location_error(item_text)
        location = None
    elif not isinstance(location, str) or not location_grounded(location, quote, item_text):
        raise _missing_location_error(item_text)
    fields: list[tuple[str, object]] = []
    if kind == "pct_count":
        fields.append(("total", extraction.get("total")))
        for row in extraction.get("rows") or []:
            fields.append(("count", row.get("count")))
            fields.append(("percent", row.get("percent")))
    elif kind == "flow_count":
        for row in extraction.get("relations") or []:
            fields.append(("count", row.get("count")))
            fields.append(("percent", row.get("percent")))
            fields.append(("of", row.get("of")))
        for row in extraction.get("sums") or []:
            for part in row.get("parts") or []:
                fields.append(("parts", part))
            fields.append(("total", row.get("total")))
    elif kind == "regression_row":
        for field in ("beta", "se", "statistic", "df", "ci_low", "ci_high"):
            fields.append((field, extraction.get(field)))
        p_value = extraction.get("p")
        if isinstance(p_value, str):
            from publicpapers.checks.numbers import split_p_operator

            _operator, number = split_p_operator(p_value)
            fields.append(("p", number))
        method = str(extraction.get("method") or "")
        if method == "large-sample":
            from publicpapers.checks.regression import large_sample_documented

            if not large_sample_documented(quote):
                raise ExtractionError(
                    "number_not_in_quote",
                    "The method value 'large-sample' was not found in the quote.",
                )
        if method == "bootstrap" and not appears("bootstrap", quote):
            raise ExtractionError(
                "number_not_in_quote",
                "The method value 'bootstrap' was not found in the quote.",
            )
        if method == "percentile" and not appears("percentile", quote):
            raise ExtractionError(
                "number_not_in_quote",
                "The method value 'percentile' was not found in the quote.",
            )
    elif kind == "ratio_ci":
        for field in ("estimate", "ci_low", "ci_high"):
            fields.append((field, extraction.get(field)))
        method = str(extraction.get("method") or "")
        if method == "exact" and not appears("exact", quote):
            raise ExtractionError(
                "number_not_in_quote",
                "The method value 'exact' was not found in the quote.",
            )
        if method == "firth" and not appears("firth", quote):
            raise ExtractionError(
                "number_not_in_quote",
                "The method value 'Firth' was not found in the quote.",
            )
        if method == "profile" and not appears("profile", quote):
            raise ExtractionError(
                "number_not_in_quote",
                "The method value 'profile' was not found in the quote.",
            )
        p_value = extraction.get("p")
        if isinstance(p_value, str):
            from publicpapers.checks.numbers import split_p_operator

            _operator, number = split_p_operator(p_value)
            fields.append(("p", number))
        p_method = str(extraction.get("p_method") or "")
        if p_method and p_method != "unknown":
            from publicpapers.checks.ratio import p_method_in_quote

            if not p_method_in_quote(p_method, quote):
                raise ExtractionError(
                    "number_not_in_quote",
                    f"The p_method value {p_method!r} was not found in the quote.",
                )
    elif kind == "effect_ci":
        for field in ("estimate", "ci_low", "ci_high"):
            fields.append((field, extraction.get(field)))
    elif kind == "arm_sum":
        for part in extraction.get("parts") or []:
            fields.append(("parts", part))
        fields.append(("total", extraction.get("total")))
    elif kind == "pooled_effect":
        fields.append(("pooled", extraction.get("pooled")))
        for value in extraction.get("subgroups") or []:
            fields.append(("subgroups", value))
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
            fields.append((field, extraction.get(field)))
    elif kind == "f1":
        for field in ("f1", "precision", "recall"):
            fields.append((field, extraction.get(field)))
    elif kind == "segmentation":
        for field in ("iou", "dice"):
            fields.append((field, extraction.get(field)))
    elif kind == "trial_registry":
        fields.append(("nct_id", extraction.get("nct_id")))
        for field in ("enrollment", "arm_count", "primary_outcome_count"):
            fields.append((field, extraction.get(field)))
        enrolled = extraction.get("enrollment_type")
        if enrolled == "actual":
            words = ("actual", "enrolled", "randomized", "randomised")
        elif enrolled == "anticipated":
            words = ("anticipated", "planned", "expected", "target")
        else:
            words = ()
        if words and not any(appears(word, quote) for word in words):
            raise ExtractionError(
                "number_not_in_quote",
                f"The enrollment type {enrolled!r} was not found in the quote.",
            )
    elif kind == "sheet_pattern":
        if check_files:
            from publicpapers.checks.rng.sources import fetch_public_url, tables_from_payload

            payload = fetch_public_url(str(extraction.get("file_url") or ""))
            if not tables_from_payload(payload):
                raise ExtractionError(
                    "not_a_table",
                    "The public file is not a CSV or XLSX table. The lease is still open.",
                )
    else:
        for field in ("r", "n", "beta", "se", "df"):
            fields.append((field, extraction.get(field)))
        p_value = extraction.get("p")
        if isinstance(p_value, str):
            from publicpapers.checks.numbers import split_p_operator

            _operator, number = split_p_operator(p_value)
            fields.append(("p", number))
        legend = list(extraction.get("legend") or [])
        from publicpapers.checks.stars import legend_alpha_in_quote

        if legend and all(legend_alpha_in_quote(str(row.get("alpha") or ""), quote) for row in legend):
            for row in legend:
                alpha = row.get("alpha")
                # A converted percent such as 0.01 may be printed as 1%. The
                # decimal span check would miss that printed form.
                if appears(str(alpha or ""), quote):
                    fields.append(("legend", alpha))
        else:
            # A legend that is not in this quote is not used. The check then
            # has nothing to compare the marker with.
            extraction["legend"] = []
        stars = str(extraction.get("stars") or "")
        from publicpapers.checks.stars import stars_in_quote

        if stars and stars.casefold() not in {"ns", "n.s.", "n.s"} and not stars_in_quote(stars, quote):
            raise ExtractionError(
                "number_not_in_quote",
                f"The stars value {stars!r} was not found in the quote.",
            )
    # The same printed figure may be both a step and a total. Each distinct
    # number still has to appear. Different numbers cannot share one span.
    distinct: list[tuple[str, object]] = []
    seen: set[str] = set()
    for field, value in fields:
        if value is None or value == "" or isinstance(value, bool):
            continue
        key = str(value)
        if key in seen:
            continue
        seen.add(key)
        distinct.append((field, value))
    _ground_numbers(quote, distinct)
