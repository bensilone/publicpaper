"""Optional truncation tolerance for printed values versus recomputed ones.

Off unless PUBLICPAPERS_TRUNCATION_TOLERANCE is a positive fraction.
When it is off, callers keep the half-up rounding bins and the result
bytes stay the same as before this rule existed.

When it is on, a printed value may also match the recomputed exact value
truncated toward zero at the printed precision, or that exact value after
double rounding (one extra digit, then the printed precision), but only
when the relative gap is at most the tolerance. A recomputed value of 0
never uses this rule.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Iterator

from publicpapers.checks.numbers import decimal_places, parse_reported, round_half_up
from publicpapers.labels import CONSISTENT_TRUNCATION

_OVERRIDE: ContextVar[Decimal | None] = ContextVar("truncation_tolerance_override", default=None)
_BOUND: Decimal | None = None
_COLLECT: ContextVar[list[dict] | None] = ContextVar("truncation_collect", default=None)


def parse_tolerance(raw: object) -> Decimal:
    """A fraction. Unset, empty, invalid, or not positive means off."""
    if raw in (None, ""):
        return Decimal(0)
    try:
        value = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError, AttributeError):
        return Decimal(0)
    if value <= 0:
        return Decimal(0)
    return value


def bind_truncation_tolerance(value: object) -> None:
    """Remember the process setting from Settings. Tests may override it."""
    global _BOUND
    _BOUND = parse_tolerance(value)


def reset_truncation_tolerance() -> None:
    global _BOUND
    _BOUND = None
    _OVERRIDE.set(None)


def current_truncation_tolerance() -> Decimal:
    override = _OVERRIDE.get()
    if override is not None:
        return override
    if _BOUND is not None:
        return _BOUND
    return parse_tolerance(os.environ.get("PUBLICPAPERS_TRUNCATION_TOLERANCE"))


def truncation_enabled() -> bool:
    return current_truncation_tolerance() > 0


@contextmanager
def override_truncation_tolerance(value: object) -> Iterator[Decimal]:
    token = _OVERRIDE.set(parse_tolerance(value))
    try:
        yield current_truncation_tolerance()
    finally:
        _OVERRIDE.reset(token)


@contextmanager
def collect_truncation_matches() -> Iterator[list[dict]]:
    found: list[dict] = []
    token = _COLLECT.set(found)
    try:
        yield found
    finally:
        _COLLECT.reset(token)


def truncate_toward_zero(value: Decimal, places: int) -> Decimal:
    quant = Decimal(10) ** -places if places else Decimal(1)
    return value.quantize(quant, rounding=ROUND_DOWN)


def double_round(value: Decimal, places: int) -> Decimal:
    """Round to one extra digit, then to the printed precision. Half-up."""
    return round_half_up(round_half_up(value, places + 1), places)


def relative_gap(printed: Decimal, exact: Decimal) -> Decimal | None:
    if exact == 0:
        return None
    return abs(printed - exact) / abs(exact)


def truncation_detail(
    printed: str,
    exact: Decimal,
    *,
    tolerance: Decimal | None = None,
) -> dict | None:
    """Match record when truncation or double rounding is within tolerance."""
    tol = current_truncation_tolerance() if tolerance is None else parse_tolerance(tolerance)
    if tol <= 0 or exact == 0:
        return None
    printed_value = parse_reported(printed)
    places = decimal_places(printed)
    truncated = truncate_toward_zero(exact, places)
    doubled = double_round(exact, places)
    if printed_value != truncated and printed_value != doubled:
        return None
    gap = relative_gap(printed_value, exact)
    if gap is None or gap > tol:
        return None
    convention = "truncation" if printed_value == truncated else "double_rounding"
    return {
        "printed": printed,
        "printed_value": printed_value,
        "exact": exact,
        "relative_gap": gap,
        "convention": convention,
    }


def truncation_accepts(printed: str, exact: Decimal | None) -> bool:
    if exact is None:
        return False
    detail = truncation_detail(printed, exact)
    if detail is None:
        return False
    bucket = _COLLECT.get()
    if bucket is not None:
        bucket.append(detail)
    return True


def agrees_with_printed(
    image_low: Decimal,
    image_high: Decimal,
    printed: str,
    exact: Decimal | None,
) -> tuple[bool, bool]:
    """Half-up bins first. Truncation only when the tolerance is on.

    Returns (agrees, used_truncation).
    """
    from publicpapers.checks.rounding import meets_printed

    if meets_printed(image_low, image_high, printed):
        return True, False
    if truncation_accepts(printed, exact):
        return True, True
    return False, False


def point_ratio(numerator: str, denominator: str) -> Decimal | None:
    bottom = parse_reported(denominator)
    if bottom == 0:
        return None
    return parse_reported(numerator) / bottom


def percent_exact(count: str, total: str) -> Decimal | None:
    ratio = point_ratio(count, total)
    if ratio is None:
        return None
    return ratio * Decimal(100)


def exact_on_printed_scale(printed: str, exact_proportion: Decimal) -> Decimal:
    """Rates printed above 1 and at most 100 are percents, matching the checks."""
    value = parse_reported(printed)
    if (value > 1 and value <= 100) or (value < -1 and value >= -100):
        return exact_proportion * Decimal(100)
    return exact_proportion


def mark_truncation(evidence: dict) -> None:
    evidence["note"] = CONSISTENT_TRUNCATION
