"""GRIMMER: whether a printed mean and sample SD can occur together.

Integer observations of size n have a discrete set of (sum, sum of squares)
pairs. The printed mean must pass GRIM. The printed SD, using the sample
divisor n - 1 unless the extraction says otherwise, must be the half-up
rounding of the SD of some integer sample with that sum. Optional ``low``
and ``high`` restrict the scale, which is the right constraint for a
Likert item.

The existence search walks non-increasing integer tuples inside the
Cauchy bound |x| <= sqrt(sum of squares), pruned by the balanced minimum
sum of squares. It was checked against exhaustive enumeration for small
bounds. If the search hits its node cap, the result is not_applicable with
the grimmer_inconclusive sub-label. The SD is not treated as impossible.
"""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from publicpapers.checks.errors import ExtractionError, IncompleteSearch
from publicpapers.checks.grim import grim_totals
from publicpapers.checks.numbers import (
    decimal_places,
    parse_reported,
    require_int,
    require_number_str,
    round_half_up,
)
from publicpapers.labels import (
    CONSISTENT,
    GRIMMER_INCONCLUSIVE,
    NOT_APPLICABLE,
    STATISTICALLY_IMPOSSIBLE,
)

_NODE_CAP = 2_000_000
# Above this size the integer search is not diagnostic and the recursion
# cannot finish. The result is not_applicable, not a server error.
GRIMMER_MAX_N = 200


def min_sum_squares(n: int, total: int) -> int:
    if n <= 0:
        raise ValueError("n must be positive")
    q = math.floor(total / n)
    r = total - q * n
    return (n - r) * q * q + r * (q + 1) * (q + 1)


def max_sum_squares(n: int, total: int, lo: int, hi: int) -> int | None:
    if total < lo * n or total > hi * n:
        return None
    span = hi - lo
    if span < 0:
        return None
    if span == 0:
        return n * lo * lo
    extra = total - lo * n
    full, rem = divmod(extra, span)
    ss = full * hi * hi
    rest = n - full
    if rest > 0:
        ss += (lo + rem) ** 2
        ss += (rest - 1) * lo * lo
    return ss


def _realizable(
    n: int,
    total: int,
    sum_sq: int,
    lo: int,
    hi: int,
    node_cap: int | None = None,
) -> bool | None:
    """True, False, or None when the node cap is hit."""
    if node_cap is None:
        node_cap = _NODE_CAP
    if n <= 0:
        return False
    if (sum_sq - total) & 1:
        return False
    if sum_sq < min_sum_squares(n, total):
        return False
    if max_sum_squares(n, total, lo, hi) is None:
        return False
    if sum_sq > max_sum_squares(n, total, lo, hi):  # type: ignore[operator]
        return False
    nodes = [0]

    def dfs(m: int, sm: int, sq: int, prev: int) -> bool | None:
        nodes[0] += 1
        if nodes[0] > node_cap:
            return None
        if m == 1:
            x = sm
            return bool(x <= prev and lo <= x <= hi and x * x == sq)
        if sq < min_sum_squares(m, sm):
            return False
        max_x = min(prev, hi, sm - lo * (m - 1))
        min_x = max(lo, sm - prev * (m - 1))
        if max_x < min_x:
            return False
        lo_b, hi_b = min_x, max_x
        best: int | None = None
        while lo_b <= hi_b:
            mid = (lo_b + hi_b) // 2
            rest = sm - mid
            if rest > mid * (m - 1):
                lo_b = mid + 1
                continue
            if rest < lo * (m - 1):
                hi_b = mid - 1
                continue
            if mid * mid + min_sum_squares(m - 1, rest) <= sq:
                best = mid
                lo_b = mid + 1
            else:
                hi_b = mid - 1
        if best is None:
            return False
        x = best
        while x >= min_x:
            rest_s = sm - x
            rest_q = sq - x * x
            if rest_s > x * (m - 1):
                break
            if rest_q >= 0:
                ans = dfs(m - 1, rest_s, rest_q, x)
                if ans is None:
                    return None
                if ans:
                    return True
            x -= 1
        return False

    return dfs(n, total, sum_sq, hi)


def _sd_from_sum_squares(
    sum_sq: int,
    total: int,
    n: int,
    *,
    population: bool,
) -> Decimal | None:
    n_d = Decimal(n)
    ssd = Decimal(sum_sq) - (Decimal(total) ** 2) / n_d
    if ssd < 0:
        return None
    denom = n_d if population else n_d - 1
    if denom <= 0:
        return None
    variance = ssd / denom
    if variance < 0:
        return None
    return variance.sqrt()


