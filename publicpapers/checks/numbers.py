"""Decimal helpers. Reported values stay strings so trailing zeros survive."""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from publicpapers.checks.errors import ExtractionError

# Default Decimal precision is 28. Longer printed values, NaN, and infinities
# are validation errors, not server errors.
_MAX_DECIMAL_DIGITS = 28
_MAX_ABS_EXPONENT = 1000


_SUPERSCRIPT = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺", "0123456789-+")
# Spaces on both sides of a bare minus are subtraction, not a power of ten.
# A p-value may still print that form, including thin spaces that NFKC turns
# into ordinary spaces: "p < 10 − 16".
_POWER_OF_TEN = re.compile(
    r"^10(?:"
    r"\s*\^\s*\{?\s*([+-]?\d+)\s*\}?"
    r"|\s*([+-])(\d+)"
    r"|([+-])\s*(\d+)"
    r")$"
)
_POWER_OF_TEN_SPACED = re.compile(
    r"^10(?:"
    r"\s*\^\s*\{?\s*([+-]?\d+)\s*\}?"
    r"|\s*([+-])\s*(\d+)"
    r")$"
)
_SCI_NOTATION = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)[eE][+-]?\d+$")
_TIMES = r"[×xX*·⋅∙]"
_COEFF_SCI = re.compile(
    rf"^([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*{_TIMES}\s*(10.*)$"
)
_SPACED_SUBTRACTION = re.compile(r"\d\s+-\s+\d")


def _dash_fold_keep_space(raw: str) -> str:
    text = unicodedata.normalize("NFKC", raw.strip())
    text = text.translate(_SUPERSCRIPT)
    for dash in ("\u2212", "\u2010", "\u2011", "\u2012", "\u2013", "\u2014"):
        text = text.replace(dash, "-")
    return text


def _power_exponent(text: str, *, allow_spaced: bool) -> int | None:
    match = (_POWER_OF_TEN_SPACED if allow_spaced else _POWER_OF_TEN).match(text)
    if match is None:
        return None
    if match.group(1) is not None:
        return int(match.group(1))
    if allow_spaced:
        return int(match.group(2) + match.group(3))
    if match.group(2) is not None:
        return int(match.group(2) + match.group(3))
    return int(match.group(4) + match.group(5))


def _finite_decimal(raw: str) -> Decimal | None:
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError, ArithmeticError):
        return None
    if not value.is_finite():
        return None
    return value


def _plain_scientific(value: Decimal) -> str | None:
    if not value.is_finite():
        return None
    try:
        return format(value, "f")
    except (InvalidOperation, ValueError, OverflowError):
        return None


def scientific_decimal(raw: str, *, p_value: bool = False) -> str | None:
    """Plain decimal for scientific notation and powers of ten.

    Accepts 1e-4, 10^-4, 10 −4, 10⁻⁴, and a coefficient such as 3.3 × 10 −6.
    "10 - 4" has spaces on both sides of the minus, so it stays subtraction
    unless p_value is true. A p-value of that shape is an exponent, including
    after NFKC turns thin spaces into ordinary spaces.
    """
    text = _dash_fold_keep_space(raw)
    coeff = _COEFF_SCI.match(text)
    if coeff is not None:
        exponent = _power_exponent(coeff.group(2).strip(), allow_spaced=True)
        if exponent is None or abs(exponent) > _MAX_ABS_EXPONENT:
            return None
        coefficient = _finite_decimal(coeff.group(1))
        if coefficient is None:
            return None
        try:
            value = coefficient * (Decimal(10) ** exponent)
        except (InvalidOperation, ValueError, OverflowError, ArithmeticError):
            return None
        return _plain_scientific(value)
    if not p_value and _SPACED_SUBTRACTION.search(text):
        return None
    compact = re.sub(r"\s+", "", text)
    if _SCI_NOTATION.match(compact):
        value = _finite_decimal(compact)
        if value is None:
            return None
        exponent = value.adjusted() if value != 0 else 0
        if abs(int(exponent)) > _MAX_ABS_EXPONENT:
            return None
        return _plain_scientific(value)
    exponent = _power_exponent(text, allow_spaced=p_value)
    if exponent is None or abs(exponent) > _MAX_ABS_EXPONENT:
        return None
    try:
        value = Decimal(10) ** exponent
    except (InvalidOperation, ValueError, OverflowError, ArithmeticError):
        return None
    return _plain_scientific(value)


