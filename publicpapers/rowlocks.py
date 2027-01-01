"""Ordered paper and item locks for consensus and submission recomputes.

SQLite has no row locks, so every helper is a no-op there and reports the
requested rows as ready.
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from publicpapers.models import Item, Paper

# Postgres FOR NO KEY UPDATE. Writers updating the same row still serialize,
# and inserts that reference the row are not blocked.
_NO_KEY_UPDATE = {"key_share": True}


def _postgres(session: Session) -> bool:
    bind = session.get_bind()
    return bind is not None and bind.dialect.name == "postgresql"


def lock_paper_then_items(
    session: Session,
    paper_id: str,
    item_ids: list[str],
    *,
    skip_locked: bool = False,
) -> bool:
    """Lock one paper, then its items, in id order. False when a skip missed a row."""
    if not paper_id:
        return False
    if not _postgres(session):
        return True
    locked_paper = session.scalar(
        select(Paper.id)
        .where(Paper.id == paper_id)
        .order_by(Paper.id)
        .with_for_update(skip_locked=skip_locked, **_NO_KEY_UPDATE)
    )
    if locked_paper is None:
        return False
    wanted = sorted({item_id for item_id in item_ids if item_id})
    if not wanted:
        return True
    locked_items = set(
        session.scalars(
            select(Item.id)
            .where(Item.id.in_(wanted))
            .order_by(Item.id)
            .with_for_update(skip_locked=skip_locked, **_NO_KEY_UPDATE)
        )
    )
    return locked_items == set(wanted)


def lock_ready_papers(session: Session, paper_ids: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Lock papers then items with SKIP LOCKED.

    Returns ``(ready, busy, partial)``. ``partial`` papers were locked but at
    least one public item was busy, so the caller must release those locks.
    """
    if not paper_ids:
        return [], [], []
    if not _postgres(session):
        return list(paper_ids), [], []
    ordered = sorted(paper_ids)
    locked_papers = set(
        session.scalars(
            select(Paper.id)
            .where(Paper.id.in_(ordered))
            .order_by(Paper.id)
            .with_for_update(skip_locked=True, **_NO_KEY_UPDATE)
        )
    )
    missing = [paper_id for paper_id in paper_ids if paper_id not in locked_papers]
    existing_missing = set()
    if missing:
        existing_missing = set(session.scalars(select(Paper.id).where(Paper.id.in_(missing))))
    busy = [paper_id for paper_id in missing if paper_id in existing_missing]
    gone = [paper_id for paper_id in missing if paper_id not in existing_missing]
    candidates = [paper_id for paper_id in paper_ids if paper_id in locked_papers]
    if not candidates:
        return gone, busy, []
    item_rows = list(
        session.execute(
            select(Item.id, Item.paper_id)
            .where(
                Item.paper_id.in_(candidates),
                Item.is_hidden_test.is_(False),
            )
            .order_by(Item.id)
        )
    )
    item_ids = [item_id for item_id, _paper_id in item_rows]
    locked_items: set[str] = set()
    if item_ids:
        locked_items = set(
            session.scalars(
                select(Item.id)
                .where(Item.id.in_(item_ids))
                .order_by(Item.id)
                .with_for_update(skip_locked=True, **_NO_KEY_UPDATE)
            )
        )
    items_by_paper: dict[str, list[str]] = {}
    for item_id, paper_id in item_rows:
        items_by_paper.setdefault(paper_id, []).append(item_id)
    ready: list[str] = []
    partial: list[str] = []
    for paper_id in candidates:
        ids = items_by_paper.get(paper_id, [])
        if all(item_id in locked_items for item_id in ids):
            ready.append(paper_id)
        else:
            partial.append(paper_id)
    return gone + ready, busy, partial


def item_counts_for_papers(session: Session, paper_ids: list[str]) -> dict[str, int]:
    """Unlocked public-item counts for a window of papers."""
    if not paper_ids:
        return {}
    rows = session.execute(
        select(Item.paper_id, func.count())
        .where(Item.paper_id.in_(paper_ids), Item.is_hidden_test.is_(False))
        .group_by(Item.paper_id)
    )
    return {paper_id: int(count) for paper_id, count in rows}
