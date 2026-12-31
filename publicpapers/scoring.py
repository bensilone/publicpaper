"""Consensus weights, cluster flags, and the confirm / do-not-confirm rule.

A clean label needs the clean-pass weight (default 3). A flag label needs the
flag weight (default 4, inside the 4–7 band). Both are sums of touch weights
from distinct accounts, and the leading extraction-and-label group has to
outweigh every other group. Confirmation also needs at least two distinct
model families in that winning group. Unspecified models do not count as a
family. Weights use GitHub account age on a three-step schedule and one
reliability factor from hidden-test accuracy and consensus agreement. Accounts under 30 days old keep their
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


def account_age_factor(
    github_created_at: datetime,
    now: datetime,
    *,
    test_correct: int = 0,
    test_total: int = 0,
) -> float:
    """Account-age contributor weight.

    Under 30 days is 0.5, or 0.7 once 3 or more hidden test items are
    scored at 80% accuracy or better. 30–89 days is 0.8. 90 days or
    older is 1.0.
    """
    created = github_created_at
    if created.tzinfo is None and now.tzinfo is not None:
        created = created.replace(tzinfo=now.tzinfo)
    age_days = max(0.0, (now - created).total_seconds() / 86400.0)
    if age_days < 30:
        if test_total >= 3 and test_correct * 5 >= test_total * 4:
            return 0.7
        return 0.5
    if age_days < 90:
        return 0.8
    return 1.0


AGREEMENT_FACTOR_MIN_ITEMS = 20
AGREEMENT_FULL_RATE = 0.70
NO_HIDDEN_TEST_RELIABILITY = 0.75


def hidden_test_factor(test_correct: int, test_total: int) -> float:
    """Prior of 0.5 until three hidden items have been scored, then 0.25 + 0.75 * accuracy."""
    if test_total < 0 or test_correct < 0 or test_correct > test_total:
        raise ValueError("test counts are inconsistent")
    if test_total < 3:
        return 0.5
    return 0.25 + 0.75 * (test_correct / test_total)


def agreement_factor(rate: float | None, items: int) -> float:
    """1.0 until 20 items, 1.0 at 70% agreement or higher, else 0.25 + 0.75 * rate."""
    if rate is None or items < AGREEMENT_FACTOR_MIN_ITEMS:
        return 1.0
    clipped = min(1.0, max(0.0, float(rate)))
    if clipped + 1e-12 >= AGREEMENT_FULL_RATE:
        return 1.0
    return 0.25 + 0.75 * clipped


def reliability_factor(
    *,
    test_correct: int,
    test_total: int,
    agreement_rate: float | None = None,
    agreement_items: int = 0,
    agreement_unavailable: bool = False,
) -> float:
    """One contributor reliability factor from hidden tests and agreement.

    An account with no scored hidden tests is 0.75. Otherwise the factor is
    the average of the hidden-test factor and the agreement factor.
    """
    if test_total < 0 or test_correct < 0 or test_correct > test_total:
        raise ValueError("test counts are inconsistent")
    if test_total == 0:
        return NO_HIDDEN_TEST_RELIABILITY
    if agreement_unavailable:
        return hidden_test_factor(test_correct, test_total)
    return (
        hidden_test_factor(test_correct, test_total)
        + agreement_factor(agreement_rate, agreement_items)
    ) / 2.0


def touch_weight(
    *,
    github_created_at: datetime,
    now: datetime,
    test_correct: int,
    test_total: int,
    clustered: bool,
    agreement_rate: float | None = None,
    agreement_items: int = 0,
    agreement_unavailable: bool = False,
) -> float:
    """Weight in units of one fully calibrated, established account.

    Age uses three steps: under 30 days is 0.5, or 0.7 once 3 or more
    hidden test items are scored at 80% accuracy or better; 30–89 days
    is 0.8; and 90 days or older is 1.0. Reliability is 0.75 until a hidden test has been scored, then the
    average of the hidden-test factor and the agreement factor. Only accounts in a cluster marked as reviewed abuse contribute nothing.
    """
    if clustered:
        return 0.0
    if test_total < 0 or test_correct < 0 or test_correct > test_total:
        raise ValueError("test counts are inconsistent")
    age_factor = account_age_factor(
        github_created_at,
        now,
        test_correct=test_correct,
        test_total=test_total,
    )
    reliability = reliability_factor(
        test_correct=test_correct,
        test_total=test_total,
        agreement_rate=agreement_rate,
        agreement_items=agreement_items,
        agreement_unavailable=agreement_unavailable,
    )
    return min(1.0, age_factor * reliability)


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
