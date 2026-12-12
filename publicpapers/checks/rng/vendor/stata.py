# Vendored from rngdetect (Apache-2.0).
# Copyright 2026 Dan Elton and the Metascience Observatory contributors.
# https://github.com/The-Metascience-Observatory/metascience-observatory-rng-detector
# Modified for PublicPapers: scipy.special.ndtri is replaced by vendor/ndtri.py.

"""Stata's generators: mt64 (Stata 14+, default) and kiss32 (Stata 13 and earlier).

Both are reimplemented bit-exactly from Stata's own documentation and checked against the
reference values printed in the manuals ([R] set seed, [FN] Random-number functions):

mt64   `set seed s` is the reference MT19937-64 init_genrand64(s); runiform() is the top
       53 bits of each 64-bit output times 2^-53. Stata 14+ manual: seed 123456789 (the
       launch seed) -> 0.348871704556195, 0.266885709753138; seed 472195 ->
       0.713028143573182, 0.920524469911484; seed 12345 -> .3576297 .4004426 .6893833.
kiss32 Marsaglia's KISS: x <- 69069x + 1234567, y xorshift (13, 17, 5), two 16-bit
       multiply-with-carry words z (65184) and w (63663); R = x + y + z + 2^16 w mod 2^32,
       runiform() = R / 2^32 with zeros skipped. `set seed s` sets x0 = s, restarts y, z, w
       at their defaults and discards the first 100 outputs, except for s = 123456789 (the
       launch state), which discards none. Stata 13 manual: launch -> 0.136984078446403146,
       0.643220667960122228; seed 472195 -> 0.247166610788553953, 0.593119932804256678.

Families
  uniform    runiform(), runiform(a,b), and runiformint/floor() of them (affine images).
  invnormal  invnormal(runiform()) - the classic Stata idiom for normal draws, and the only
             way before rnormal() existed (Stata 10.1); one uniform per draw.
  normal     rnormal(): Marsaglia-MacLaren-Bray rectangle-wedge-tail with Walker alias
             tables, not documented exactly enough to reimplement, so these streams come
             from scripts/stata_export_rnormal.do (like the MATLAB randn export) and the
             spec is skipped at index-build time without the export.
"""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np

# Stata sets the seed to 123456789 at every launch ([R] set seed; confirmed by StataCorp on
# Statalist), unchanged across versions and kept when Stata 14 moved to mt64. A fresh session's
# stream therefore equals `set seed 123456789` only up to the first draw: once numbers have been
# generated the state has moved on. User seeds must lie in 0 .. 2^31-1.
LAUNCH_SEED = 123456789
_U64 = np.uint64
_NN, _MM = 312, 156
_MATRIX_A = _U64(0xB5026F5AA96619E9)
_UM, _LM = _U64(0xFFFFFFFF80000000), _U64(0x7FFFFFFF)


# ---------------------------------------------------------------- mt64 (vectorised over seeds)
def _mt64_init(seeds: np.ndarray) -> np.ndarray:
    mt = np.empty((len(seeds), _NN), dtype=_U64)
    mt[:, 0] = seeds.astype(_U64)
    mul = _U64(6364136223846793005)
    with np.errstate(over="ignore"):
        for i in range(1, _NN):
            p = mt[:, i - 1]
            mt[:, i] = mul * (p ^ (p >> _U64(62))) + _U64(i)
    return mt


def _mag(y: np.ndarray) -> np.ndarray:
    return np.where((y & _U64(1)).astype(bool), _MATRIX_A, _U64(0))


def _mt64_twist(mt: np.ndarray) -> None:
    n, m = _NN, _MM
    y = (mt[:, :n - m] & _UM) | (mt[:, 1:n - m + 1] & _LM)
    mt[:, :n - m] = mt[:, m:] ^ (y >> _U64(1)) ^ _mag(y)
    y = (mt[:, n - m:n - 1] & _UM) | (mt[:, n - m + 1:n] & _LM)
    mt[:, n - m:n - 1] = mt[:, :m - 1] ^ (y >> _U64(1)) ^ _mag(y)
    y = (mt[:, n - 1] & _UM) | (mt[:, 0] & _LM)
    mt[:, n - 1] = mt[:, m - 1] ^ (y >> _U64(1)) ^ _mag(y)


