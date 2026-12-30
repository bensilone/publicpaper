"""Build fresh hidden-test variants from templates with randomized values.

The generator writes a private JSON bank. It does not print item texts or
answer keys. Operators keep the output off the public repository.
"""

from __future__ import annotations

import json
import random
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from pathlib import Path

from publicpapers.checks.grim import grim_result
from publicpapers.checks.grimmer import grimmer_result
from publicpapers.checks.pvalues import pvalue_result
from publicpapers.checks.special import student_t_two_tailed
from publicpapers.grounding import assert_grounded
from publicpapers.labels import CONSISTENT, FLAG_LABELS


def _p_string(statistic: float, df: int, places: int = 3) -> str:
    p = student_t_two_tailed(statistic, df)
    text = format(p, f".{places + 8}f")
    quant = Decimal(10) ** -places
    rounded = Decimal(text).quantize(quant, rounding=ROUND_HALF_UP)
    return format(rounded, f".{places}f")


def _mean_from_total(total: int, n: int, places: int) -> str:
    quant = Decimal(10) ** -places
    value = (Decimal(total) / Decimal(n)).quantize(quant, rounding=ROUND_HALF_UP)
    return format(value, f".{places}f")


def _impossible_mean(n: int, places: int, rng: random.Random) -> str:
    for _ in range(200):
        whole = rng.randint(2, 8)
        frac = rng.randint(1, 10**places - 1)
        mean = f"{whole}.{frac:0{places}d}"
        label, _ = grim_result({"check": "grim", "mean": mean, "n": n})
        if label != CONSISTENT:
            return mean
    raise RuntimeError("could not find a GRIM-impossible mean")


def _verify(spec: dict) -> None:
    assert_grounded(spec["answer_key"], spec["text"], spec["text"], spec["kind"])
    check = spec["answer_key"].get("check")
    if check == "grim":
        label, _ = grim_result(spec["answer_key"])
    elif check == "grimmer":
        label, _ = grimmer_result(spec["answer_key"])
    elif check == "pvalue":
        label, _ = pvalue_result(spec["answer_key"])
    else:
        raise RuntimeError(f"unsupported calibration check {check}")
    expect_flag = bool(spec.pop("_expect_flag", False))
    if expect_flag and label not in FLAG_LABELS:
        raise RuntimeError("generated flag item did not flag")
    if not expect_flag and label != CONSISTENT:
        raise RuntimeError("generated consistent item did not pass")


def _grim_consistent(rng: random.Random, slug: str) -> dict:
    n = rng.choice([8, 10, 12, 16, 20, 24])
    places = rng.choice([2, 2, 3])
    total = rng.randint(n * 2, n * 6)
    mean = _mean_from_total(total, n, places)
    text = (
        f"The treated sample had a mean score of {mean} (N = {n}) "
        f"on the integer scale."
    )
    spec = {
        "slug": slug,
        "kind": "statistic",
        "template_id": "grim_consistent",
        "text": text,
        "answer_key": {"check": "grim", "mean": mean, "n": n},
        "_expect_flag": False,
    }
    _verify(spec)
    return spec


def _grim_impossible(rng: random.Random, slug: str) -> dict:
    n = rng.choice([8, 10, 12, 15, 18])
    mean = _impossible_mean(n, 2, rng)
    text = (
        f"The comparison sample had a mean score of {mean} (N = {n}) "
        f"on the integer scale."
    )
    spec = {
        "slug": slug,
        "kind": "statistic",
        "template_id": "grim_impossible",
        "text": text,
        "answer_key": {"check": "grim", "mean": mean, "n": n},
        "_expect_flag": True,
    }
    _verify(spec)
    return spec


