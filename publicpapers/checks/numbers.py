"""Decimal helpers. Reported values stay strings so trailing zeros survive."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

from publicpapers.checks.errors import ExtractionError


def decimal_places(raw: str) -> int:
    text = raw.strip()
    if text.startswith(("+", "-")):
        text = text[1:]
    if "." not in text:
        return 0
    frac = text.split(".", 1)[1]
    if not frac.isdigit():
        raise ExtractionError("not_a_decimal")
    return len(frac)


def parse_reported(raw: str) -> Decimal:
    text = raw.strip()
    if text.startswith("."):
        text = "0" + text
    if text.startswith("-."):
        text = "-0" + text[1:]
    try:
        value = Decimal(text)
    except Exception as exc:
        raise ExtractionError("not_a_decimal") from exc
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
    parse_reported(text)
    return text
