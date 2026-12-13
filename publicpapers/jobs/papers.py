"""Paper maintenance. `reclassify` is safe to run more than once."""

from __future__ import annotations

import argparse

from sqlalchemy import select

from publicpapers.config import get_settings
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.fields import reclassify_field
from publicpapers.models import CorpusPaper, Paper


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Maintain stored papers")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("reclassify")
    args = parser.parse_args(argv)
    if args.cmd != "reclassify":
        parser.error(f"unknown command {args.cmd}")
    return reclassify()


def reclassify() -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    session = make_session_factory(engine)()
    try:
        changed = reclassify_stored(session)
        session.commit()
    finally:
        session.close()
    print(f"changed {changed} fields", flush=True)
    return 0


def reclassify_stored(session) -> int:
    """Recompute fields from title, journal, and subject. A second run changes nothing."""
    changed = 0
    linked: set[str] = set()
    for row in session.scalars(select(CorpusPaper)):
        new = reclassify_field(
            row.field or "",
            title=row.title or "",
            journal=row.journal or "",
            subject=row.subject or "",
        )
        if row.paper_id:
            linked.add(row.paper_id)
        if new == row.field:
            continue
        row.field = new
        changed += 1
        if row.paper_id:
            paper = session.get(Paper, row.paper_id)
            if paper is not None and paper.field != new:
                paper.field = new
    for paper in session.scalars(select(Paper).where(Paper.source != "calibration")):
        if paper.id in linked:
            continue
        new = reclassify_field(paper.field or "", title=paper.title or "")
        if new == paper.field:
            continue
        paper.field = new
        changed += 1
    return changed
