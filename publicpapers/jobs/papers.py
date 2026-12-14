"""Paper maintenance. `reclassify` is safe to run more than once."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone

from sqlalchemy import select

from publicpapers.checks.references import norm_doi
from publicpapers.config import get_settings
from publicpapers.corpus.http import PoliteClient, RateLimited
from publicpapers.corpus.metadata import openalex_batch, openalex_credentials
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.fields import field_from_openalex, field_from_stored_topic, reclassify_field, topic_ids_from_work
from publicpapers.suggestions import close_satisfied_field_suggestions, note_reclassified_field
from publicpapers.intake.fetch import UpstreamError
from publicpapers.models import CorpusPaper, MetadataChange, Paper

_OPENALEX_BATCH = 100
# PR #35 pass 1, about 12:50–1:10 AM ET on 14 Dec 2026 (UTC-5).
# Ten minutes of padding on each side, so 12:40–1:20 AM ET.
_PR35_START = datetime(2026, 12, 14, 5, 40, tzinfo=timezone.utc)
_PR35_END = datetime(2026, 12, 14, 6, 20, tzinfo=timezone.utc)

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
    reclassify_parser.add_argument(
        "--doi-cap",
        type=int,
        default=None,
        help="Most DOIs to ask OpenAlex for in this run. Default is the configured cap.",
    )
    args = parser.parse_args(argv)
    if args.cmd != "reclassify":
        parser.error(f"unknown command {args.cmd}")
    return reclassify(dry_run=bool(args.dry_run), doi_cap=args.doi_cap)


def reclassify(*, dry_run: bool = False, doi_cap: int | None = None) -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    session = make_session_factory(engine)()
    cap = settings.reclassify_doi_cap if doi_cap is None else doi_cap
    try:
        try:
            works = _fetch_openalex_for_reclassify(
                session,
                settings.contact_email,
                cap=max(0, cap),
                floor=settings.openalex_remaining_floor,
            )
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
    """True when a live topic is still worth a request.

    Stored topic ids and an already recorded OpenAlex field are not fetched.
    """
    if row.field_source == _OPENALEX_SOURCE or row.field_override or row.topic_field_id:
        return False
    return bool(row.doi)


def _rows_missing_topic(session, model, cap: int, seen: set[str]) -> list[str]:
    """DOIs that still need a live topic. Rows that already store one are skipped."""
    if cap < 1:
        return []
    dois: list[str] = []
    last_id = ""
    while len(dois) < cap:
        batch = session.execute(
            select(model.id, model.doi)
            .where(
                model.id > last_id,
                model.doi.is_not(None),
                model.topic_field_id.is_(None),
                model.field_source.is_(None),
                model.field_override.is_(None),
            )
            .order_by(model.id)
            .limit(min(200, cap - len(dois)))
        ).all()
        if not batch:
            break
        last_id = batch[-1][0]
        for _row_id, raw in batch:
            doi = norm_doi(raw or "")
            if doi and doi not in seen:
                seen.add(doi)
                dois.append(doi)
                if len(dois) >= cap:
                    break
    return dois


def _fetch_openalex_for_reclassify(session, contact: str, *, cap: int, floor: int) -> dict[str, dict]:
    """At most `cap` DOIs, in list batches of 100. Stop while credits remain.

    A row that already stores a topic field id is not asked again.
    """
    seen: set[str] = set()
    dois = _rows_missing_topic(session, CorpusPaper, cap, seen)
    if len(dois) < cap:
        dois.extend(_rows_missing_topic(session, Paper, cap - len(dois), seen))
    if not dois:
        return {}
    print(f"openalex refresh dois={len(dois)} cap={cap}", flush=True)
    mailto, api_key = openalex_credentials(contact)
    http = PoliteClient(contact)
    found: dict[str, dict] = {}
    remaining: float | None = None
    try:
        for start in range(0, len(dois), _OPENALEX_BATCH):
            if remaining is not None and remaining <= floor:
                print("openalex refresh stopped: remaining credits at floor", flush=True)
                break
            if not http.breaker_allow("api.openalex.org"):
                print("openalex refresh stopped early", flush=True)
                break
            chunk = dois[start : start + _OPENALEX_BATCH]
            try:
                works, remaining = openalex_batch(http, chunk, mailto, api_key)
            except (RateLimited, UpstreamError, ValueError):
                print("openalex refresh stopped early", flush=True)
                break
            found.update(works)
            if remaining is not None and remaining <= floor:
                print("openalex refresh stopped: remaining credits at floor", flush=True)
                break
    finally:
        http.client.close()
    return found


def _remember(moves: list[tuple[str, str, str]] | None, doi: str, old: str, new: str) -> None:
    if moves is not None and old != new:
        moves.append((old, new, doi))


def _print_field_changes(moves: list[tuple[str, str, str]]) -> None:
    """old -> new counts, with a few DOIs. No request headers and no keys."""
    grouped: dict[tuple[str, str], list[str]] = {}
    for old, new, doi in moves:
        grouped.setdefault((old, new), [])
        if doi and doi not in grouped[(old, new)] and len(grouped[(old, new)]) < 3:
            grouped[(old, new)].append(doi)
    counts = Counter((old, new) for old, new, _doi in moves)
    if counts:
        print("field changes:", flush=True)
        for (old, new), count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
            sample = " ".join(grouped[(old, new)])
            print(f"  {old} -> {new} {count} {sample}".rstrip(), flush=True)
    away = sum(count for (old, new), count in counts.items() if old == "medicine" and new != "medicine")
    back = sum(count for (old, new), count in counts.items() if new == "medicine" and old != "medicine")
    print(f"medicine summary: away {away} back {back}", flush=True)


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


def _store_topic(row, work: dict) -> None:
    if row is None:
        return
    for key, value in topic_ids_from_work(work).items():
        if value and not getattr(row, key, None):
            setattr(row, key, value)


def _has_identifier(row, paper=None) -> bool:
    """A DOI or an OpenAlex id means keywords must not guess the field."""
    for item in (row, paper):
        if item is None:
            continue
        if item.doi or item.openalex_id:
            return True
    return False


_TOPIC_ATTRS = ("topic_field_id", "topic_subfield_id", "topic_field", "topic_subfield")


def _stored_field(row) -> str | None:
    if row is None:
        return None
    subject = getattr(row, "subject", None) or ""
    if not any(getattr(row, attr, None) for attr in _TOPIC_ATTRS) and not subject:
        return None
    # Subject alone is used only when it is a field or subfield name.
    # Topic display names that do not name a discipline return None.
    # Papers do not store that label; only the corpus row does.
    return field_from_stored_topic(
        field_id=row.topic_field_id or "",
        subfield_id=row.topic_subfield_id or "",
        field_name=row.topic_field or "",
        subfield_name=row.topic_subfield or "",
        subject="" if any(getattr(row, attr, None) for attr in _TOPIC_ATTRS) else subject,
    )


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
    for batch in _each_batch(session, CorpusPaper):
      for row in batch:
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
        _store_topic(row, work)
        _store_topic(paper, work)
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
    for batch in _each_batch(session, Paper):
      for paper in batch:
        if paper.source == "calibration" or paper.id in seen:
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
        _store_topic(paper, work)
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
    for batch in _each_batch(session, CorpusPaper):
      for row in batch:
        doi = norm_doi(row.doi or "")
        paper = session.get(Paper, row.paper_id) if row.paper_id else None
        if row.paper_id:
            linked.add(row.paper_id)
        locked = row.field_override or (paper.field_override if paper is not None else None)
        if locked:
            changed += _apply_override(row, paper, locked, moves, doi)
            continue
        stored = _stored_field(row) or _stored_field(paper)
        if stored and row.field_source != _OPENALEX_SOURCE and (paper is None or paper.field_source != _OPENALEX_SOURCE):
            changed += _assign_openalex(session, row, paper, stored, moves, doi)
            if doi:
                openalex_dois.add(doi)
            continue
        if _known_openalex(row, paper) or _has_identifier(row, paper):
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
    for batch in _each_batch(session, Paper):
      for paper in batch:
        if paper.source == "calibration" or paper.id in linked:
            continue
        doi = norm_doi(paper.doi or "")
        if paper.field_override:
            changed += _apply_override(None, paper, paper.field_override, moves, doi)
            continue
        stored = _stored_field(paper)
        if stored and paper.field_source != _OPENALEX_SOURCE:
            changed += _assign_openalex(session, None, paper, stored, moves, doi)
            continue
        if (
            paper.field_source == _OPENALEX_SOURCE
            or paper.openalex_id
            or paper.doi
            or doi in openalex_dois
        ):
            continue
        new = reclassify_field(paper.field or "", title=paper.title or "")
        if new == paper.field:
            continue
        old = paper.field or ""
        paper.field = new
        note_reclassified_field(session, paper, old, new)
        _remember(moves, doi, old, new)
        changed += 1
    changed += _revert_pr35_medicine_moves(session, moves)
    changed += close_satisfied_field_suggestions(session)
    return changed


def _each_batch(session, model, size: int = 200):
    """Load a slice, then drop it. A full table must not sit in memory."""
    last = ""
    while True:
        rows = list(
            session.scalars(select(model).where(model.id > last).order_by(model.id).limit(size))
        )
        if not rows:
            break
        yield rows
        last = rows[-1].id
        session.flush()
        session.expire_all()


def _assign_openalex(session, row, paper, new: str, moves, doi: str) -> int:
    _mark_openalex(row)
    _mark_openalex(paper)
    moved = False
    if row is not None and (row.field or "") != new:
        old = row.field or ""
        row.field = new
        _remember(moves, doi, old, new)
        moved = True
    if paper is not None and (paper.field or "") != new:
        old = paper.field or ""
        paper.field = new
        note_reclassified_field(session, paper, old, new)
        if not moved:
            _remember(moves, doi, old, new)
        moved = True
    return 1 if moved else 0


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _revert_pr35_medicine_moves(session, moves) -> int:
    """Restore medicine after the keyword pass on 14 Dec 2026, 12:40–1:20 AM ET.

    The earlier restore missed most rows. It only looked at three destination
    fields, and it ran after topic-title guesses had already changed the field
    and stamped field_source. This uses the last reclassify row in that window
    whose old value is medicine. A topic that has since been confirmed
    (field_source openalex) is kept. The field is restored only when it is
    still the value that window wrote.
    """
    latest: dict[str, tuple[datetime, str, str]] = {}
    last = ""
    while True:
        rows = list(
            session.scalars(
                select(MetadataChange)
                .where(
                    MetadataChange.id > last,
                    MetadataChange.source == "reclassify",
                    MetadataChange.applied_at >= _PR35_START,
                    MetadataChange.applied_at < _PR35_END,
                )
                .order_by(MetadataChange.id)
                .limit(200)
            )
        )
        if not rows:
            break
        last = rows[-1].id
        for change in rows:
            if not change.paper_id or change.applied_at is None:
                continue
            when = _as_utc(change.applied_at)
            if when < _PR35_START or when >= _PR35_END:
                continue
            previous = latest.get(change.paper_id)
            if previous is None or previous[0] <= when:
                latest[change.paper_id] = (when, change.old_value or "", change.new_value or "")
        session.expire_all()
    changed = 0
    for paper_id, (_when, old_value, new_value) in latest.items():
        if old_value != "medicine" or not new_value or new_value == "medicine":
            continue
        paper = session.get(Paper, paper_id)
        if paper is None or paper.field_override or paper.field_source == _OPENALEX_SOURCE:
            continue
        if paper.field != new_value:
            continue
        old = paper.field or ""
        paper.field = "medicine"
        note_reclassified_field(session, paper, old, "medicine")
        _remember(moves, norm_doi(paper.doi or ""), old, "medicine")
        corpus = session.scalar(select(CorpusPaper).where(CorpusPaper.paper_id == paper.id))
        if (
            corpus is not None
            and not corpus.field_override
            and corpus.field_source != _OPENALEX_SOURCE
            and corpus.field == old
        ):
            corpus.field = "medicine"
        changed += 1
    return changed
