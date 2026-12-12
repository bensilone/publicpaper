"""Distribution tails used by the p-value check.

The formulas are the regularized incomplete beta (t and F) and the
regularized gamma (chi-square), evaluated with Lentz's continued fraction
from Numerical Recipes. z uses the complementary error function.
"""

from __future__ import annotations

import math

_FPMIN = 1.0e-300
_EPS = 3.0e-14
_MAXIT = 300


def _betacf(a: float, b: float, x: float) -> float:
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < _FPMIN:
        d = _FPMIN
    d = 1.0 / d
    h = d
    for m in range(1, _MAXIT + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < _FPMIN:
            d = _FPMIN
        c = 1.0 + aa / c
        if abs(c) < _FPMIN:
            c = _FPMIN
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < _FPMIN:
            d = _FPMIN
        c = 1.0 + aa / c
        if abs(c) < _FPMIN:
            c = _FPMIN
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < _EPS:
            break
    return h


def regularized_incomplete_beta(a: float, b: float, x: float) -> float:
    if a <= 0 or b <= 0:
        raise ValueError("beta parameters must be positive")
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ln_beta = math.lgamma(a) + math.lgamma(b) - math.lgamma(a + b)
    front = math.exp(a * math.log(x) + b * math.log(1.0 - x) - ln_beta)
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def _gamma_q_cf(s: float, x: float, gln: float) -> float:
    b = x + 1.0 - s
    c = 1.0 / _FPMIN
    d = 1.0 / b
    h = d
    for i in range(1, _MAXIT + 1):
        an = -i * (i - s)
        b += 2.0
        d = an * d + b
        if abs(d) < _FPMIN:
            d = _FPMIN
        c = b + an / c
        if abs(c) < _FPMIN:
            c = _FPMIN
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < _EPS:
            break
    return math.exp(-x + s * math.log(x) - gln) * h


def regularized_gamma_q(s: float, x: float) -> float:
    """Upper regularized gamma Q(s, x) = 1 - P(s, x)."""
    if s <= 0:
        raise ValueError("gamma shape must be positive")
    if x < 0:
        raise ValueError("gamma x must be non-negative")
    if x == 0:
        return 1.0
    gln = math.lgamma(s)
    if x < s + 1.0:
        ap = s
        summ = 1.0 / s
        delta = summ
        for _ in range(_MAXIT):
            ap += 1.0
            delta *= x / ap
            summ += delta
            if abs(delta) < abs(summ) * _EPS:
                break
        lower = summ * math.exp(-x + s * math.log(x) - gln)
        return max(0.0, min(1.0, 1.0 - lower))
    return max(0.0, min(1.0, _gamma_q_cf(s, x, gln)))


def student_t_two_tailed(t: float, df: float) -> float:
    if df <= 0:
        raise ValueError("df must be positive")
    t = abs(float(t))
    x = df / (df + t * t)
    return regularized_incomplete_beta(df / 2.0, 0.5, x)


def student_t_one_tailed_upper(t: float, df: float) -> float:
    """Upper-tail probability. Negative t returns a value above one half."""
    half = student_t_two_tailed(t, df) / 2.0
    if t >= 0:
        return half
    return 1.0 - half


def f_survival(f_stat: float, df1: float, df2: float) -> float:
    if df1 <= 0 or df2 <= 0:
        raise ValueError("F degrees of freedom must be positive")
    if f_stat <= 0:
        return 1.0
    x = df2 / (df2 + df1 * f_stat)
    return regularized_incomplete_beta(df2 / 2.0, df1 / 2.0, x)


def chi2_survival(x: float, df: float) -> float:
    if df <= 0:
        raise ValueError("df must be positive")
    if x <= 0:
        return 1.0
    return regularized_gamma_q(df / 2.0, x / 2.0)


def normal_two_tailed(z: float) -> float:
    return math.erfc(abs(float(z)) / math.sqrt(2.0))


def normal_one_tailed_upper(z: float) -> float:
    half = normal_two_tailed(z) / 2.0
    if z >= 0:
        return half
    return 1.0 - half