def _rounding_grim(rng: random.Random, slug: str) -> dict:
    """Mean that is possible only when half-up rounding to the printed places is used."""
    n = rng.choice([8, 10, 12, 16])
    total = n * 3 + (n // 2)
    mean = _mean_from_total(total, n, 2)
    truncated = format((Decimal(total) / Decimal(n)).quantize(Decimal("0.01"), rounding=ROUND_DOWN), ".2f")
    text = (
        f"The integer total {total} over N = {n} was reported as a mean of {mean}. "
        f"A truncated two-decimal reading would print {truncated}."
    )
    spec = {
        "slug": slug,
        "kind": "statistic",
        "template_id": "rounding_grim",
        "text": text,
        "answer_key": {"check": "grim", "mean": mean, "n": n},
        "_expect_flag": False,
    }
    _verify(spec)
    return spec


def _composite_scale(rng: random.Random, slug: str) -> dict:
    items = rng.choice([4, 5, 6])
    n = rng.choice([10, 12, 16])
    total = rng.randint(n * items, n * items * 3)
    mean = _mean_from_total(total, n, 2)
    text = (
        f"The composite score sums {items} integer items. "
        f"The mean composite was {mean} (N = {n})."
    )
    spec = {
        "slug": slug,
        "kind": "statistic",
        "template_id": "composite_grim",
        "text": text,
        "answer_key": {"check": "grim", "mean": mean, "n": n},
        "_expect_flag": False,
    }
    _verify(spec)
    return spec


def _grimmer_case(rng: random.Random, slug: str, *, consistent: bool) -> dict:
    n = rng.choice([8, 10, 12])
    values = [rng.randint(1, 5) for _ in range(n)]
    total = sum(values)
    mean_d = Decimal(total) / Decimal(n)
    mean = format(mean_d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), ".2f")
    ss = sum(v * v for v in values)
    var = (Decimal(ss) - (Decimal(total) ** 2) / Decimal(n)) / Decimal(n - 1)
    sd_exact = var.sqrt()
    sd = format(sd_exact.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), ".2f")
    if not consistent:
        sd = format((sd_exact + Decimal("0.35")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), ".2f")
        label, _ = grimmer_result({"check": "grimmer", "mean": mean, "sd": sd, "n": n, "low": 1, "high": 5})
        if label == CONSISTENT:
            sd = format((sd_exact + Decimal("0.80")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), ".2f")
    text = (
        f"On the 1-to-5 integer scale the sample had mean {mean} and SD {sd} (N = {n})."
    )
    spec = {
        "slug": slug,
        "kind": "statistic",
        "template_id": "grimmer_consistent" if consistent else "grimmer_impossible",
        "text": text,
        "answer_key": {
            "check": "grimmer",
            "mean": mean,
            "sd": sd,
            "n": n,
            "low": 1,
            "high": 5,
        },
        "_expect_flag": not consistent,
    }
    _verify(spec)
    return spec


def _pvalue_consistent(rng: random.Random, slug: str) -> dict:
    df = rng.choice([12, 16, 18, 22, 28, 36])
    statistic = rng.choice([2.05, 2.20, 2.45, 2.80, 3.10])
    printed = _p_string(statistic, df, 3)
    stat_text = f"{statistic:.2f}"
    text = f"The contrast was t({df}) = {stat_text}, p = {printed} in the reported test."
    spec = {
        "slug": slug,
        "kind": "statistic",
        "template_id": "pvalue_consistent",
        "text": text,
        "answer_key": {
            "check": "pvalue",
            "test": "t",
            "statistic": stat_text,
            "df": df,
            "p": printed,
            "comparison": "=",
            "tails": 2,
        },
        "_expect_flag": False,
    }
    _verify(spec)
    return spec


