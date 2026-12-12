"""GRIM: whether a printed mean can occur for integer data of size n.

A mean printed to D decimal places is possible when some integer total k
satisfies round-half-up(k / n, D) equal to the printed mean. This is the
Brown and Heathers granularity check. It applies to integer-valued
observations (counts, Likert items scored as integers).
"""

from __future__ import annotations

from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import decimal_places, parse_reported, round_half_up
from publicpapers.labels import CONSISTENT, NOT_APPLICABLE, STATISTICALLY_IMPOSSIBLE


def grim_totals(mean: str, n: int) -> list[int]:
    if n < 1:
        raise ExtractionError("n_must_be_positive", "n must be a positive integer.")
    places = decimal_places(mean)
    target = parse_reported(mean)
    ulp = Decimal(10) ** -places if places else Decimal(1)
    half = ulp / 2
    low = target - half
    high = target + half
    n_d = Decimal(n)
    k_start = int((low * n_d).to_integral_value(rounding=ROUND_FLOOR)) - 1
    k_end = int((high * n_d).to_integral_value(rounding=ROUND_CEILING)) + 1
    found: list[int] = []
    for k in range(k_start, k_end + 1):
        if round_half_up(Decimal(k) / n_d, places) == target:
            found.append(k)
    return found


def grim_result(extraction: dict) -> tuple[str, dict]:
    if extraction.get("integers") is False:
        return NOT_APPLICABLE, {"check": "grim", "reason": "not_integer_data"}
    mean = extraction.get("mean")
    n = extraction.get("n")
    if not isinstance(mean, str) or not isinstance(n, int) or isinstance(n, bool):
        raise ExtractionError(
            "incomplete",
            "A GRIM extraction needs mean as a string and n as an integer.",
        )
    totals = grim_totals(mean, n)
    label = CONSISTENT if totals else STATISTICALLY_IMPOSSIBLE
    return label, {
        "check": "grim",
        "consistent": bool(totals),
        "mean": mean.strip(),
        "n": n,
        "decimal_places": decimal_places(mean),
        "possible_totals": totals,
    }
