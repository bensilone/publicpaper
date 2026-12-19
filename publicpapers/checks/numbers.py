"""Decimal helpers. Reported values stay strings so trailing zeros survive."""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, ROUND_HALF_UP

from publicpapers.checks.errors import ExtractionError


_SUPERSCRIPT = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺", "0123456789-+")
# Spaces on both sides of the minus are subtraction, not a power of ten.
_POWER_OF_TEN = re.compile(
    r"^10(?:"
    r"\s*\^\s*\{?\s*([+-]?\d+)\s*\}?"
    r"|\s*([+-])(\d+)"
    r"|([+-])\s*(\d+)"
    r")$"
)
_SCI_NOTATION = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)[eE][+-]?\d+$")


def _dash_fold_keep_space(raw: str) -> str:
    text = unicodedata.normalize("NFKC", raw.strip())
    text = text.translate(_SUPERSCRIPT)
    for dash in ("\u2212", "\u2010", "\u2011", "\u2012", "\u2013", "\u2014"):
        text = text.replace(dash, "-")
    return text


def scientific_decimal(raw: str) -> str | None:
    """Plain decimal for 1e-4, 10^-4, 10 −4, and 10⁻⁴. None when the text is not that form.

    "10 - 4" has spaces on both sides of the minus, so it stays subtraction.
    """
    text = _dash_fold_keep_space(raw)
    if re.search(r"\d\s+-\s+\d", text):
        return None
    compact = re.sub(r"\s+", "", text)
    if _SCI_NOTATION.match(compact):
        value = Decimal(compact)
        return format(value, "f")
    match = _POWER_OF_TEN.match(text)
    if match is None:
        return None
    if match.group(1) is not None:
        exponent = int(match.group(1))
    elif match.group(2) is not None:
        exponent = int(match.group(2) + match.group(3))
    else:
        exponent = int(match.group(4) + match.group(5))
    value = Decimal(10) ** exponent
    return format(value, "f")


def ascii_number(raw: str) -> str:
    """Printed numbers become ASCII before parsing.

    U+2212, U+2012, and U+2013 are minus signs. Non-breaking and thin spaces
    are removed. Compatibility digits such as ５.２０ become 5.20. A leading
    "." is left for the parser, which already accepts ".05". Scientific
    notation and a bare power of ten become a plain decimal.
    """
    expanded = scientific_decimal(raw)
    if expanded is not None:
        return expanded
    text = unicodedata.normalize("NFKC", raw.strip())
    for dash in ("\u2212", "\u2010", "\u2011", "\u2012", "\u2013", "\u2014"):
        text = text.replace(dash, "-")
    # NFKC turns thin and narrow no-break spaces into ordinary spaces.
    text = "".join(char for char in text if not char.isspace())
    chars = []
    for char in text:
        if char.isdecimal():
            chars.append(str(unicodedata.decimal(char)))
        else:
            chars.append(char)
    return _comma_decimal(_drop_thousands_commas("".join(chars)))


_P_OPERATOR = re.compile(r"^(?:[pP]\s*)?(≤|≥|<=|>=|<|>|=)\s*(.+)$")


def split_p_operator(raw: str) -> tuple[str | None, str]:
    """Split a printed bound such as '< .05' or 'p<.001' from its number.

    The operator is <, >, ≤, ≥, or =. The number is whatever remains, still
    carrying a leading dot or a thousands separator for the other normalizers.
    """
    text = raw.strip()
    match = _P_OPERATOR.match(text)
    if match is None:
        return None, text
    symbol = {"<=": "≤", ">=": "≥"}.get(match.group(1), match.group(1))
    value = match.group(2).strip()
    if not value:
        raise ExtractionError(
            "not_a_decimal",
            f"Could not parse p value {raw!r} as a decimal.",
        )
    return symbol, value


def _drop_thousands_commas(text: str) -> str:
    """1,050 and 12,345.00 lose their grouping commas. 0,021 is left alone."""

    def repl(match: re.Match[str]) -> str:
        body = match.group(0)
        sign = ""
        core = body
        if core[:1] in "+-":
            sign, core = core[0], core[1:]
        head = core.split(",", 1)[0]
        if head == "0" and core.count(",") == 1 and "." not in core:
            return body
        return sign + core.replace(",", "")

    return re.sub(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?", repl, text)


def _comma_decimal(text: str) -> str:
    """3,7 and 12,34 are decimal commas. 1,234 has already lost its grouping comma.

    One comma and then one or two digits, with no other separator. A second
    comma, or a period, is left for the thousands rule or rejected.
    """
    return re.sub(r"(?<![\d.,])([+-]?\d+),(\d{1,2})(?![\d.,])", r"\1.\2", text)


def decimal_places(raw: str) -> int:
    text = ascii_number(raw)
    if text.startswith(("+", "-")):
        text = text[1:]
    if "." not in text:
        return 0
    frac = text.split(".", 1)[1]
    if not frac.isdigit():
        raise ExtractionError("not_a_decimal", f"Could not parse {raw!r} as a decimal.")
    return len(frac)


def parse_reported(raw: str) -> Decimal:
    text = ascii_number(raw)
    if text.startswith("."):
        text = "0" + text
    if text.startswith("-."):
        text = "-0" + text[1:]
    try:
        value = Decimal(text)
    except Exception as exc:
        raise ExtractionError("not_a_decimal", f"Could not parse {raw!r} as a decimal.") from exc
    places = decimal_places(raw)
    quant = Decimal(10) ** -places if places else Decimal(1)
    return value.quantize(quant, rounding=ROUND_HALF_UP)


def round_half_up(value: Decimal, places: int) -> Decimal:
    quant = Decimal(10) ** -places if places else Decimal(1)
    return value.quantize(quant, rounding=ROUND_HALF_UP)


def canon_decimal(raw: str) -> str:
    """Stable printed form: '.50' and '0.50' share a fingerprint; '0.5' does not."""
    places = decimal_places(raw)
    value = parse_reported(raw)
    if places == 0:
        return format(value.quantize(Decimal(1), rounding=ROUND_HALF_UP), "f")
    return format(value, f".{places}f")


def rounding_bin(raw: str) -> tuple[Decimal, Decimal]:
    """Half-open interval of values that round half-up to the printed number."""
    places = decimal_places(raw)
    target = parse_reported(raw)
    ulp = Decimal(10) ** -places if places else Decimal(1)
    half = ulp / 2
    return target - half, target + half


def require_str(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ExtractionError(
            f"{field}_must_be_string",
            f"{field} must be a non-empty string.",
        )
    return value.strip()


def require_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ExtractionError(
            f"{field}_must_be_int",
            f"{field} must be an integer or a string of digits.",
        )
    return value


def require_number_str(value: object, field: str) -> str:
    text = require_str(value, field)
    try:
        parse_reported(text)
    except ExtractionError as exc:
        if exc.code == "not_a_decimal":
            raise ExtractionError(
                "not_a_decimal",
                f"Could not parse {field} value {text!r} as a decimal.",
            ) from exc
        raise
    return text