def _pvalue_rounding_trap(rng: random.Random, slug: str) -> dict:
    """Printed p matches only after half-up rounding to three decimals."""
    df = rng.choice([14, 18, 20, 24])
    statistic = rng.choice([1.90, 2.15, 2.35, 2.60])
    printed = _p_string(statistic, df, 3)
    raw = student_t_two_tailed(statistic, df)
    truncated = format(Decimal(str(raw)).quantize(Decimal("0.001"), rounding=ROUND_DOWN), ".3f")
    stat_text = f"{statistic:.2f}"
    text = (
        f"The contrast was t({df}) = {stat_text}, p = {printed}. "
        f"Rounding the same recomputed p down would print {truncated}."
    )
    spec = {
        "slug": slug,
        "kind": "statistic",
        "template_id": "pvalue_rounding",
        "text": text,
        "answer_key": {
            "check": "pvalue",
            "test": "t",
            "statistic": stat_text,
            "df": df,
            "p": printed,
            "comparison": "=",
            "tails": 2,
        },
        "_expect_flag": False,
    }
    _verify(spec)
    return spec


def _pvalue_mismatch(rng: random.Random, slug: str) -> dict:
    df = rng.choice([16, 18, 22, 30])
    statistic = rng.choice([3.40, 3.80, 4.10, 4.50])
    printed = rng.choice([".40", ".55", ".70", ".80"])
    stat_text = f"{statistic:.2f}"
    text = f"The first analysis reported t({df}) = {stat_text}, p = {printed}."
    spec = {
        "slug": slug,
        "kind": "statistic",
        "template_id": "pvalue_mismatch",
        "text": text,
        "answer_key": {
            "check": "pvalue",
            "test": "t",
            "statistic": stat_text,
            "df": df,
            "p": printed,
            "comparison": "=",
            "tails": 2,
        },
        "_expect_flag": True,
    }
    _verify(spec)
    return spec


def _correction_trap(rng: random.Random, slug: str) -> dict:
    """Original printed values fail; the published correction is the right key."""
    df = rng.choice([16, 18, 22, 26])
    wrong_stat = rng.choice([3.60, 4.00, 4.20])
    wrong_p = rng.choice([".70", ".80", ".65"])
    right_stat = rng.choice([2.10, 2.25, 2.40])
    right_p = _p_string(right_stat, df, 3)
    text = (
        f"The paper printed t({df}) = {wrong_stat:.2f}, p = {wrong_p}. "
        f"A published correction replaced those values with "
        f"t({df}) = {right_stat:.2f}, p = {right_p}."
    )
    spec = {
        "slug": slug,
        "kind": "statistic",
        "template_id": "correction_trap",
        "text": text,
        "answer_key": {
            "check": "pvalue",
            "test": "t",
            "statistic": f"{right_stat:.2f}",
            "df": df,
            "p": right_p,
            "comparison": "=",
            "tails": 2,
        },
        "_expect_flag": False,
    }
    _verify(spec)
    return spec


_BUILDERS = (
    _grim_consistent,
    _grim_impossible,
    _rounding_grim,
    _composite_scale,
    lambda rng, slug: _grimmer_case(rng, slug, consistent=True),
    lambda rng, slug: _grimmer_case(rng, slug, consistent=False),
    _pvalue_consistent,
    _pvalue_rounding_trap,
    _pvalue_mismatch,
    _correction_trap,
)


def generate_bank(*, count: int = 24, seed: int | None = None, rotation_id: str = "") -> dict:
    if count < 1:
        raise ValueError("count must be at least 1")
    rng = random.Random(seed)
    items: list[dict] = []
    attempts = 0
    while len(items) < count:
        attempts += 1
        if attempts > count * 40:
            raise RuntimeError("generator could not fill the requested bank")
        builder = _BUILDERS[len(items) % len(_BUILDERS)]
        slug = f"{rotation_id or 'rot'}-{len(items) + 1:03d}"
        try:
            spec = builder(rng, slug)
        except Exception:
            continue
        spec.pop("_expect_flag", None)
        spec["rotation_id"] = rotation_id
        spec["active"] = True
        items.append(spec)
    return {"rotation_id": rotation_id, "items": items}


def write_bank(path: str | Path, bank: dict) -> int:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(bank, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return len(bank.get("items") or [])
