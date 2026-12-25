"""Random corpus rows by index range, not ORDER BY random()."""

from __future__ import annotations

import secrets

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from publicpapers.models import CorpusPaper

# int4 max. Keys and probes stay inside a signed 32-bit column.
SAMPLE_SPACE = 2_147_483_647


def new_sample_key() -> int:
    return secrets.randbelow(SAMPLE_SPACE)


def sample_statement(
    *,
    fields: list[str] | None,
    eras: list[str] | None,
    band: str,
    probe: int,
    wrap: bool,
    assignment_filter=None,
) -> Select:
    """One indexed probe.

    `band` is `rich` (tables or statistics), `checkable` (supplementary or
    references, and not already rich), or `other`. `wrap` is the second probe
    when nothing sits at or above `probe`: it reads the lowest key, which is
    the uniform wrap to the start of the range. Recency probes pass
    `eras=["older", "unknown"]` or `eras=["newer", "unknown"]`; partial
    indexes on those IN lists keep the sample_key order.
    """
    statement = select(CorpusPaper).where(
        CorpusPaper.status == "indexed",
        CorpusPaper.retracted == False,  # noqa: E712 — match the btree equality
    )
    if fields:
        statement = statement.where(CorpusPaper.field.in_(fields))
    if assignment_filter is not None and getattr(assignment_filter, "active", False):
        from publicpapers.assignment_filters import paper_filter_clauses

        statement = statement.where(CorpusPaper.paper_id.is_(None))
        for clause in paper_filter_clauses(CorpusPaper, assignment_filter):
            statement = statement.where(clause)
    if band == "rich":
        statement = statement.where(CorpusPaper.rich == True)  # noqa: E712
    elif band == "checkable":
        statement = statement.where(
            CorpusPaper.rich == False,  # noqa: E712
            CorpusPaper.checkable == True,  # noqa: E712
        )
    elif band == "other":
        statement = statement.where(CorpusPaper.checkable == False)  # noqa: E712
    else:
        raise ValueError(f"unknown sample band {band}")
    if eras:
        statement = statement.where(CorpusPaper.era.in_(eras))
    if wrap:
        statement = statement.where(CorpusPaper.sample_key < probe)
    else:
        statement = statement.where(CorpusPaper.sample_key >= probe)
    return statement.order_by(CorpusPaper.sample_key.asc()).limit(1)


def sample_indexed(
    session: Session,
    *,
    fields: list[str] | None,
    eras: list[str] | None,
    assignment_filter=None,
) -> CorpusPaper | None:
    """Prefer papers with tables or statistics, then other checkable papers."""
    probe = secrets.randbelow(SAMPLE_SPACE - 1) + 1
    for band in ("rich", "checkable", "other"):
        for wrap in (False, True):
            row = session.scalars(
                sample_statement(
                    fields=fields,
                    eras=eras,
                    band=band,
                    probe=probe,
                    wrap=wrap,
                    assignment_filter=assignment_filter,
                )
            ).first()
            if row is not None:
                return row
    return None
