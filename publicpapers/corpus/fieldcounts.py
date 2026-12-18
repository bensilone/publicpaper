"""Indexed field totals in a tiny table.

The web process reads ``corpus_field_counts`` only. It does not group
``corpus_papers``. ``python -m publicpapers corpus refresh-field-counts``
fills the table from the corpus. After that fill, inserts and field changes
keep the rows current. Before the fill, the table stays empty and the
homepage shows studies opened for checking.
"""

from __future__ import annotations

from sqlalchemy import delete, event, func, select, text
from sqlalchemy.orm import Session

from publicpapers.models import CorpusFieldCount, CorpusPaper

_listening = False


def register_corpus_field_counts() -> None:
    """Listen for corpus field changes. A second call does nothing."""
    global _listening
    if _listening:
        return
    event.listen(CorpusPaper, "after_insert", _after_insert)
    event.listen(CorpusPaper, "after_update", _after_update)
    _listening = True


def refresh_corpus_field_counts(session: Session) -> int:
    """Replace the summary with one group from corpus_papers.

    This is the only place that groups that table. Run it as a job, not from
    a request and not from application startup. Returns the number of studies.
    """
    rows = session.execute(select(CorpusPaper.field, func.count()).group_by(CorpusPaper.field)).all()
    buckets: dict[str, int] = {}
    for field, count in rows:
        key = str(field or "other")
        buckets[key] = buckets.get(key, 0) + int(count or 0)
    session.execute(delete(CorpusFieldCount))
    total = 0
    for field, count in buckets.items():
        session.add(CorpusFieldCount(field=field, count=count))
        total += count
    session.flush()
    return total


def indexed_field_pairs(session: Session) -> list[tuple[str, int]]:
    """Read the summary. An empty table means the refresh job has not run."""
    rows = session.execute(
        select(CorpusFieldCount.field, CorpusFieldCount.count).where(CorpusFieldCount.count > 0)
    ).all()
    return [(str(field), int(count)) for field, count in rows]


def _after_insert(mapper, connection, target) -> None:
    _adjust(connection, None, getattr(target, "field", None) or "other")


def _after_update(mapper, connection, target) -> None:
    from sqlalchemy import inspect

    history = inspect(target).attrs.field.history
    if not history.has_changes():
        return
    old = history.deleted[0] if history.deleted else None
    _adjust(connection, old, getattr(target, "field", None) or "other")


def _adjust(connection, old: str | None, new: str | None) -> None:
    previous = str(old) if old else None
    current = str(new or "other")
    if previous == current:
        return
    if connection.execute(text("SELECT 1 FROM corpus_field_counts LIMIT 1")).first() is None:
        return
    if previous:
        _bump(connection, previous, -1)
    _bump(connection, current, 1)


def _bump(connection, field: str, delta: int) -> None:
    if delta > 0:
        connection.execute(
            text(
                """
                INSERT INTO corpus_field_counts (field, count)
                VALUES (:field, :delta)
                ON CONFLICT (field) DO UPDATE
                SET count = corpus_field_counts.count + :delta
                """
            ),
            {"field": field, "delta": delta},
        )
        return
    connection.execute(
        text(
            """
            UPDATE corpus_field_counts
            SET count = CASE WHEN count + :delta < 0 THEN 0 ELSE count + :delta END
            WHERE field = :field
            """
        ),
        {"field": field, "delta": delta},
    )
