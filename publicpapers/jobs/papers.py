"""Paper maintenance. `reclassify` is safe to run more than once."""

from __future__ import annotations

import argparse

from sqlalchemy import select

from publicpapers.checks.references import norm_doi
from publicpapers.config import get_settings
from publicpapers.corpus.http import PoliteClient, RateLimited
from publicpapers.corpus.metadata import _openalex, openalex_credentials
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.fields import field_from_openalex, reclassify_field
from publicpapers.suggestions import close_satisfied_field_suggestions, note_reclassified_field
from publicpapers.intake.fetch import UpstreamError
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
        try:
            works = _fetch_openalex_for_reclassify(session, settings.contact_email)
        except Exception:
            print("openalex refresh skipped", flush=True)
            works = {}
        changed = reclassify_stored(session, works)
        session.commit()
    finally:
        session.close()
    print(f"changed {changed} fields", flush=True)
    return 0


def _fetch_openalex_for_reclassify(session, contact: str) -> dict[str, dict]:
    """Works for rows that may still be in the wrong field.

    Math and physics include method topics. Social science and other are where
    computer science, engineering, and psychology landed before those fields
    existed. A failure leaves the local title pass to run.
    """
    dois: list[str] = []
    seen: set[str] = set()
    refresh = ("math", "physics", "social_science", "other")
    rows = list(session.scalars(select(CorpusPaper).where(CorpusPaper.field.in_(refresh))))
    papers = list(
        session.scalars(
            select(Paper).where(Paper.field.in_(refresh), Paper.source != "calibration")
        )
    )
    for row in [*rows, *papers]:
        doi = norm_doi(row.doi or "")
        if doi and doi not in seen:
            seen.add(doi)
            dois.append(doi)
    if not dois:
        return {}
    mailto, api_key = openalex_credentials(contact)
    http = PoliteClient(contact)
    found: dict[str, dict] = {}
    try:
        for start in range(0, len(dois), 25):
            try:
                found.update(_openalex(http, dois[start : start + 25], mailto, api_key))
            except (RateLimited, UpstreamError, ValueError):
                print("openalex refresh stopped early", flush=True)
                break
    finally:
        http.client.close()
    return found


def apply_topic_fields(session, works_by_doi: dict[str, dict]) -> int:
    """Set fields from OpenAlex works. The same works a second time change nothing."""
    wanted = {norm_doi(doi): work for doi, work in works_by_doi.items() if norm_doi(doi) and isinstance(work, dict)}
    if not wanted:
        return 0
    changed = 0
    seen: set[str] = set()
    for row in session.scalars(select(CorpusPaper)):
        work = wanted.get(norm_doi(row.doi or ""))
        if work is None:
            continue
        new = field_from_openalex(work)
        if not new:
            continue
        paper = session.get(Paper, row.paper_id) if row.paper_id else None
        if paper is not None:
            seen.add(paper.id)
        if row.field_override or (paper is not None and paper.field_override):
            locked = row.field_override or paper.field_override
            if row.field != locked:
                row.field = locked
                row.field_override = locked
                changed += 1
            if paper is not None and (paper.field != locked or paper.field_override != locked):
                paper.field = locked
                paper.field_override = locked
                changed += 1
            continue
        row_changed = new != (row.field or "")
        paper_changed = paper is not None and paper.field != new
        if not row_changed and not paper_changed:
            continue
        if row_changed:
            row.field = new
        if paper_changed:
            old = paper.field
            paper.field = new
            note_reclassified_field(session, paper, old, new)
        changed += 1
    for paper in session.scalars(select(Paper).where(Paper.source != "calibration")):
        if paper.id in seen:
            continue
        work = wanted.get(norm_doi(paper.doi or ""))
        if work is None:
            continue
        if paper.field_override:
            if paper.field != paper.field_override:
                paper.field = paper.field_override
                changed += 1
            continue
        new = field_from_openalex(work)
        if not new or new == paper.field:
            continue
        old = paper.field
        paper.field = new
        note_reclassified_field(session, paper, old, new)
        changed += 1
    return changed


def reclassify_stored(session, works_by_doi: dict[str, dict] | None = None) -> int:
    """Recompute fields from OpenAlex works when given, then from stored text.

    A second call with the same rows and the same works changes nothing.
    """
    changed = apply_topic_fields(session, works_by_doi or {})
    linked: set[str] = set()
    for row in session.scalars(select(CorpusPaper)):
        new = reclassify_field(
            row.field or "",
            title=row.title or "",
            journal=row.journal or "",
            subject=row.subject or "",
        )
        paper = session.get(Paper, row.paper_id) if row.paper_id else None
        if row.paper_id:
            linked.add(row.paper_id)
        locked = row.field_override or (paper.field_override if paper is not None else None)
        if locked:
            if row.field != locked or row.field_override != locked:
                row.field = locked
                row.field_override = locked
                changed += 1
            if paper is not None and (paper.field != locked or paper.field_override != locked):
                paper.field = locked
                paper.field_override = locked
                changed += 1
            continue
        row_changed = new != (row.field or "")
        paper_changed = paper is not None and paper.field != new
        if not row_changed and not paper_changed:
            continue
        if row_changed:
            row.field = new
        if paper_changed:
            old = paper.field
            paper.field = new
            note_reclassified_field(session, paper, old, new)
        changed += 1
    for paper in session.scalars(select(Paper).where(Paper.source != "calibration")):
        if paper.id in linked:
            continue
        if paper.field_override:
            if paper.field != paper.field_override:
                paper.field = paper.field_override
                changed += 1
            continue
        new = reclassify_field(paper.field or "", title=paper.title or "")
        if new == paper.field:
            continue
        old = paper.field
        paper.field = new
        note_reclassified_field(session, paper, old, new)
        changed += 1
    changed += close_satisfied_field_suggestions(session)
    return changed
