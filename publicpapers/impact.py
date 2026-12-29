"""Presentation ranking for confirmed inconsistent findings.

These weights do not change consensus, FLAG_LABELS, trust, or contributor
scoring. Only items whose confirmed label is a flag, on a public paper that
has already cleared the confirmation bar, receive a score.

The stored ``impact_score`` is the ranking value used by the homepage strip
and by ``/findings``. Recency is baked in at refresh time so a request can
sort with an indexed column instead of a live aggregate.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

from publicpapers.labels import FLAG_LABELS, SIGNIFICANCE_THRESHOLD_MISMATCH, is_flag

# Documented weights. They sum to 1. Each factor is scaled to 0..1.
DISCREPANCY_WEIGHT = 0.35
CONCLUSION_WEIGHT = 0.25
CITATION_WEIGHT = 0.20
RECENCY_WEIGHT = 0.10
CONFIRMATION_WEIGHT = 0.10

# Recency halves every 90 days and never drops below this floor, so an older
# finding in a highly cited paper can still rank above a fresh small mismatch.
RECENCY_HALF_LIFE_DAYS = 90.0
RECENCY_FLOOR = 0.35

# Citation factor saturates near this count: log1p(cites) / log1p(CITATION_SATURATION).
CITATION_SATURATION = 500.0
# Confirmation factor saturates near this supporter count.
CONFIRMATION_SATURATION = 12.0

# Default relative error when the evidence has no two numbers to compare.
DEFAULT_DISCREPANCY = 0.45
IMPOSSIBLE_DISCREPANCY = 1.0


def _as_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip().replace(",", "").replace("%", "")
    if not text:
        return None
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _relative_error(reported: float | None, recomputed: float | None) -> float | None:
    if reported is None or recomputed is None:
        return None
    scale = max(abs(reported), abs(recomputed), 1e-12)
    return _clamp(abs(reported - recomputed) / scale)


def _p_crosses_threshold(reported: float | None, recomputed: float | None, alpha: float = 0.05) -> bool:
    if reported is None or recomputed is None:
        return False
    return (reported < alpha) != (recomputed < alpha)


def _ci_null_flip(
    estimate: float | None,
    low: float | None,
    high: float | None,
    *,
    null: float,
) -> bool:
    """True when the printed interval and a recomputed reading disagree about the null."""
    if low is None or high is None:
        return False
    lo, hi = (low, high) if low <= high else (high, low)
    printed_excludes = hi < null or lo > null
    if estimate is None:
        return printed_excludes
    # A point that sits on the far side of the null from the interval, or an
    # estimate outside its own interval, changes the reading of the result.
    if estimate < lo or estimate > hi:
        return True
    return False


def discrepancy_size(evidence: dict | None, label: str | None = None) -> float:
    """Relative size of the mismatch, scaled to 0..1."""
    evidence = evidence if isinstance(evidence, dict) else {}
    check = str(evidence.get("check") or "")
    name = label or ""

    if name in {"statistically_impossible"} or check in {"grim", "grimmer"}:
        if evidence.get("consistent") is False or name == "statistically_impossible":
            return IMPOSSIBLE_DISCREPANCY

    if check == "pvalue" or evidence.get("p_reported") is not None:
        reported = _as_float(evidence.get("p_reported"))
        recomputed = _as_float(evidence.get("p_recomputed"))
        if reported is not None and recomputed is not None:
            # p-values live on a log scale; a jump from 0.03 to 0.41 is large.
            log_gap = abs(math.log10(max(reported, 1e-16)) - math.log10(max(recomputed, 1e-16)))
            return _clamp(log_gap / 3.0)
        rel = _relative_error(reported, recomputed)
        if rel is not None:
            return rel

    if check == "arm_sum":
        parts = evidence.get("parts") if isinstance(evidence.get("parts"), list) else []
        numbers = [_as_float(part) for part in parts]
        total = _as_float(evidence.get("total"))
        if total is not None and numbers and all(n is not None for n in numbers):
            summed = sum(n or 0.0 for n in numbers)
            rel = _relative_error(total, summed)
            if rel is not None:
                return rel

    if check in {"pct_count", "flow_count"}:
        summary = str(evidence.get("summary") or "")
        if "does not" in summary or "not " in summary:
            return 0.7

    if check == "effect_ci":
        estimate = _as_float(evidence.get("estimate"))
        low = _as_float(evidence.get("ci_low"))
        high = _as_float(evidence.get("ci_high"))
        if estimate is not None and low is not None and high is not None:
            lo, hi = (low, high) if low <= high else (high, low)
            if estimate < lo or estimate > hi:
                span = max(hi - lo, 1e-12)
                gap = lo - estimate if estimate < lo else estimate - hi
                return _clamp(gap / span)
            if lo > hi:
                return 1.0

    if check == "ratio_ci":
        ratio = _as_float(evidence.get("ratio") or evidence.get("estimate"))
        low = _as_float(evidence.get("ci_low"))
        high = _as_float(evidence.get("ci_high"))
        rel = _relative_error(ratio, None)
        if ratio is not None and low is not None and high is not None:
            lo, hi = (low, high) if low <= high else (high, low)
            if ratio < lo or ratio > hi:
                return 0.8
        if rel is not None:
            return rel

    if check == "regression_row":
        reported = _as_float(evidence.get("p_reported"))
        recomputed = _as_float(evidence.get("p_recomputed"))
        rel = _relative_error(reported, recomputed)
        if rel is not None:
            return rel

    if check == "f1":
        printed = _as_float(evidence.get("f1"))
        precision = _as_float(evidence.get("precision"))
        recall = _as_float(evidence.get("recall"))
        if printed is not None and precision is not None and recall is not None and (precision + recall):
            harmonic = 2 * precision * recall / (precision + recall)
            rel = _relative_error(printed, harmonic)
            if rel is not None:
                return rel

    if check == "segmentation":
        iou = _as_float(evidence.get("iou"))
        dice = _as_float(evidence.get("dice"))
        if iou is not None and dice is not None and (2 - dice):
            expected = dice / (2 - dice)
            rel = _relative_error(iou, expected)
            if rel is not None:
                return rel

    if check == "pooled_effect":
        return 0.75

    if check == "diagnostic":
        return 0.7

    if check == "trial_registry":
        printed = _as_float(evidence.get("enrollment") or evidence.get("arm_count") or evidence.get("primary_outcome_count"))
        registry = _as_float(
            evidence.get("registry_enrollment") or evidence.get("registry_arms") or evidence.get("registry_outcomes")
        )
        rel = _relative_error(printed, registry)
        if rel is not None:
            return rel
        return 0.65

    if check == "reference":
        similarity = _as_float(evidence.get("title_similarity"))
        if similarity is not None:
            return _clamp(1.0 - similarity)
        return 0.55

    if check in {"rng_match", "sheet_pattern", "code_consistency", "sig_stars", "editorial_notice"}:
        return 0.6

    if is_flag(name):
        return DEFAULT_DISCREPANCY
    return 0.0


def changes_conclusion(evidence: dict | None, label: str | None = None) -> bool:
    """True when the mismatch changes a conventional reading of the result."""
    evidence = evidence if isinstance(evidence, dict) else {}
    name = label or ""
    check = str(evidence.get("check") or "")

    if name == SIGNIFICANCE_THRESHOLD_MISMATCH:
        return True
    if name == "statistically_impossible":
        return True

    reported = _as_float(evidence.get("p_reported"))
    recomputed = _as_float(evidence.get("p_recomputed"))
    alpha = _as_float(evidence.get("alpha")) or 0.05
    if _p_crosses_threshold(reported, recomputed, alpha):
        return True

    if check == "effect_ci":
        estimate = _as_float(evidence.get("estimate"))
        low = _as_float(evidence.get("ci_low"))
        high = _as_float(evidence.get("ci_high"))
        if _ci_null_flip(estimate, low, high, null=0.0):
            return True
        if name in {"effect_outside_ci", "reversed_ci"}:
            return True

    if check == "ratio_ci":
        ratio = _as_float(evidence.get("ratio") or evidence.get("estimate"))
        low = _as_float(evidence.get("ci_low"))
        high = _as_float(evidence.get("ci_high"))
        if low is not None and high is not None:
            lo, hi = (low, high) if low <= high else (high, low)
            printed_excludes = hi < 1.0 or lo > 1.0
            if ratio is not None:
                point_excludes = ratio < 1.0 or ratio > 1.0
                if printed_excludes != point_excludes:
                    return True
            if ratio is not None and (ratio < lo or ratio > hi):
                return True

    if name in {
        "arm_sum_mismatch",
        "pooled_outside_subgroups",
        "confusion_infeasible",
        "accuracy_outside_bounds",
        "f1_exceeds_harmonic_bound",
        "iou_exceeds_dice",
    }:
        return True
    return False


def citation_factor(cited_by_count: int | None) -> float:
    cites = max(0, int(cited_by_count or 0))
    return _clamp(math.log1p(cites) / math.log1p(CITATION_SATURATION))


def recency_factor(confirmed_at: datetime | None, *, now: datetime | None = None) -> float:
    if confirmed_at is None:
        return RECENCY_FLOOR
    current = now or datetime.now(timezone.utc)
    stamp = confirmed_at
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    age_days = max(0.0, (current - stamp).total_seconds() / 86400.0)
    decay = 0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS)
    return max(RECENCY_FLOOR, decay)


def confirmation_factor(supporters: int | None) -> float:
    count = max(0, int(supporters or 0))
    return _clamp(math.log1p(count) / math.log1p(CONFIRMATION_SATURATION))


def impact_score(
    *,
    evidence: dict | None,
    label: str | None,
    cited_by_count: int | None,
    confirmed_at: datetime | None,
    supporters: int | None,
    now: datetime | None = None,
) -> float:
    """Weighted ranking score in 0..1.

    impact = 0.35 * discrepancy
           + 0.25 * conclusion_change
           + 0.20 * citations
           + 0.10 * recency
           + 0.10 * confirmations

    ``discrepancy`` is the relative error of the printed value against the
    value recomputed from the paper's own numbers. ``conclusion_change`` is 1
    when the mismatch crosses 0.05, moves a confidence interval across the
    null, or makes a printed figure impossible. ``citations`` uses
    log1p(cited_by_count). ``recency`` halves every 90 days with a floor of
    0.35. ``confirmations`` uses log1p(supporter_count).
    """
    if not is_flag(label or ""):
        return 0.0
    discrepancy = discrepancy_size(evidence, label)
    conclusion = 1.0 if changes_conclusion(evidence, label) else 0.0
    cites = citation_factor(cited_by_count)
    recency = recency_factor(confirmed_at, now=now)
    confirms = confirmation_factor(supporters)
    score = (
        DISCREPANCY_WEIGHT * discrepancy
        + CONCLUSION_WEIGHT * conclusion
        + CITATION_WEIGHT * cites
        + RECENCY_WEIGHT * recency
        + CONFIRMATION_WEIGHT * confirms
    )
    return round(_clamp(score), 6)


def eligible_flag_labels() -> tuple[str, ...]:
    return tuple(sorted(FLAG_LABELS))
