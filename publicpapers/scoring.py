"""Consensus weights, cluster flags, and the confirm / do-not-confirm rule.

A clean label needs the clean-pass weight (default 3). A flag label needs the
flag weight (default 4, inside the 4–7 band). Both are sums of touch weights
from distinct accounts, and the leading extraction-and-label group has to
outweigh every other group. Confirmation also needs at least two distinct
model families in that winning group. Unspecified models do not count as a
family. Weights use GitHub account age on a five-tier schedule and
accuracy on hidden test items. Accounts under 30 days old keep their
weight, but their combined weight on one item is capped. A cluster of
those accounts on one paper raises an admin alert. Work is zeroed only
after an admin marks the cluster as reviewed abuse.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from publicpapers.labels import CLEAN_LABELS, CONFIRMING_LABELS, FLAG_LABELS
from publicpapers.model_family import normalize_model_family


@dataclass(frozen=True)
class Touch:
    contributor_id: str
    fingerprint: str
    label: str
    weight: float
    quote: str
    evidence: dict
    created_at: datetime
    model_family: str = "unspecified"


@dataclass(frozen=True)
class Decision:
    fingerprint: str
    label: str
    weight: float
    quote: str
    evidence: dict
    supporters: int
    contributor_ids: tuple[str, ...]


@dataclass(frozen=True)
class Person:
    contributor_id: str
    github_created_at: datetime
    joined_at: datetime


def touch_weight(
    *,
    github_created_at: datetime,
    now: datetime,
    test_correct: int,
    test_total: int,
    clustered: bool,
) -> float:
    """Weight in units of one fully calibrated, established account.

    Age uses five tiers: under 30 days is 0.2, 30–89 days is 0.4,
    90–179 days is 0.6, 180–364 days is 0.8, and 1 year or older is 1.0.
    Accuracy is a prior of 0.5 until three hidden items have been
    scored, then 0.25 + 0.75 * (correct / total). Reviewed-abuse accounts
    contribute nothing.
    """
    if clustered:
        return 0.0
    if test_total < 0 or test_correct < 0 or test_correct > test_total:
        raise ValueError("test counts are inconsistent")
    age_days = max(0.0, (now - github_created_at).total_seconds() / 86400.0)
    if age_days < 30:
        age_factor = 0.2
    elif age_days < 90:
        age_factor = 0.4
    elif age_days < 180:
        age_factor = 0.6
    elif age_days < 365:
        age_factor = 0.8
    else:
        age_factor = 1.0
    if test_total < 3:
        accuracy_factor = 0.5
    else:
        accuracy_factor = 0.25 + 0.75 * (test_correct / test_total)
    return min(1.0, age_factor * accuracy_factor)


def new_account_cluster_ids(
    people: list[Person],
    *,
    now: datetime,
    min_accounts: int,
    new_account_age: timedelta,
) -> set[str]:
    """Young accounts that landed together on one paper.

    Every returned id has a GitHub account younger than ``new_account_age``,
    and the set is large enough to count as a cluster. Callers raise an
    admin alert from this set. They do not zero the accounts unless an
    admin has marked the cluster as reviewed abuse.
    """
    if min_accounts < 2:
        raise ValueError("min_accounts must be at least 2")
    young = [
        person.contributor_id
        for person in people
        if now - person.github_created_at <= new_account_age
    ]
    # Distinct ids only.
    unique = list(dict.fromkeys(young))
    if len(unique) >= min_accounts:
        return set(unique)
    return set()


def same_day_groups(
    people: list[Person],
    *,
    window: timedelta,
    min_accounts: int,
) -> list[set[str]]:
    """Groups whose GitHub accounts were created inside ``window`` of each other.

    This is the audit signal for same-day creation. Callers log it. Reviewed
    abuse zeroing is reserved for clusters an admin has marked.
    """
    if min_accounts < 2:
        raise ValueError("min_accounts must be at least 2")
    ordered = sorted(people, key=lambda person: person.github_created_at)
    groups: list[set[str]] = []
    for start, anchor in enumerate(ordered):
        bucket = [anchor]
        for other in ordered[start + 1 :]:
            if other.github_created_at - anchor.github_created_at <= window:
                bucket.append(other)
            else:
                break
        ids = {person.contributor_id for person in bucket}
        if len(ids) >= min_accounts:
            groups.append(ids)
    # Drop groups that are subsets of an earlier, wider group.
    kept: list[set[str]] = []
    for group in sorted(groups, key=len, reverse=True):
        if any(group <= previous for previous in kept):
            continue
        kept.append(group)
    return kept


def young_account_ids(
    people: list[Person],
    *,
    now: datetime,
    new_account_age: timedelta,
) -> set[str]:
    """Contributor ids whose account age is within ``new_account_age``."""
    return {
        person.contributor_id
        for person in people
        if now - person.github_created_at <= new_account_age
    }


def cap_young_account_weights(
    touches: list[Touch],
    young_ids: set[str],
    cap: float,
) -> list[Touch]:
    """Scale under-age contributions on one item so their sum is at most ``cap``.

    Non-young accounts keep their weights. A combined young weight already
    at or below the cap is left unchanged. Zero-weight touches stay zero.
    """
    if cap < 0:
        raise ValueError("young-account weight cap must be non-negative")
    young_total = sum(
        touch.weight for touch in touches if touch.contributor_id in young_ids and touch.weight > 0
    )
    if young_total <= cap or young_total <= 0:
        return touches
    scale = cap / young_total
    return [
        replace(touch, weight=touch.weight * scale)
        if touch.contributor_id in young_ids and touch.weight > 0
        else touch
        for touch in touches
    ]


def _counted_model_families(group: list[Touch]) -> set[str]:
    """Distinct non-unspecified families among positive-weight touches."""
    families: set[str] = set()
    for touch in group:
        if touch.weight <= 0:
            continue
        family = normalize_model_family(touch.model_family)[0]
        if family != "unspecified":
            families.add(family)
    return families


def decide(
    touches: list[Touch],
    *,
    clean_weight: float,
    flag_weight: float,
    min_model_families: int = 2,
) -> Decision | None:
    """Confirm the leading extraction and label when it clears its threshold alone.

    Non-positive weights do not enter a group. Touches are grouped by
    extraction fingerprint and label, so one disagreeing label does not
    discard the rest of that extraction. A tie between two groups confirms
    nothing. ``not_applicable`` uses the clean-pass weight.
    The winning group also needs ``min_model_families`` distinct model
    families. Unspecified models add weight and do not count as a family.
    """
    if clean_weight <= 0 or flag_weight <= 0:
        raise ValueError("thresholds must be positive")
    if min_model_families < 0:
        raise ValueError("min_model_families must be non-negative")
    latest: dict[str, Touch] = {}
    for touch in touches:
        previous = latest.get(touch.contributor_id)
        if previous is None or touch.created_at >= previous.created_at:
            latest[touch.contributor_id] = touch

    groups: dict[tuple[str, str], list[Touch]] = {}
    for touch in latest.values():
        if touch.label not in CONFIRMING_LABELS:
            continue
        if touch.weight <= 0:
            continue
        groups.setdefault((touch.fingerprint, touch.label), []).append(touch)

    ranked: list[tuple[float, str, str, list[Touch]]] = []
    for (fingerprint, label), group in groups.items():
        total = sum(touch.weight for touch in group)
        ranked.append((total, fingerprint, label, group))
    if not ranked:
        return None
    ranked.sort(key=lambda row: (-row[0], row[1], row[2]))
    best_weight, fingerprint, label, group = ranked[0]
    second = ranked[1][0] if len(ranked) > 1 else 0.0
    if label in FLAG_LABELS:
        needed = flag_weight
    elif label in CLEAN_LABELS:
        needed = clean_weight
    else:
        return None
    if best_weight + 1e-9 < needed:
        return None
    if best_weight <= second + 1e-12:
        return None
    if len(_counted_model_families(group)) < min_model_families:
        return None
    first = min(group, key=lambda touch: touch.created_at)
    return Decision(
        fingerprint=fingerprint,
        label=label,
        weight=best_weight,
        quote=first.quote,
        evidence=first.evidence,
        supporters=len(group),
        contributor_ids=tuple(sorted(touch.contributor_id for touch in group)),
    )
