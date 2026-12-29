"""Rewrite fingerprints after not_applicable and test-name normalization.

Code-consistency ``not_applicable`` now shares the generic not_applicable
hash. Statistical test names such as chi2 and chi_square share one hash.
This job rewrites stored submission fingerprints and recomputes consensus
for the affected items. Dry-run writes nothing and lists every currently
confirmed item that would lose confirmation. Apply commits in small
batches and can be resumed: a second run changes nothing.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from publicpapers.config import Settings
from publicpapers.models import Contributor, Item, Submission
from publicpapers.service import (
    _decision_for_submissions,
    normalized_stored_fingerprint,
    recompute_item,
    utcnow,
)
from publicpapers.storage import Storage

logger = logging.getLogger("publicpapers")


@dataclass
class _Counts:
    submissions_rewritten: int = 0
    items_recomputed: int = 0
    items_confirmed: int = 0
    items_unconfirmed: int = 0
    lost_confirmation_ids: list[str] = field(default_factory=list)
    gained_confirmation_ids: list[str] = field(default_factory=list)


def _set_batch_timeouts(session: Session) -> None:
    if session.get_bind().dialect.name != "postgresql":
        return
    session.execute(text("SET LOCAL lock_timeout = '3s'"))
    session.execute(text("SET LOCAL statement_timeout = '60s'"))


def _is_retryable(exc: OperationalError) -> bool:
    message = str(exc).lower()
    return "lock timeout" in message or "deadlock" in message


def _live_submissions(session: Session, item_id: str) -> list[Submission]:
    return list(
        session.scalars(
            select(Submission).where(
                Submission.item_id == item_id,
                Submission.voided_at.is_(None),
            )
        )
    )


def _item_ids_with_live_submissions(session: Session) -> list[str]:
    return list(
        session.scalars(
            select(Submission.item_id)
            .where(Submission.voided_at.is_(None))
            .distinct()
            .order_by(Submission.item_id)
        )
    )


def _rewrite_item_fingerprints(session: Session, item: Item, now) -> int:
    rewritten = 0
    for submission in _live_submissions(session, item.id):
        digest = normalized_stored_fingerprint(submission, item)
        if digest is None or digest == submission.fingerprint:
            continue
        submission.fingerprint = digest
        submission.touched_at = now
        rewritten += 1
    return rewritten


def _zeroed_readonly(session: Session, item: Item, settings: Settings, now) -> set[str]:
    """Cluster ids already on file, plus a fresh cluster, without writing."""
    from datetime import timedelta

    from publicpapers.identity import account_created_at
    from publicpapers.models import ClusterFlag, Paper
    from publicpapers.scoring import Person, new_account_cluster_ids
    from publicpapers.service import as_utc

    paper = session.get(Paper, item.paper_id)
    if paper is None:
        return set()
    contributor_ids = list(
        session.scalars(
            select(Contributor.id)
            .join(Submission, Submission.contributor_id == Contributor.id)
            .join(Item, Item.id == Submission.item_id)
            .where(Item.paper_id == paper.id, Item.is_hidden_test.is_(False))
            .distinct()
        )
    )
    rows = (
        session.scalars(select(Contributor).where(Contributor.id.in_(contributor_ids))).all()
        if contributor_ids
        else []
    )
    people = [
        Person(row.id, account_created_at(row), as_utc(row.created_at))
        for row in rows
    ]
    fresh = new_account_cluster_ids(
        people,
        now=now,
        min_accounts=settings.cluster_min_accounts,
        new_account_age=timedelta(days=settings.new_account_days),
    )
    sticky: set[str] = set()
    for flag in session.scalars(select(ClusterFlag).where(ClusterFlag.paper_id == paper.id)):
        if flag.reason == "new_account_cluster":
            sticky.update(flag.contributor_ids or [])
    sticky.update(fresh)
    return sticky


def _simulate_confirmed(session: Session, storage: Storage, item: Item, settings: Settings, now) -> bool:
    del storage
    if item.is_hidden_test:
        return item.confirmed_at is not None
    submissions = list(session.scalars(select(Submission).where(Submission.item_id == item.id)))
    contributors = {
        row.id: row
        for row in session.scalars(
            select(Contributor).where(
                Contributor.id.in_({row.contributor_id for row in submissions} or {""})
            )
        )
    }
    zeroed = _zeroed_readonly(session, item, settings, now)
    decision = _decision_for_submissions(submissions, contributors, zeroed, settings, now, item)
    return decision is not None


def _scan_item(
    session: Session,
    storage: Storage,
    settings: Settings,
    item: Item,
    counts: _Counts,
    *,
    write: bool,
) -> None:
    now = utcnow()
    pending = 0
    for submission in _live_submissions(session, item.id):
        digest = normalized_stored_fingerprint(submission, item)
        if digest is not None and digest != submission.fingerprint:
            pending += 1
    was_confirmed = item.confirmed_at is not None
    would_confirm = _simulate_confirmed(session, storage, item, settings, now)
    if pending == 0 and was_confirmed == would_confirm:
        return
    if was_confirmed and not would_confirm:
        counts.items_unconfirmed += 1
        counts.lost_confirmation_ids.append(item.id)
    elif would_confirm and not was_confirmed:
        counts.items_confirmed += 1
        counts.gained_confirmation_ids.append(item.id)
    if not write:
        counts.submissions_rewritten += pending
        if pending or was_confirmed != would_confirm:
            counts.items_recomputed += 1
        return
    rewritten = _rewrite_item_fingerprints(session, item, now)
    counts.submissions_rewritten += rewritten
    recompute_item(session, storage, item, settings, now)
    counts.items_recomputed += 1


def preview_fingerprint_normalization(
    session: Session,
    storage: Storage,
    settings: Settings,
) -> dict:
    """Report fingerprint rewrites and confirmation changes. Writes nothing."""
    counts = _Counts()
    for item_id in _item_ids_with_live_submissions(session):
        item = session.get(Item, item_id)
        if item is None or item.is_hidden_test:
            continue
        _scan_item(session, storage, settings, item, counts, write=False)
    return _result(counts, dry_run=True)


def apply_fingerprint_normalization_batched(
    session: Session,
    storage: Storage,
    settings: Settings,
    *,
    batch_size: int = 50,
    sleep_seconds: float = 1.0,
    progress=None,
) -> dict:
    """Rewrite fingerprints and recompute consensus in committed batches."""
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    item_ids = _item_ids_with_live_submissions(session)
    session.rollback()
    counts = _Counts()
    batches = 0
    for start in range(0, len(item_ids), batch_size):
        chunk = item_ids[start : start + batch_size]
        for attempt in range(5):
            batch_counts = _Counts()
            try:
                _set_batch_timeouts(session)
                for item_id in chunk:
                    item = session.get(Item, item_id)
                    if item is None or item.is_hidden_test:
                        continue
                    _scan_item(session, storage, settings, item, batch_counts, write=True)
                session.commit()
                break
            except OperationalError as exc:
                session.rollback()
                if attempt == 4 or not _is_retryable(exc):
                    raise
                logger.warning("normalize_fingerprints batch retry after %s", type(exc).__name__)
                time.sleep(5.0 * (attempt + 1))
        counts.submissions_rewritten += batch_counts.submissions_rewritten
        counts.items_recomputed += batch_counts.items_recomputed
        counts.items_confirmed += batch_counts.items_confirmed
        counts.items_unconfirmed += batch_counts.items_unconfirmed
        counts.lost_confirmation_ids.extend(batch_counts.lost_confirmation_ids)
        counts.gained_confirmation_ids.extend(batch_counts.gained_confirmation_ids)
        batches += 1
        if progress is not None:
            progress(batches, min(start + batch_size, len(item_ids)), len(item_ids), counts)
        session.rollback()
        if sleep_seconds > 0 and start + batch_size < len(item_ids):
            time.sleep(sleep_seconds)
    result = _result(counts, dry_run=False)
    result["batches"] = batches
    return result


def _result(counts: _Counts, *, dry_run: bool) -> dict:
    return {
        "dry_run": dry_run,
        "submissions_rewritten": counts.submissions_rewritten,
        "items_recomputed": counts.items_recomputed,
        "items_confirmed": counts.items_confirmed,
        "items_unconfirmed": counts.items_unconfirmed,
        "lost_confirmation_ids": list(counts.lost_confirmation_ids),
        "gained_confirmation_ids": list(counts.gained_confirmation_ids),
    }
