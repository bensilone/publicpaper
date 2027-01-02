"""Rates, Wilson intervals, and sample-size suppression."""

from __future__ import annotations

import math

Z95 = 1.959963984540054


def wilson_interval(successes: int, n: int, z: float = Z95) -> tuple[float, float]:
    """Wilson score interval for a binomial proportion. Returns fractions."""
    if n <= 0:
        return (0.0, 0.0)
    successes = max(0, min(int(successes), int(n)))
    n = int(n)
    phat = successes / n
    z2 = z * z
    denom = 1.0 + z2 / n
    centre = phat + z2 / (2.0 * n)
    margin = z * math.sqrt((phat * (1.0 - phat) + z2 / (4.0 * n)) / n)
    low = max(0.0, (centre - margin) / denom)
    high = min(1.0, (centre + margin) / denom)
    return (low, high)


def rate_payload(
    *,
    numerator: int,
    denominator: int,
    min_n: int,
    scale: float = 1.0,
) -> dict:
    """A rate with n, a Wilson interval, and suppression below min_n."""
    n = max(0, int(denominator))
    k = max(0, int(numerator))
    suppressed = n < max(1, int(min_n))
    low, high = wilson_interval(k, n) if n else (0.0, 0.0)
    rate = (k / n) * scale if n else 0.0
    return {
        "numerator": k,
        "n": n,
        "rate": None if suppressed else rate,
        "ci_low": None if suppressed else low * scale,
        "ci_high": None if suppressed else high * scale,
        "suppressed": suppressed,
        "min_n": int(min_n),
    }