def _temper(x: np.ndarray) -> np.ndarray:
    x = x ^ ((x >> _U64(29)) & _U64(0x5555555555555555))
    x = x ^ ((x << _U64(17)) & _U64(0x71D67FFFEDA60000))
    x = x ^ ((x << _U64(37)) & _U64(0xFFF7EEE000000000))
    return x ^ (x >> _U64(43))


def mt64_uniform(seeds, length: int) -> np.ndarray:
    seeds = np.asarray(seeds, dtype=np.int64)
    mt = _mt64_init(seeds)
    out = np.empty((len(seeds), length), dtype=np.float64)
    for k in range(0, length, _NN):
        _mt64_twist(mt)
        take = min(_NN, length - k)
        out[:, k:k + take] = (_temper(mt[:, :take]) >> _U64(11)).astype(np.float64) * 2.0 ** -53
    return out


# ---------------------------------------------------------------- kiss32 (vectorised over seeds)
def _kiss32_raw(seeds: np.ndarray, length: int) -> np.ndarray:
    M = _U64(0xFFFFFFFF)
    x = seeds.astype(_U64)
    y = np.full_like(x, 521288629)
    z = np.full_like(x, 362436069)
    w = np.full_like(x, 2262615)
    out = np.empty((len(seeds), length), dtype=_U64)
    for k in range(length):
        x = (_U64(69069) * x + _U64(1234567)) & M
        y = y ^ ((y << _U64(13)) & M)
        y = y ^ (y >> _U64(17))
        y = y ^ ((y << _U64(5)) & M)
        z = _U64(65184) * (z & _U64(0xFFFF)) + (z >> _U64(16))
        w = _U64(63663) * (w & _U64(0xFFFF)) + (w >> _U64(16))
        out[:, k] = (x + y + z + ((w << _U64(16)) & M)) & M
    return out


def kiss32_uniform(seeds, length: int) -> np.ndarray:
    seeds = np.asarray(seeds, dtype=np.int64)
    extra = 8                                         # room for skipped zeros (probability 2^-32 each)
    raw = _kiss32_raw(seeds, 100 + length + extra)
    out = np.empty((len(seeds), length), dtype=np.float64)
    for i, s in enumerate(seeds):
        r = raw[i, 0 if s == LAUNCH_SEED else 100:]
        r = r[r != 0][:length]
        out[i] = r.astype(np.float64) * 2.0 ** -32
    return out


# ---------------------------------------------------------------- rnormal export
def export_dir() -> Path:
    env = os.environ.get("RNGDETECT_STATA_EXPORT")
    return Path(env).expanduser() if env else Path.home() / ".cache" / "rngdetect" / "stata_export"


def _load_rnormal(rng: str, seeds: list[int], length: int) -> np.ndarray:
    d = export_dir()
    seeds_f, data_f = d / "seeds.txt", d / f"rnormal_{rng}.bin"
    if not (seeds_f.exists() and data_f.exists()):
        raise RuntimeError(f"no Stata rnormal export in {d} (run scripts/stata_export_rnormal.do in Stata)")
    have = [int(s) for s in seeds_f.read_text().split()]
    arr = np.fromfile(data_f, dtype="<f8")
    L = arr.size // len(have)
    if L * len(have) != arr.size or L < length:
        raise RuntimeError(f"Stata export has {L} draws per seed, {length} needed")
    arr = arr.reshape(len(have), L)[:, :length]
    row = {s: i for i, s in enumerate(have)}
    missing = [s for s in seeds if s not in row]
    if missing:
        raise RuntimeError(f"Stata export lacks {len(missing)} seeds (e.g. {missing[:5]})")
    return np.stack([arr[row[s]] for s in seeds])


# ---------------------------------------------------------------- registry entry points
def generate_many(rng: str, family: str, seeds: list[int], length: int) -> np.ndarray:
    if family == "normal":
        return _load_rnormal(rng, seeds, length)
    u = (mt64_uniform if rng == "mt64" else kiss32_uniform)(seeds, length)
    if family == "uniform":
        return u
    if family == "invnormal":
        from publicpapers.checks.rng.vendor.ndtri import ndtri
        return ndtri(u)
    raise ValueError(family)


def generate(rng: str, family: str, seed: int, length: int) -> np.ndarray:
    return generate_many(rng, family, [seed], length)[0]
