# Vendored from rngdetect (Apache-2.0).
# Copyright 2026 Dan Elton and the Metascience Observatory contributors.
# https://github.com/The-Metascience-Observatory/metascience-observatory-rng-detector
# PublicPapers added this attribution comment. The generator code is unchanged.

"""np.random.default_rng(seed) (PCG64) and np.random.Generator(np.random.MT19937(seed)).

Generator.standard_normal is a ziggurat that usually consumes one 64-bit word per draw and
Generator.random consumes exactly one, so blocks after other draws are (almost always)
windows of the pure stream; no parity variants are needed.
"""

from __future__ import annotations

import numpy as np


def _gen(rng: np.random.Generator, family: str, length: int) -> np.ndarray:
    if family == "uniform":
        return rng.random(length)
    if family == "normal":
        return rng.standard_normal(length)
    raise ValueError(family)


def generate_pcg64(family: str, alignment: str, seed: int, length: int) -> np.ndarray:
    return _gen(np.random.default_rng(seed), family, length)


def generate_mt19937(family: str, alignment: str, seed: int, length: int) -> np.ndarray:
    return _gen(np.random.Generator(np.random.MT19937(seed)), family, length)
