"""Shared rounding tolerance for recomputed checks.

A printed number stands for every value that rounds half-up to it. A result
is inconsistent only when no value inside those ranges reconciles the
printed figures. The printed bin is half-open on the right: the exact half
ulp belongs to the next number away from zero.
"""

from __future__ import annotations

from decimal import Decimal

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import canon_decimal, parse_reported, rounding_bin


def printed_bin(raw: str) -> tuple[Decimal, Decimal]:
    """Return [low, high) of values that round half-up to ``raw``."""
    return rounding_bin(raw)


def meets_printed(image_low: Decimal, image_high: Decimal, printed: str) -> bool:
    """True when the closed image interval meets the printed rounding bin."""
    if image_high < image_low:
        image_low, image_high = image_high, image_low
    low, high = printed_bin(printed)
    return image_low < high and image_high >= low


def sum_image(bins: list[tuple[Decimal, Decimal]]) -> tuple[Decimal, Decimal]:
    return sum((low for low, _high in bins), Decimal(0)), sum((high for _low, high in bins), Decimal(0))


def quotient_image(
    numerator: tuple[Decimal, Decimal],
    denominator: tuple[Decimal, Decimal],
) -> tuple[Decimal, Decimal] | None:
    """Image of a/b over the two bins. None when the denominator is not positive."""
    n_low, n_high = numerator
    d_low, d_high = denominator
    if d_low <= 0 or d_high <= 0:
        return None
    corners = (n_low / d_low, n_low / d_high, n_high / d_low, n_high / d_high)
    return min(corners), max(corners)


def scale_image(image: tuple[Decimal, Decimal], factor: Decimal) -> tuple[Decimal, Decimal]:
    low, high = image
    if factor < 0:
        return high * factor, low * factor
    return low * factor, high * factor


def ln_image(image: tuple[Decimal, Decimal]) -> tuple[Decimal, Decimal] | None:
    low, high = image
    if low <= 0 or high <= 0:
        return None
    return low.ln(), high.ln()


def point(raw: str) -> Decimal:
    return parse_reported(raw)


def as_printed(value: object, field: str) -> str:
    """A count or a decimal, kept at the precision the paper printed."""
    if isinstance(value, bool):
        raise ExtractionError(f"bad_{field}", f"{field} must be a printed number.")
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        raise ExtractionError(f"bad_{field}", f"{field} must be a printed number, such as \"40.0\" or \"1,720\".")
    text = value.strip()
    if text.endswith("%"):
        text = text[:-1].strip()
    return canon_decimal(text, p_value=field == "p")


def as_location(value: object) -> str:
    if value in (None, ""):
        return ""
    if not isinstance(value, str) or len(" ".join(value.split())) < 2:
        raise ExtractionError(
            "bad_location",
            "location is the table, figure, or section label, copied as printed.",
        )
    return " ".join(value.split())
