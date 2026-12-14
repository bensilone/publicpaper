"""Paper maintenance. `reclassify` is safe to run more than once."""

from __future__ import annotations

import argparse
from collections import Counter

from sqlalchemy import and_, or_, select

from publicpapers.checks.references import norm_doi
from publicpapers.config import get_settings
from publicpapers.corpus.http import PoliteClient, RateLimited
from publicpapers.corpus.metadata import _openalex, openalex_credentials
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.fields import field_from_openalex, reclassify_field
from publicpapers.suggestions import close_satisfied_field_suggestions, note_reclassified_field
from publicpapers.intake.fetch import UpstreamError
from publicpapers.models import CorpusPaper, Paper

# Rows still in these fields may disagree with OpenAlex. A later pass refetches them.
_REFRESH_FIELDS = ("math", "physics", "social_science", "other")
# Title keywords must not replace a field that came from an OpenAlex topic.
_OPENALEX_SOURCE = "openalex"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Maintain stored papers")
    sub = parser.add_subparsers(dest="cmd", required=True)
    reclassify_parser = sub.add_parser("reclassify")
    reclassify_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the field transitions without writing them.",
    )
    args = parser.parse_args(argv)
    if args.cmd != "reclassify":
        parser.error(f"unknown command {args.cmd}")
    return reclassify(dry_run=bool(args.dry_run))


def reclassify(*, dry_run: bool = False) -> int:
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
        moves: list[tuple[str, str, str]] = []
        changed = reclassify_stored(session, works, moves)
        if dry_run:
            session.rollback()
        else:
            session.commit()
    finally:
        session.close()
    print(f"changed {changed} fields", flush=True)
    _print_field_changes(moves)
    return 0


def _needs_openalex(row) -> bool:
    """True when this pass should load the live topic for the row.

    The refresh fields are the buckets a topic often corrects. Any other row
    that already has an OpenAlex id, and has not been locked to that topic,
    is loaded once so title keywords cannot replace the topic first.
    """
    if (row.field or "") in _REFRESH_FIELDS:
        return True
    return bool(row.openalex_id) and row.field_source != _OPENALEX_SOURCE


def _openalex_clause(model):
    return or_(
        model.field.in_(_REFRESH_FIELDS),
        and_(
            model.openalex_id.is_not(None),
            or_(model.field_source.is_(None), model.field_source != _OPENALEX_SOURCE),
        ),
    )