def _candidate_sum_squares(
    total: int,
    n: int,
    sd: str,
    *,
    population: bool,
) -> list[int]:
    places = decimal_places(sd)
    target = parse_reported(sd)
    if target < 0:
        raise ExtractionError("sd_must_be_non_negative", "sd must be zero or positive.")
    ulp = Decimal(10) ** -places if places else Decimal(1)
    low = target - ulp / 2
    high = target + ulp / 2
    if high <= 0:
        return []
    if low < 0:
        low = Decimal(0)
    denom = Decimal(n if population else n - 1)
    shift = (Decimal(total) ** 2) / Decimal(n)
    q_low = low ** 2 * denom + shift
    q_high = high ** 2 * denom + shift
    start = int(q_low.to_integral_value(rounding=ROUND_FLOOR)) - 1
    end = int(q_high.to_integral_value(rounding=ROUND_CEILING)) + 1
    if end - start > 20_000:
        raise IncompleteSearch()
    found: list[int] = []
    minimum = min_sum_squares(n, total)
    for q in range(max(start, minimum), end + 1):
        if (q - total) & 1:
            continue
        rebuilt = _sd_from_sum_squares(q, total, n, population=population)
        if rebuilt is None:
            continue
        if round_half_up(rebuilt, places) == target:
            found.append(q)
    return found


def _bounds(extraction: dict, sum_sq_hint: int) -> tuple[int, int]:
    hard = int(math.isqrt(max(sum_sq_hint, 0))) + 1
    lo = -hard
    hi = hard
    if extraction.get("low") is not None:
        lo = max(lo, require_int(extraction.get("low"), "low"))
    if extraction.get("high") is not None:
        hi = min(hi, require_int(extraction.get("high"), "high"))
    return lo, hi


def grimmer_result(extraction: dict) -> tuple[str, dict]:
    if extraction.get("integers") is False:
        return NOT_APPLICABLE, {"check": "grimmer", "reason": "not_integer_data"}
    mean = require_number_str(extraction.get("mean"), "mean")
    sd = require_number_str(extraction.get("sd"), "sd")
    n = require_int(extraction.get("n"), "n")
    if n < 2:
        return NOT_APPLICABLE, {"check": "grimmer", "reason": "n_below_2"}
    if n >= GRIMMER_MAX_N:
        return NOT_APPLICABLE, {
            "check": "grimmer",
            "reason": "not_diagnostic_at_this_sample_size",
            "n": n,
            "message": (
                f"GRIMMER is not diagnostic at this sample size (n={n}). "
                f"The integer search applies below n={GRIMMER_MAX_N}."
            ),
        }
    population = str(extraction.get("sd_kind") or "sample").lower() == "population"
    totals = grim_totals(mean, n)
    evidence = {
        "check": "grimmer",
        "mean": mean,
        "sd": sd,
        "n": n,
        "sd_kind": "population" if population else "sample",
        "sd_divisor": "n" if population else "n-1",
    }
    if extraction.get("low") is not None:
        evidence["low"] = extraction["low"]
    if extraction.get("high") is not None:
        evidence["high"] = extraction["high"]
    if not totals:
        evidence["consistent"] = False
        evidence["reason"] = "mean_fails_grim"
        return STATISTICALLY_IMPOSSIBLE, evidence

    saw_candidate = False
    try:
        for total in totals:
            candidates = _candidate_sum_squares(total, n, sd, population=population)
            if not candidates:
                continue
            saw_candidate = True
            # Prefer sums of squares near the printed SD; the list is already ordered.
            for sum_sq in candidates:
                lo, hi = _bounds(extraction, sum_sq)
                answer = _realizable(n, total, sum_sq, lo, hi)
                if answer is None:
                    raise IncompleteSearch()
                if answer:
                    evidence["consistent"] = True
                    evidence["total"] = total
                    evidence["sum_of_squares"] = sum_sq
                    return CONSISTENT, evidence
    except IncompleteSearch:
        return _inconclusive(evidence)
    evidence["consistent"] = False
    evidence["reason"] = (
        "sum_of_squares_not_realizable" if saw_candidate else "no_sum_of_squares_in_rounding_bin"
    )
    return STATISTICALLY_IMPOSSIBLE, evidence


def _inconclusive(evidence: dict) -> tuple[str, dict]:
    """Terminal not_applicable. The search did not prove the SD impossible."""
    evidence = dict(evidence)
    evidence["reason"] = GRIMMER_INCONCLUSIVE
    evidence["note"] = GRIMMER_INCONCLUSIVE
    evidence["message"] = (
        "GRIMMER stopped before it could decide whether the printed mean and "
        "SD can occur together. The item is recorded as not applicable."
    )
    return NOT_APPLICABLE, evidence
