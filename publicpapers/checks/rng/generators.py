"""Standard streams the seeded-generator check compares against.

NumPy, Python random, Stata, VBA, and Excel come from the vendored rngdetect
implementations. R and MATLAB are reimplemented here; see NOTICE.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from publicpapers.checks.rng.vendor import atp, numpy_generator, numpy_legacy, python_random, stata, vba
from publicpapers.checks.rng.vendor.ndtri import ndtri

# First this many draws of each stream are cached and searched.
# 512 keeps a full 1,105-seed build on the order of a few seconds.
STREAM_LENGTH = 512
# MATLAB rng(0) and rng('default') initialize MT19937 with this seed.
MATLAB_DEFAULT_SEED = 5489
_MAX_U32 = 2**32 - 1
_MAX_I31 = 2**31 - 1


@dataclass(frozen=True)
class Spec:
    name: str
    generator: str
    distribution: str
    max_seed: int = _MAX_U32
    min_seed: int = 0


# Eighteen streams: the families a paper can hit with a common one-liner.
SPECS: tuple[Spec, ...] = (
    Spec("numpy_legacy:normal:even", "NumPy legacy np.random.randn", "normal"),
    Spec("numpy_legacy:normal:odd", "NumPy legacy np.random.randn", "normal"),
    Spec("numpy_legacy:uniform", "NumPy legacy np.random.uniform", "uniform"),
    Spec("numpy_legacy:integer", "NumPy legacy randint", "integer"),
    Spec("numpy_pcg64:normal", "NumPy Generator PCG64 normal", "normal"),
    Spec("numpy_pcg64:uniform", "NumPy Generator PCG64 uniform", "uniform"),
    Spec("numpy_mt19937:normal", "NumPy Generator MT19937 normal", "normal"),
    Spec("numpy_mt19937:uniform", "NumPy Generator MT19937 uniform", "uniform"),
    Spec("python_random:gauss", "Python random.gauss", "normal"),
    Spec("python_random:normalvariate", "Python random.normalvariate", "normal"),
    Spec("python_random:uniform", "Python random.random", "uniform"),
    Spec("r_mt:normal", "R rnorm", "normal", max_seed=_MAX_I31),
    Spec("r_mt:uniform", "R runif", "uniform", max_seed=_MAX_I31),
    Spec("matlab:normal", "MATLAB randn", "normal"),
    Spec("stata_mt64:uniform", "Stata runiform", "uniform", max_seed=_MAX_I31),
    Spec("stata_mt64:invnormal", "Stata invnormal", "normal", max_seed=_MAX_I31),
    Spec("atp_win:uniform", "Excel Analysis ToolPak uniform", "uniform", max_seed=32767),
    Spec("vba_randomize:uniform", "VBA Rnd", "uniform"),
)
SPEC_BY_NAME = {spec.name: spec for spec in SPECS}


def seeds_for(spec: Spec, seeds: list[int]) -> list[int]:
    """Seeds this stream can actually emit, in the caller's order."""
    out: list[int] = []
    seen: set[int] = set()
    for seed in seeds:
        mapped = int(seed)
        if spec.name.startswith("matlab"):
            mapped = MATLAB_DEFAULT_SEED if mapped == 0 else mapped
        if mapped < spec.min_seed or mapped > spec.max_seed or mapped in seen:
            continue
        seen.add(mapped)
        out.append(mapped)
    return out


def stream_many(name: str, seeds: list[int], length: int) -> np.ndarray:
    """``(len(seeds), length)`` float64 standard draws."""
    if length < 1:
        raise ValueError("length")
    if not seeds:
        return np.empty((0, length), dtype=np.float64)
    spec = SPEC_BY_NAME[name]
    usable = seeds_for(spec, seeds)
    if usable != list(seeds):
        raise ValueError("seeds are outside this generator's range")
    if name == "numpy_legacy:normal:even":
        return _rows(lambda seed: numpy_legacy.generate("normal", "even", seed, length), seeds)
    if name == "numpy_legacy:normal:odd":
        return _rows(lambda seed: numpy_legacy.generate("normal", "odd", seed, length), seeds)
    if name == "numpy_legacy:uniform":
        return _rows(lambda seed: numpy_legacy.generate("uniform", "", seed, length), seeds)
    if name == "numpy_legacy:integer":
        return _rows(lambda seed: _numpy_integers(seed, length), seeds)
    if name == "numpy_pcg64:normal":
        return _rows(lambda seed: numpy_generator.generate_pcg64("normal", "", seed, length), seeds)
    if name == "numpy_pcg64:uniform":
        return _rows(lambda seed: numpy_generator.generate_pcg64("uniform", "", seed, length), seeds)
    if name == "numpy_mt19937:normal":
        return _rows(lambda seed: numpy_generator.generate_mt19937("normal", "", seed, length), seeds)
    if name == "numpy_mt19937:uniform":
        return _rows(lambda seed: numpy_generator.generate_mt19937("uniform", "", seed, length), seeds)
    if name == "python_random:gauss":
        return _rows(lambda seed: python_random.generate("normal", "even", seed, length), seeds)
    if name == "python_random:normalvariate":
        return _rows(lambda seed: python_random.generate("normalvariate", "", seed, length), seeds)
    if name == "python_random:uniform":
        return _rows(lambda seed: python_random.generate("uniform", "", seed, length), seeds)
    if name == "r_mt:normal":
        return _rows(lambda seed: r_normal(seed, length), seeds)
    if name == "r_mt:uniform":
        return _rows(lambda seed: r_uniform(seed, length), seeds)
    if name == "matlab:normal":
        return _rows(lambda seed: matlab_normal(seed, length), seeds)
    if name == "stata_mt64:uniform":
        return np.asarray(stata.generate_many("mt64", "uniform", seeds, length), dtype=np.float64)
    if name == "stata_mt64:invnormal":
        return np.asarray(stata.generate_many("mt64", "invnormal", seeds, length), dtype=np.float64)
    if name == "atp_win:uniform":
        return np.asarray(atp.generate_many("atp_win", "uniform", seeds, length), dtype=np.float64)
    if name == "vba_randomize:uniform":
        return np.asarray(vba.generate_many("vba_randomize", "uniform", seeds, length), dtype=np.float64)
    raise ValueError(name)