def _fetch_openalex_for_reclassify(session, contact: str) -> dict[str, dict]:
    """Works for rows whose topic may still disagree with the stored field.

    A failure leaves rows that already have an OpenAlex id untouched by keywords.
    """
    dois: list[str] = []
    seen: set[str] = set()
    rows = list(session.scalars(select(CorpusPaper).where(_openalex_clause(CorpusPaper))))
    papers = list(
        session.scalars(
            select(Paper).where(_openalex_clause(Paper), Paper.source != "calibration")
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


def _remember(moves: list[tuple[str, str, str]] | None, doi: str, old: str, new: str) -> None:
    if moves is not None and old != new:
        moves.append((old, new, doi))


def _print_field_changes(moves: list[tuple[str, str, str]]) -> None:
    """old -> new counts, with a few DOIs. No request headers and no keys."""
    if not moves:
        return
    grouped: dict[tuple[str, str], list[str]] = {}
    for old, new, doi in moves:
        grouped.setdefault((old, new), [])
        if doi and doi not in grouped[(old, new)] and len(grouped[(old, new)]) < 3:
            grouped[(old, new)].append(doi)
    print("field changes:", flush=True)
    counts = Counter((old, new) for old, new, _doi in moves)
    for (old, new), count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
        sample = " ".join(grouped[(old, new)])
        print(f"  {old} -> {new} {count} {sample}".rstrip(), flush=True)


def _has_openalex_id(row) -> bool:
    return row is not None and bool(row.openalex_id)


def _stamped_field(row, paper) -> str | None:
    """Field already assigned from an OpenAlex topic, if either row says so."""
    if row is not None and row.field_source == _OPENALEX_SOURCE:
        return row.field or ""
    if paper is not None and paper.field_source == _OPENALEX_SOURCE:
        return paper.field or ""
    return None


def _known_openalex(row, paper) -> bool:
    if _stamped_field(row, paper) is not None:
        return True
    return _has_openalex_id(row) or _has_openalex_id(paper)


def _mark_openalex(row) -> None:
    if row is not None and row.field_source != _OPENALEX_SOURCE:
        row.field_source = _OPENALEX_SOURCE


def apply_topic_fields(session, works_by_doi: dict[str, dict], moves: list[tuple[str, str, str]] | None = None) -> int:
    """Set fields from OpenAlex works. The same works a second time change nothing.

    A topic that maps to a field is recorded as the source. Title keywords do
    not replace that field on a later pass.
    """
    wanted = {norm_doi(doi): work for doi, work in works_by_doi.items() if norm_doi(doi) and isinstance(work, dict)}
    if not wanted:
        return 0
    changed = 0
    seen: set[str] = set()
    for row in session.scalars(select(CorpusPaper)):
        doi = norm_doi(row.doi or "")
        work = wanted.get(doi)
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
            changed += _apply_override(row, paper, locked, moves, doi)
            continue
        old_row = row.field or ""
        old_paper = None if paper is None else (paper.field or "")
        _mark_openalex(row)
        _mark_openalex(paper)
        row_changed = new != old_row
        paper_changed = paper is not None and new != old_paper
        if not row_changed and not paper_changed:
            continue
        if row_changed:
            row.field = new
            _remember(moves, doi, old_row, new)
        if paper_changed:
            paper.field = new
            note_reclassified_field(session, paper, old_paper, new)
            if not row_changed or old_paper != old_row:
                _remember(moves, doi, old_paper or "", new)
        changed += 1
    for paper in session.scalars(select(Paper).where(Paper.source != "calibration")):
        if paper.id in seen:
            continue
        doi = norm_doi(paper.doi or "")
        work = wanted.get(doi)
        if work is None:
            continue
        if paper.field_override:
            changed += _apply_override(None, paper, paper.field_override, moves, doi)
            continue
        new = field_from_openalex(work)
        if not new:
            continue
        old = paper.field or ""
        _mark_openalex(paper)
        if new == old:
            continue
        paper.field = new
        note_reclassified_field(session, paper, old, new)
        _remember(moves, doi, old, new)
        changed += 1
    return changed


def _apply_override(row, paper, locked: str, moves, doi: str) -> int:
    """field_override wins. Returns 1 when a stored field changes."""
    changed = False
    if row is not None and (row.field != locked or row.field_override != locked):
        old = row.field or ""
        row.field = locked
        row.field_override = locked
        if old != locked:
            _remember(moves, doi, old, locked)
        changed = True
    if paper is not None and (paper.field != locked or paper.field_override != locked):
        old = paper.field or ""
        paper.field = locked
        paper.field_override = locked
        if old != locked:
            _remember(moves, doi, old, locked)
        changed = True
    return 1 if changed else 0


def reclassify_stored(
    session,
    works_by_doi: dict[str, dict] | None = None,
    moves: list[tuple[str, str, str]] | None = None,
) -> int:
    """Recompute fields. The same rows and the same works change nothing the second time.

    Precedence is field_override, then an OpenAlex topic when that topic maps
    to a field, then title and subject keywords, then the stored field.
    Keywords never replace a field that came from OpenAlex.
    """
    changed = apply_topic_fields(session, works_by_doi or {}, moves)
    linked: set[str] = set()
    openalex_dois: set[str] = set()
    for row in session.scalars(select(CorpusPaper)):
        doi = norm_doi(row.doi or "")
        paper = session.get(Paper, row.paper_id) if row.paper_id else None
        if row.paper_id:
            linked.add(row.paper_id)
        locked = row.field_override or (paper.field_override if paper is not None else None)
        if locked:
            changed += _apply_override(row, paper, locked, moves, doi)
            continue
        if _known_openalex(row, paper):
            # Title and journal keywords must not replace an OpenAlex topic.
            # A row that only has an OpenAlex id keeps its field until a live
            # topic in this pass assigns one. That assignment already ran.
            target = _stamped_field(row, paper)
            if doi:
                openalex_dois.add(doi)
            if target is None:
                continue
            _mark_openalex(row)
            _mark_openalex(paper)
            moved = False
            if row.field != target:
                old = row.field or ""
                row.field = target
                _remember(moves, doi, old, target)
                moved = True
            if paper is not None and paper.field != target:
                old = paper.field or ""
                paper.field = target
                note_reclassified_field(session, paper, old, target)
                _remember(moves, doi, old, target)
                moved = True
            if moved:
                changed += 1
            continue
        new = reclassify_field(
            row.field or "",
            title=row.title or "",
            subject=row.subject or "",
        )
        old_row = row.field or ""
        old_paper = None if paper is None else (paper.field or "")
        row_changed = new != old_row
        paper_changed = paper is not None and new != old_paper
        if not row_changed and not paper_changed:
            continue
        if row_changed:
            row.field = new
            _remember(moves, doi, old_row, new)
        if paper_changed:
            paper.field = new
            note_reclassified_field(session, paper, old_paper, new)
            if not row_changed or old_paper != old_row:
                _remember(moves, doi, old_paper or "", new)
        changed += 1
    for paper in session.scalars(select(Paper).where(Paper.source != "calibration")):
        if paper.id in linked:
            continue
        doi = norm_doi(paper.doi or "")
        if paper.field_override:
            changed += _apply_override(None, paper, paper.field_override, moves, doi)
            continue
        if paper.field_source == _OPENALEX_SOURCE or paper.openalex_id or doi in openalex_dois:
            continue
        new = reclassify_field(paper.field or "", title=paper.title or "")
        if new == paper.field:
            continue
        old = paper.field or ""
        paper.field = new
        note_reclassified_field(session, paper, old, new)
        _remember(moves, doi, old, new)
        changed += 1
    changed += close_satisfied_field_suggestions(session)
    return changed