def ascii_number(raw: str, *, p_value: bool = False) -> str:
    """Printed numbers become ASCII before parsing.

    U+2212, U+2012, and U+2013 are minus signs. Non-breaking and thin spaces
    are removed. Compatibility digits such as ５.２０ become 5.20. A leading
    "." is left for the parser, which already accepts ".05". Scientific
    notation and a bare power of ten become a plain decimal.
    """
    expanded = scientific_decimal(raw, p_value=p_value)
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
    return _comma_decimal(_drop_thousands_commas(normalize_international_numbers("".join(chars))))


_MIDDOT = "·⋅∙"
# Do not treat an unspaced interval such as 0.257,0.550 as European thousands.
_EURO_THOUSANDS = re.compile(r"(?<![\d.])([+-]?\d{1,3}(?:\.\d{3})+),(\d+)(?!\d)(?!\.\d)")
_INDIAN_GROUPING = re.compile(r"(?<![\d,])([+-]?\d{1,2}(?:,\d{2})+,\d{3})(?![\d,])")
_MIDDOT_DECIMAL = re.compile(rf"(?<![\d.])(\d+)[{_MIDDOT}](\d+)(?!\d)")
_COMMA_DECIMAL_IN_TEXT = re.compile(r"(?<![\d.,])([+-]?\d+),(\d{1,2})(?![\d.,])")
# 0,339 is a decimal comma. 1,339 stays a thousands separator.
_LEADING_ZERO_COMMA = re.compile(r"(?<![\d.,])([+-]?0),(\d{3})(?![\d.,])")
# F (1,40) and t (29,00) print two integers, not a European decimal.
_PAREN_INT_LIST = re.compile(r"\(\s*\d+(?:\s*,\s*\d+)+\s*\)")


