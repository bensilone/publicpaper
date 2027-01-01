"""Rebuild or retire stored items whose text is incomplete.

Dry-run is the default. Automatic in-place repair is limited to items with
no submissions, so existing quotes stay valid for audit. A second run
changes nothing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from publicpapers.context import snapshot_bytes
from publicpapers.intake.jats import parse_jats
from publicpapers.item_quality import incomplete_reason
from publicpapers.models import Item, Lease, Paper, Submission
from publicpapers.service import recompute_paper, utcnow
from publicpapers.storage import Storage

logger = logging.getLogger("publicpapers")


@dataclass
class RepairCounts:
    scanned: int = 0
    incomplete: int = 0
    rebuilt: int = 0
    retired: int = 0
    skipped_submitted: int = 0
    leases_released: int = 0
    papers_recomputed: int = 0
    reasons: dict[str, int] = field(default_factory=dict)


def _release_open_leases(session: Session, item_id: str, now) -> int:
    released = 0
    rows = session.scalars(
        select(Lease).where(
            Lease.item_id == item_id,
            Lease.submitted_at.is_(None),
            Lease.released_at.is_(None),
        )
    )
    for lease in rows:
        lease.released_at = now
        lease.release_reason = lease.release_reason or "cannot_process"
        released += 1
    return released


def _rebuilt_text(paper: Paper, item: Item, parsed_items: list) -> str | None:
    same_kind = [row for row in parsed_items if row.kind == item.kind]
    if item.position < len(same_kind) and same_kind[item.position].text:
        candidate = same_kind[item.position].text
        if incomplete_reason(item.kind, candidate) is None:
            return candidate
    stored = (item.text or "").strip()
    for row in same_kind:
        if incomplete_reason(item.kind, row.text) is None and (
            stored[:40] in row.text or row.text[:40] in stored
        ):
            return row.text
    if len(same_kind) == 1 and incomplete_reason(item.kind, same_kind[0].text) is None:
        return same_kind[0].text
    return None


def repair_incomplete_items(
    session: Session,
    storage: Storage | None,
    *,
    dry_run: bool = True,
    batch_size: int = 50,
    limit: int | None = None,
) -> RepairCounts:
    """Scan public items. Dry-run writes nothing."""
    counts = RepairCounts()
    batch_size = max(1, int(batch_size or 50))
    stmt = (
        select(Item)
        .where(Item.is_hidden_test.is_(False), Item.retired_at.is_(None))
        .order_by(Item.id)
    )
    if limit is not None:
        stmt = stmt.limit(max(0, int(limit)))
    rows = list(session.scalars(stmt))
    submitted = set(session.scalars(select(Submission.item_id).distinct()))
    parsed_cache: dict[str, list] = {}
    touched_papers: set[str] = set()
    pending = 0
    now = utcnow()

    for item in rows:
        counts.scanned += 1
        reason = incomplete_reason(item.kind, item.text)
        if reason is None:
            continue
        counts.incomplete += 1
        counts.reasons[reason] = counts.reasons.get(reason, 0) + 1
        paper = session.get(Paper, item.paper_id)
        rebuilt = None
        if paper is not None:
            if paper.id not in parsed_cache:
                raw = snapshot_bytes(storage, paper)
                parsed_cache[paper.id] = parse_jats(raw).items if raw else []
            rebuilt = _rebuilt_text(paper, item, parsed_cache[paper.id])
        has_submission = item.id in submitted
        if rebuilt and rebuilt != item.text and not has_submission:
            counts.rebuilt += 1
            if not dry_run:
                item.text = rebuilt
                pending += 1
            continue
        if has_submission:
            counts.skipped_submitted += 1
            continue
        counts.retired += 1
        if not dry_run:
            item.retired_at = now
            counts.leases_released += _release_open_leases(session, item.id, now)
            touched_papers.add(item.paper_id)
            pending += 1
        if not dry_run and pending >= batch_size:
            session.commit()
            pending = 0

    if dry_run:
        session.rollback()
        return counts
    if pending:
        session.commit()
    for paper_id in touched_papers:
        paper = session.get(Paper, paper_id)
        if paper is None:
            continue
        recompute_paper(session, paper, utcnow())
        counts.papers_recomputed += 1
    if touched_papers:
        session.commit()
    logger.info(
        "repair_incomplete scanned=%s incomplete=%s rebuilt=%s retired=%s skipped_submitted=%s",
        counts.scanned,
        counts.incomplete,
        counts.rebuilt,
        counts.retired,
        counts.skipped_submitted,
    )
    return counts
