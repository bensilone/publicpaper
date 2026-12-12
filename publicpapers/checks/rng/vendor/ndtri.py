"""Inverse standard normal CDF.

Peter J. Acklam's rational approximation, which he placed in the public domain.
Used in place of scipy.special.ndtri by the vendored Stata and VBA streams.
Relative error is about 1e-9, inside a printed precision of 6 decimal places.
"""

from __future__ import annotations

import numpy as np

_A = np.array(
    [
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    ]
)
_B = np.array(
    [
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    ]
)
_C = np.array(
    [
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    ]
)
_D = np.array(
    [
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    ]
)
_P_LOW = 0.02425


def _poly(c: np.ndarray, x: np.ndarray) -> np.ndarray:
    y = np.zeros(np.shape(x), dtype=np.float64) + c[0]
    for coef in c[1:]:
        y = y * x + coef
    return y


def ndtri(p) -> np.ndarray:
    """Quantile of the standard normal. Shape follows ``p``."""
    prob = np.asarray(p, dtype=np.float64)
    out = np.empty(prob.shape, dtype=np.float64)
    low = prob < _P_LOW
    high = prob > 1.0 - _P_LOW
    mid = ~low & ~high
    if np.any(low):
        q = np.sqrt(-2.0 * np.log(prob[low]))
        out[low] = _poly(_C, q) / (1.0 + _poly(_D, q) * q)
    if np.any(high):
        q = np.sqrt(-2.0 * np.log(1.0 - prob[high]))
        out[high] = -_poly(_C, q) / (1.0 + _poly(_D, q) * q)
    if np.any(mid):
        q = prob[mid] - 0.5
        r = q * q
        out[mid] = q * _poly(_A, r) / (1.0 + _poly(_B, r) * r)
    out = np.where(prob <= 0, -np.inf, out)
    out = np.where(prob >= 1, np.inf, out)
    return out if out.shape else float(out)
