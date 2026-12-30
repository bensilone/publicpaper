"""Rewrite fingerprints after not_applicable and test-name normalization.

Code-consistency ``not_applicable`` now shares the generic not_applicable
hash. Statistical test names such as chi2 and chi_square share one hash.
This job rewrites stored submission fingerprints and recomputes consensus
only for ordinary items whose stored fingerprints actually change. Dry-run
writes nothing and lists every confirmed item in that set that would lose
confirmation. Apply commits in small batches and can be resumed: a second
run changes nothing.
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, load_only

from publicpapers.config import Settings
from publicpapers.discovery import DISCOVERY_KINDS
from publicpapers.identity import account_created_at
from publicpapers.models import ClusterFlag, Contributor, Item, Submission
from publicpapers.scoring import Person, new_account_cluster_ids
from publicpapers.suggestions import METADATA_CHECK_KIND
from publicpapers.service import (
    _decision_for_submissions,
    as_utc,
    normalized_stored_fingerprint,
    recompute_item,
    utcnow,
)
from publicpapers.storage import Storage

logger = logging.getLogger("publicpapers")

_SKIP_KINDS = frozenset({*DISCOVERY_KINDS, METADATA_CHECK_KIND})
_LOAD_BATCH = 500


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


def _eligible_item(item: Item | None) -> bool:
    return (
        item is not None
        and not item.is_hidden_test
        and item.retired_at is None
        and item.kind not in _SKIP_KINDS
    )


def _chunks(values: list[str], size: int = _LOAD_BATCH):
    for index in range(0, len(values), size):
        yield values[index : index + size]


def _load_items(session: Session, item_ids: list[str]) -> dict[str, Item]:
    found: dict[str, Item] = {}
    for chunk in _chunks(item_ids):
        for item in session.scalars(select(Item).where(Item.id.in_(chunk))):
            found[item.id] = item
    return found


def _load_live_submissions(session: Session, item_ids: list[str]) -> dict[str, list[Submission]]:
    grouped: dict[str, list[Submission]] = defaultdict(list)
    for chunk in _chunks(item_ids):
        rows = session.scalars(
            select(Submission)
            .options(
                load_only(
                    Submission.id,
                    Submission.item_id,
                    Submission.contributor_id,
                    Submission.fingerprint,
                    Submission.extraction,
                    Submission.server_label,
                    Submission.bot_label,
                    Submission.quote,
                    Submission.model,
                    Submission.created_at,
                    Submission.voided_at,
                    Submission.label_amendments,
                    Submission.server_evidence,
                )
            )
            .where(Submission.item_id.in_(chunk), Submission.voided_at.is_(None))
        )
        for row in rows:
            grouped[row.item_id].append(row)
    return grouped


def _fingerprint_changes(item: Item, submissions: list[Submission]) -> list[tuple[Submission, str]]:
    changed: list[tuple[Submission, str]] = []
    for submission in submissions:
        digest = normalized_stored_fingerprint(submission, item)
        if digest is None or digest == submission.fingerprint:
            continue
        changed.append((submission, digest))
    return changed


def _affected_item_ids(session: Session) -> list[str]:
    """Ordinary items with at least one live submission whose fingerprint changes."""
    affected: list[str] = []
    last_id = ""
    while True:
        item_ids = list(
            session.scalars(
                select(Submission.item_id)
                .where(Submission.voided_at.is_(None), Submission.item_id > last_id)
                .distinct()
                .order_by(Submission.item_id)
                .limit(_LOAD_BATCH)
            )
        )
        if not item_ids:
            break
        last_id = item_ids[-1]
        items = _load_items(session, item_ids)
        submissions = _load_live_submissions(session, item_ids)
        for item_id in item_ids:
            item = items.get(item_id)
            if not _eligible_item(item):
                continue
            if _fingerprint_changes(item, submissions.get(item_id, [])):
                affected.append(item_id)
        session.expire_all()
    return affected


def _load_contributors(session: Session, contributor_ids: set[str]) -> dict[str, Contributor]:
    found: dict[str, Contributor] = {}
    ids = list(contributor_ids)
    for chunk in _chunks(ids):
        for row in session.scalars(select(Contributor).where(Contributor.id.in_(chunk))):
            found[row.id] = row
    return found


def _zeroed_by_paper(
    session: Session,
    settings: Settings,
    paper_ids: list[str],
    now,
) -> dict[str, set[str]]:
    zeroed: dict[str, set[str]] = {paper_id: set() for paper_id in paper_ids}
    if not paper_ids:
        return zeroed
    paper_contributors: dict[str, set[str]] = defaultdict(set)
    for chunk in _chunks(paper_ids):
        rows = session.execute(
            select(Item.paper_id, Submission.contributor_id)
            .join(Submission, Submission.item_id == Item.id)
            .where(
                Item.paper_id.in_(chunk),
                Item.is_hidden_test.is_(False),
                Submission.voided_at.is_(None),
            )
            .distinct()
        ).all()
        for paper_id, contributor_id in rows:
            paper_contributors[paper_id].add(contributor_id)
    all_ids = {contributor_id for ids in paper_contributors.values() for contributor_id in ids}
    contributors = _load_contributors(session, all_ids)
    flags_by_paper: dict[str, list[ClusterFlag]] = defaultdict(list)
    for chunk in _chunks(paper_ids):
        for flag in session.scalars(select(ClusterFlag).where(ClusterFlag.paper_id.in_(chunk))):
            flags_by_paper[flag.paper_id].append(flag)
    for paper_id in paper_ids:
        people = [
            Person(contributor_id, account_created_at(contributors[contributor_id]), as_utc(contributors[contributor_id].created_at))
            for contributor_id in paper_contributors.get(paper_id, set())
            if contributor_id in contributors
        ]
        fresh = new_account_cluster_ids(
            people,
            now=now,
            min_accounts=settings.cluster_min_accounts,
            new_account_age=timedelta(days=settings.new_account_days),
        )
        sticky: set[str] = set()
        for flag in flags_by_paper.get(paper_id, []):
            if flag.reason == "new_account_cluster":
                sticky.update(flag.contributor_ids or [])
        sticky.update(fresh)
        zeroed[paper_id] = sticky
    return zeroed


def _simulate_batch(
    session: Session,
    settings: Settings,
    item_ids: list[str],
    counts: _Counts,
    *,
    write: bool,
    storage: Storage,
) -> None:
    if not item_ids:
        return
    now = utcnow()
    items = _load_items(session, item_ids)
    submissions = _load_live_submissions(session, item_ids)
    paper_ids = list({item.paper_id for item in items.values() if _eligible_item(item)})
    zeroed = {} if write else _zeroed_by_paper(session, settings, paper_ids, now)
    contributor_ids = {
        row.contributor_id
        for rows in submissions.values()
        for row in rows
    }
    contributors = _load_contributors(session, contributor_ids)
    qualities = {}
    if settings.agreement_weighting:
        from publicpapers.quality import qualities_for

        qualities = qualities_for(session, contributor_ids)
    for item_id in item_ids:
        item = items.get(item_id)
        if not _eligible_item(item):
            continue
        rows = submissions.get(item_id, [])
        changed = _fingerprint_changes(item, rows)
        if not changed:
            continue
        was_confirmed = item.confirmed_at is not None
        if write:
            for submission, digest in changed:
                submission.fingerprint = digest
                submission.touched_at = now
            counts.submissions_rewritten += len(changed)
            session.flush()
            recompute_item(session, storage, item, settings, now)
            counts.items_recomputed += 1
            would_confirm = item.confirmed_at is not None
        else:
            decision = _decision_for_submissions(
                rows,
                contributors,
                zeroed.get(item.paper_id, set()),
                settings,
                now,
                item,
                qualities=qualities,
            )
            would_confirm = decision is not None
            counts.submissions_rewritten += len(changed)
            counts.items_recomputed += 1
        if was_confirmed and not would_confirm:
            counts.items_unconfirmed += 1
            counts.lost_confirmation_ids.append(item.id)
        elif would_confirm and not was_confirmed:
            counts.items_confirmed += 1
            counts.gained_confirmation_ids.append(item.id)


def preview_fingerprint_normalization(
    session: Session,
    storage: Storage,
    settings: Settings,
) -> dict:
    """Report fingerprint rewrites and confirmation changes. Writes nothing."""
    counts = _Counts()
    affected = _affected_item_ids(session)
    for chunk in _chunks(affected):
        _simulate_batch(session, settings, chunk, counts, write=False, storage=storage)
        session.expire_all()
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
    item_ids = _affected_item_ids(session)
    session.rollback()
    counts = _Counts()
    batches = 0
    for start in range(0, len(item_ids), batch_size):
        chunk = item_ids[start : start + batch_size]
        for attempt in range(5):
            batch_counts = _Counts()
            try:
                _set_batch_timeouts(session)
                _simulate_batch(
                    session,
                    settings,
                    chunk,
                    batch_counts,
                    write=True,
                    storage=storage,
                )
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