def stream(name: str, seed: int, length: int) -> np.ndarray:
    return stream_many(name, [int(seed)], length)[0]


def _rows(fn, seeds: list[int]) -> np.ndarray:
    sample = fn(int(seeds[0]))
    out = np.empty((len(seeds), len(sample)), dtype=np.float64)
    out[0] = sample
    for i, seed in enumerate(seeds[1:], start=1):
        out[i] = fn(int(seed))
    return out


def _numpy_integers(seed: int, length: int) -> np.ndarray:
    rs = np.random.RandomState(seed)
    return rs.randint(0, 2**31, size=length).astype(np.float64)


def matlab_normal(seed: int, length: int) -> np.ndarray:
    """Box-Muller on the MT19937 uniforms that match MATLAB ``rand``.

    ``seed`` 0 is MATLAB ``rng(0)`` / ``rng('default')``, which is MT19937
    initialized with 5489. This is not MATLAB's ziggurat ``randn``.
    """
    mapped = MATLAB_DEFAULT_SEED if int(seed) == 0 else int(seed)
    rs = np.random.RandomState(mapped)
    # Pairs are (u0, u1), (u2, u3), ... so a longer stream extends a shorter one.
    draws = rs.random_sample(length * 2)
    u1 = np.clip(draws[0::2], 1e-12, 1.0 - 1e-12)
    u2 = draws[1::2]
    return np.sqrt(-2.0 * np.log(u1)) * np.cos(2.0 * np.pi * u2)


def matlab_uniform(seed: int, length: int) -> np.ndarray:
    """MATLAB ``rand`` after ``rng(seed)``. Seed 0 uses 5489."""
    mapped = MATLAB_DEFAULT_SEED if int(seed) == 0 else int(seed)
    return np.random.RandomState(mapped).random_sample(length)


# R's set.seed Mersenne Twister. The 69069 scramble and the (tempered + 1) / 2^32
# uniform are the initialization and the uniform step described for R's MT.
_N = 624
_M = 397
_MATRIX_A = 0x9908B0DF


def _r_unifs(seed: int, count: int) -> np.ndarray:
    seed &= 0xFFFFFFFF
    mt = [0] * _N
    for _ in range(50):
        seed = (69069 * seed + 1) & 0xFFFFFFFF
    for i in range(_N):
        seed = (69069 * seed + 1) & 0xFFFFFFFF
        mt[i] = seed
    mti = _N
    out = np.empty(count, dtype=np.float64)

    def draw() -> int:
        nonlocal mti
        if mti >= _N:
            for i in range(_N):
                x = (mt[i] & 0x80000000) + (mt[(i + 1) % _N] & 0x7FFFFFFF)
                xa = x >> 1
                if x & 1:
                    xa ^= _MATRIX_A
                mt[i] = mt[(i + _M) % _N] ^ xa
            mti = 0
        y = mt[mti]
        mti += 1
        y ^= y >> 11
        y ^= (y << 7) & 0x9D2C5680
        y ^= (y << 15) & 0xEFC60000
        y ^= y >> 18
        return y & 0xFFFFFFFF

    for i in range(count):
        out[i] = (draw() + 1.0) * (1.0 / 4294967296.0)
    return out


def r_uniform(seed: int, length: int) -> np.ndarray:
    return _r_unifs(int(seed), length)


def r_normal(seed: int, length: int) -> np.ndarray:
    """``rnorm`` by inversion: two uniforms per draw, then the inverse CDF.

    R combines the two uniforms for extra precision. The inverse CDF here is
    Acklam's approximation, which sits inside six printed decimal places of
    a correctly rounded normal quantile.
    """
    u = _r_unifs(int(seed), length * 2)
    big = 134217728.0  # 2^27
    u1 = u[0::2]
    u2 = u[1::2]
    combined = (np.floor(big * u1) + u2) / big
    combined = np.clip(combined, 1e-12, 1.0 - 1e-12)
    return np.asarray(ndtri(combined), dtype=np.float64)