def normalize_international_numbers(text: str) -> str:
    """Rewrite printed international number forms to ASCII digits and a decimal point.

    78,79 and 2·68 become 78.79 and 2.68. 2,09,266 loses grouping.
    A comma is a thousands separator only when three digits follow it with no
    space, so F (2, 221) keeps both degrees of freedom. 477.696,09 becomes
    477696.09. A middle dot before 10 stays a times sign so scientific
    notation is unchanged. Unrelated digits are left as printed.
    """
    if not text:
        return text

    def middot(match: re.Match[str]) -> str:
        left, right = match.group(1), match.group(2)
        # 2·10 stays a times sign. 0·10 is a Lancet-style decimal.
        if right == "10" and left.lstrip("0") != "":
            return match.group(0)
        return f"{left}.{right}"

    text = _MIDDOT_DECIMAL.sub(middot, text)
    text = _EURO_THOUSANDS.sub(lambda match: match.group(1).replace(".", "") + "." + match.group(2), text)
    text = _INDIAN_GROUPING.sub(lambda match: match.group(1).replace(",", ""), text)
    held: list[str] = []

    def hold(match: re.Match[str]) -> str:
        held.append(match.group(0))
        return f"\x1f{len(held) - 1}\x1f"

    protected = _PAREN_INT_LIST.sub(hold, text)
    converted = _COMMA_DECIMAL_IN_TEXT.sub(r"\1.\2", protected)
    converted = _LEADING_ZERO_COMMA.sub(r"\1.\2", converted)
    for index, original in enumerate(held):
        converted = converted.replace(f"\x1f{index}\x1f", original)
    return converted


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
            # 0,339 is a decimal comma, not a thousands grouping.
            frac = core.split(",", 1)[1]
            if len(frac) == 3 and frac.isdigit():
                return sign + "0." + frac
            return body
        return sign + core.replace(",", "")

    return re.sub(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?", repl, text)


def _comma_decimal(text: str) -> str:
    """3,7 and 12,34 are decimal commas. 1,234 has already lost its grouping comma.

    One comma and then one or two digits, with no other separator. A second
    comma, or a period, is left for the thousands rule or rejected.
    """
    text = re.sub(r"(?<![\d.,])([+-]?\d+),(\d{1,2})(?![\d.,])", r"\1.\2", text)
    return re.sub(r"(?<![\d.,])([+-]?0),(\d{3})(?![\d.,])", r"\1.\2", text)


def _not_a_decimal(raw: str) -> ExtractionError:
    return ExtractionError("not_a_decimal", f"Could not parse {raw!r} as a decimal.")


def _digit_count(text: str) -> int:
    return sum(1 for char in text if char.isdigit())


def decimal_places(raw: str, *, p_value: bool = False) -> int:
    text = ascii_number(raw, p_value=p_value)
    if text.startswith(("+", "-")):
        text = text[1:]
    if "." not in text:
        return 0
    frac = text.split(".", 1)[1]
    if not frac.isdigit():
        raise _not_a_decimal(raw)
    return len(frac)


def parse_reported(raw: str, *, p_value: bool = False) -> Decimal:
    if not isinstance(raw, str) or not raw.strip():
        raise _not_a_decimal(raw if isinstance(raw, str) else "")
    text = ascii_number(raw, p_value=p_value)
    if text.startswith("."):
        text = "0" + text
    if text.startswith("-."):
        text = "-0" + text[1:]
    if _digit_count(text) > _MAX_DECIMAL_DIGITS:
        raise _not_a_decimal(raw)
    # ascii_number expands ordinary e-notation. A leftover exponent is overflow
    # or malformed input, not a plain decimal that should round to zero.
    if re.search(r"[eE][+\-]?\d", text):
        raise _not_a_decimal(raw)
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError, ArithmeticError, Exception) as exc:
        raise _not_a_decimal(raw) from exc
    if not value.is_finite():
        raise _not_a_decimal(raw)
    try:
        places = decimal_places(raw, p_value=p_value)
        quant = Decimal(10) ** -places if places else Decimal(1)
        return value.quantize(quant, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, ArithmeticError, OverflowError) as exc:
        raise _not_a_decimal(raw) from exc


def round_half_up(value: Decimal, places: int) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ExtractionError("not_a_decimal", "Could not parse a non-finite value as a decimal.")
    try:
        quant = Decimal(10) ** -places if places else Decimal(1)
        return value.quantize(quant, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, ArithmeticError, OverflowError) as exc:
        raise ExtractionError("not_a_decimal", "Could not parse that value as a decimal.") from exc


def canon_decimal(raw: str, *, p_value: bool = False) -> str:
    """Stable printed form: '.50' and '0.50' share a fingerprint; '0.5' does not."""
    places = decimal_places(raw, p_value=p_value)
    value = parse_reported(raw, p_value=p_value)
    if places == 0:
        return format(value.quantize(Decimal(1), rounding=ROUND_HALF_UP), "f")
    return format(value, f".{places}f")


def rounding_bin(raw: str, *, p_value: bool = False) -> tuple[Decimal, Decimal]:
    """Half-open interval of values that round half-up to the printed number."""
    places = decimal_places(raw, p_value=p_value)
    target = parse_reported(raw, p_value=p_value)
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
        parse_reported(text, p_value=field == "p")
    except ExtractionError as exc:
        if exc.code == "not_a_decimal":
            raise ExtractionError(
                "not_a_decimal",
                f"Could not parse {field} value {text!r} as a decimal.",
            ) from exc
        raise
    return text
