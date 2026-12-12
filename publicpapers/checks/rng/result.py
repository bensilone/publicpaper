"""Run the seeded-generator check and choose the public label."""

from __future__ import annotations

from publicpapers.checks.numbers import parse_reported
from publicpapers.checks.rng.catalog import search_passes, trial_count
from publicpapers.checks.rng.match import CHANCE_MAX, Match, search_streams
from publicpapers.checks.rng.schema import MIN_N
from publicpapers.labels import (
    NO_MATCH,
    NOT_APPLICABLE,
    RNG_MATCH_DISCLOSED,
    RNG_MATCH_UNDISCLOSED,
)

_STRONG = 1e-6


def rng_result(extraction: dict, *, item_kind: str | None = None) -> tuple[str, dict]:
    del item_kind
    values = extraction.get("values") or []
    if not isinstance(values, list) or len(values) < MIN_N:
        return NOT_APPLICABLE, {"check": "rng_match", "reason": "fewer than 8 values"}
    numbers = [float(parse_reported(value)) for value in values]
    if max(numbers) - min(numbers) < 1e-12:
        return NOT_APPLICABLE, {"check": "rng_match", "reason": "values do not vary"}
    disclosed = bool(extraction.get("disclosed"))
    n_trials = trial_count(len(values))
    best: Match | None = None
    for index, blocks in enumerate(search_passes()):
        found = search_streams(values, blocks, n_trials=n_trials)
        if found is not None and (best is None or found.chance < best.chance):
            best = found
        if best is not None and best.chance <= _STRONG and index == 0:
            break
    if best is None or best.chance > CHANCE_MAX:
        return NO_MATCH, {
            "check": "rng_match",
            "source": extraction.get("source"),
            "location": extraction.get("location"),
            "column": extraction.get("column"),
            "n": len(values),
            "disclosed": disclosed,
            "summary": (
                "These values do not match the searched seeded generators within printed precision."
            ),
        }
    return _matched(extraction, best, disclosed)


def _matched(extraction: dict, found: Match, disclosed: bool) -> tuple[str, dict]:
    label = RNG_MATCH_DISCLOSED if disclosed else RNG_MATCH_UNDISCLOSED
    residual = "residual ≤ printed precision"
    if disclosed:
        tail = "The paper states that these values were simulated, randomly generated, or jittered."
    else:
        tail = "No statement that these values were simulated was found."
    summary = (
        f"Values match the output of {found.generator} with seed {found.seed} "
        f"({residual}). {tail}"
    )
    evidence = {
        "check": "rng_match",
        "generator": found.generator,
        "seed": found.seed,
        "distribution": found.distribution,
        "offset": found.offset,
        "a": _num(found.a),
        "b": _num(found.b),
        "max_residual": _num(found.max_residual),
        "chance_probability": _chance(found.chance),
        "n": len(extraction.get("values") or []),
        "source": extraction.get("source"),
        "location": extraction.get("location"),
        "column": extraction.get("column"),
        "disclosed": disclosed,
        "integer": found.integer,
        "summary": summary,
    }
    return label, evidence


def _num(value: float) -> str:
    return format(value, ".8g")


def _chance(value: float) -> str:
    if value <= 0:
        return "0"
    if value < 1e-300:
        return "<1e-300"
    return format(value, ".3e")
