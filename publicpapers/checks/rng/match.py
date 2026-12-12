"""Affine search over cached streams.

For each stream and each offset k, fit value ≈ a + b · stream[k:k+n].
A candidate is kept when every fitted value rounds half-up to the printed
value. The scan uses a correlation prefilter so the request stays on CPU.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from publicpapers.checks.numbers import decimal_places, parse_reported
from publicpapers.checks.rng.generators import stream

# Windows inspected in float64 after the correlation prefilter.
_TOP = 32
# A match must be at least this surprising after counting the search.
CHANCE_MAX = 1e-3


@dataclass(frozen=True)
class Block:
    spec: str
    generator: str
    distribution: str
    seeds: np.ndarray
    data: np.ndarray  # float32, shape (seeds, length)


@dataclass(frozen=True)
class Match:
    spec: str
    generator: str
    distribution: str
    seed: int
    offset: int
    a: float
    b: float
    max_residual: float
    chance: float
    integer: bool


def search_streams(raws: list[str], blocks: list[Block], *, n_trials: int) -> Match | None:
    """Best affine match, or None when nothing clears the chance threshold."""
    if len(raws) < 8 or n_trials < 1:
        return None
    y, half = _targets(raws)
    if float(np.std(y)) < 1e-12:
        return None
    best: Match | None = None
    for block in blocks:
        found = _search_block(raws, y, half, block, n_trials)
        if found is not None and (best is None or _better(found, best)):
            best = found
    if best is None or best.chance > CHANCE_MAX:
        return None
    return best


def _better(left: Match, right: Match) -> bool:
    if left.chance != right.chance:
        return left.chance < right.chance
    if left.max_residual != right.max_residual:
        return left.max_residual < right.max_residual
    return (left.offset, left.seed, left.spec) < (right.offset, right.seed, right.spec)


def _targets(raws: list[str]) -> tuple[np.ndarray, np.ndarray]:
    """Printed values and one unit in the last place of each."""
    y = np.array([float(parse_reported(raw)) for raw in raws], dtype=np.float64)
    places = np.array([decimal_places(raw) for raw in raws], dtype=np.float64)
    # One unit in the last printed place. Integers use 1.
    tol = np.power(10.0, -places)
    return y, tol


def _search_block(
    raws: list[str],
    y: np.ndarray,
    half: np.ndarray,
    block: Block,
    n_trials: int,
) -> Match | None:
    data = block.data
    if data.size == 0 or data.shape[1] < y.size:
        return None
    score, good = _correlation(data, y)
    if not np.any(good):
        return None
    score = np.where(good, score, 0.0)
    flat = score.ravel()
    take = min(_TOP, int(flat.size))
    if take < 1:
        return None
    chosen = np.argpartition(flat, -take)[-take:]
    chosen = chosen[np.argsort(flat[chosen])[::-1]]
    n = y.size
    width = data.shape[1] - n + 1
    best: Match | None = None
    integer = all(decimal_places(raw) == 0 for raw in raws)
    for index in chosen:
        if flat[index] < 0.5:
            break
        row, offset = divmod(int(index), width)
        seed = int(block.seeds[row])
        window = stream(block.spec, seed, offset + n)[offset:]
        fitted = _fit(window, y)
        if fitted is None:
            continue
        a, b, pred = fitted
        ok, residual = _within_precision(pred, raws)
        if not ok:
            continue
        chance = _chance(y, half, n_trials)
        found = Match(
            spec=block.spec,
            generator=block.generator,
            distribution=block.distribution,
            seed=seed,
            offset=offset,
            a=a,
            b=b,
            max_residual=residual,
            chance=chance,
            integer=integer,
        )
        if best is None or _better(found, best):
            best = found
    return best


def _correlation(data: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Absolute Pearson r for every window. ``data`` is float32 (seeds, length)."""
    z = np.asarray(data, dtype=np.float64)
    n = y.size
    m, length = z.shape
    zeros = np.zeros((m, 1), dtype=np.float64)
    c1 = np.concatenate([zeros, np.cumsum(z, axis=1)], axis=1)
    c2 = np.concatenate([zeros, np.cumsum(z * z, axis=1)], axis=1)
    sum_z = c1[:, n:] - c1[:, : length - n + 1]
    sum_z2 = c2[:, n:] - c2[:, : length - n + 1]
    nfft = 1 << (length + n - 2).bit_length()
    freq = np.fft.rfft(z, n=nfft, axis=1) * np.fft.rfft(y[::-1], n=nfft)
    corr = np.fft.irfft(freq, n=nfft, axis=1)
    sum_yz = corr[:, n - 1 : length]
    sum_y = float(y.sum())
    y_ss = float(n * np.dot(y, y) - sum_y * sum_y)
    num = n * sum_yz - sum_z * sum_y
    den = n * sum_z2 - sum_z * sum_z
    good = (den > 1e-8) & (y_ss > 1e-8)
    score = np.zeros(num.shape, dtype=np.float64)
    np.divide(np.abs(num), np.sqrt(den * y_ss), out=score, where=good)
    return score, good


def _fit(window: np.ndarray, y: np.ndarray) -> tuple[float, float, np.ndarray] | None:
    z = np.asarray(window, dtype=np.float64)
    if z.shape != y.shape or float(np.std(z)) < 1e-15:
        return None
    b, a = np.polyfit(z, y, 1)
    return float(a), float(b), a + b * z


def _within_precision(pred: np.ndarray, raws: list[str]) -> tuple[bool, float]:
    worst = 0.0
    for value, raw in zip(pred, raws):
        places = decimal_places(raw)
        target = float(parse_reported(raw))
        tol = 10.0 ** (-places) if places else 1.0
        # A sliver past the last place covers binary rounding of the fit.
        delta = abs(float(value) - target)
        if delta > tol + tol * 1e-6 + 1e-12:
            return False, worst
        worst = max(worst, delta)
    return True, worst


def _chance(y: np.ndarray, half: np.ndarray, n_trials: int) -> float:
    scale = float(np.std(y))
    if scale < 1e-15:
        return 1.0
    rel = min(1.0, float(np.max(half)) / scale)
    # Two parameters, a and b, are fitted. Each remaining point has to land
    # in its own printed bin.
    p_window = rel ** max(y.size - 2, 1)
    return min(1.0, n_trials * p_window)
