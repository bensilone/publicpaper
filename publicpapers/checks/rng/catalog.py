"""Cached stream blocks. Built once per seed list and reused across requests."""

from __future__ import annotations

import threading

import numpy as np

from publicpapers.checks.rng.generators import SPECS, STREAM_LENGTH, Spec, seeds_for, stream_many
from publicpapers.checks.rng.match import Block
from publicpapers.checks.rng.vendor.seeds import default_seeds

# Searched before the rest of the 1,105-seed list. A very strong hit stops there.
PRIORITY_SEEDS = (
    0, 1, 2, 3, 4, 5, 7, 10, 11, 12, 13, 42, 100, 123, 456, 666, 777, 999,
    1000, 1234, 12345, 5489, 9999, 2020, 2024, 2025, 2026,
)

_lock = threading.Lock()
_cache: dict[tuple, list[Block]] = {}
_seeds: list[int] | None = None
_length: int | None = None


def use_seeds(seeds: list[int], length: int = 64) -> None:
    """Test hook. The next search uses this seed list and then caches it."""
    global _seeds, _length
    with _lock:
        _seeds = [int(seed) for seed in seeds]
        _length = int(length)
        _cache.clear()


def reset_catalog() -> None:
    """Return to the full seed list. Clears the cache."""
    global _seeds, _length
    with _lock:
        _seeds = None
        _length = None
        _cache.clear()


def active_seeds() -> list[int]:
    with _lock:
        if _seeds is not None:
            return list(_seeds)
    return list(default_seeds())


def active_length() -> int:
    with _lock:
        if _length is not None:
            return _length
    return STREAM_LENGTH


def trial_count(n_values: int) -> int:
    """Windows in the configured seed list, including seeds not scanned yet."""
    seeds = active_seeds()
    offsets = max(active_length() - n_values + 1, 0)
    total = 0
    for spec in SPECS:
        total += len(seeds_for(spec, seeds)) * offsets
    return max(total, 1)


def search_passes() -> list[list[Block]]:
    """Common seeds first, then the rest of the configured list."""
    seeds = active_seeds()
    length = active_length()
    priority_set = set(PRIORITY_SEEDS)
    priority = [seed for seed in seeds if seed in priority_set]
    rest = [seed for seed in seeds if seed not in priority_set]
    if not priority or not rest:
        return [build_blocks(seeds, length)]
    return [build_blocks(priority, length), build_blocks(rest, length)]


def build_blocks(
    seeds: list[int],
    length: int,
    names: list[str] | None = None,
) -> list[Block]:
    key = (tuple(int(seed) for seed in seeds), int(length), tuple(names) if names else None)
    with _lock:
        cached = _cache.get(key)
        if cached is not None:
            return cached
    specs = [spec for spec in SPECS if names is None or spec.name in names]
    blocks = [_block(spec, list(seeds), int(length)) for spec in specs]
    blocks = [block for block in blocks if block.data.size]
    with _lock:
        _cache[key] = blocks
    return blocks


def _block(spec: Spec, seeds: list[int], length: int) -> Block:
    usable = seeds_for(spec, seeds)
    if not usable:
        return Block(spec.name, spec.generator, spec.distribution, np.empty(0, dtype=np.int64), np.empty((0, length), dtype=np.float32))
    values = stream_many(spec.name, usable, length)
    return Block(
        spec.name,
        spec.generator,
        spec.distribution,
        np.asarray(usable, dtype=np.int64),
        np.asarray(values, dtype=np.float32),
    )
