"""Persist a resume cursor. A crashed batch is run again; inserts are idempotent."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from publicpapers.models import CorpusCheckpoint


def load_checkpoint(session: Session, source: str, mode: str) -> CorpusCheckpoint:
    row = session.get(CorpusCheckpoint, (source, mode))
    if row is not None:
        return row
    row = CorpusCheckpoint(
        source=source,
        mode=mode,
        cursor="",
        seen=0,
        stored=0,
        updated_at=datetime.now(timezone.utc),
    )
    session.add(row)
    session.flush()
    return row


def save_checkpoint(
    session: Session,
    source: str,
    mode: str,
    *,
    cursor: str,
    seen: int,
    stored: int,
) -> CorpusCheckpoint:
    row = load_checkpoint(session, source, mode)
    row.cursor = cursor
    row.seen = seen
    row.stored = stored
    row.updated_at = datetime.now(timezone.utc)
    session.flush()
    return row
