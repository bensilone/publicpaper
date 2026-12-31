"""Paper maintenance. `reclassify` is safe to run more than once."""

from __future__ import annotations

import argparse
import contextvars
import re
from collections import Counter
from datetime import datetime, timezone

from sqlalchemy import select, text

from publicpapers.checks.references import norm_doi
from publicpapers.config import get_settings
from publicpapers.corpus.http import PoliteClient, RateLimited
from publicpapers.corpus.metadata import openalex_batch, openalex_credentials
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.fields import (
    hold_medicine,
    decide_field,
    explain_field,
    field_from_stored_topic,
    keyword_field,
    reclassify_field,
    topic_ids_from_work,
    topics_payload,
    work_from_row,
)
from publicpapers.suggestions import close_satisfied_field_suggestions, note_reclassified_field
from publicpapers.intake.fetch import UpstreamError
from publicpapers.models import CorpusPaper, JobWatermark, MetadataChange, Paper

_OPENALEX_BATCH = 100
# PR #35 pass 1 was about 05:50–06:00 UTC (12:50–1:00 AM ET). Later passes
# the same morning are outside that slice. The restore covers the whole UTC day.
_PR35_START = datetime(2026, 12, 14, 5, 40, tzinfo=timezone.utc)
_PR35_END = datetime(2026, 12, 14, 6, 20, tzinfo=timezone.utc)
_DEC14_START = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)
_DEC14_END = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
# Dec 14 19:00–22:00 EST. Those passes stamped the misfiles this refresh asks again.
_MISFILE_START = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
_MISFILE_END = datetime(2026, 12, 15, 3, 0, tzinfo=timezone.utc)
_KEYWORD_TARGETS = ("social_science", "computer_science", "engineering")
_KEYWORD_FIELDS = _KEYWORD_TARGETS

# Rows still in these fields may disagree with OpenAlex. A later pass refetches them.
_REFRESH_FIELDS = ("math", "physics", "social_science", "other")
# Title keywords must not replace a field that came from an OpenAlex topic.
_OPENALEX_SOURCE = "openalex"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Maintain stored papers")
    sub = parser.add_subparsers(dest="cmd", required=True)
    repair_parser = sub.add_parser(
        "repair-jats-metadata",
        help="Re-extract title, authors, and English trans-title from stored JATS.",
    )
    repair_parser.add_argument("--doi", default="", help="Repair one DOI.")
    repair_parser.add_argument("--pmcid", default="", help="Repair one PMCID.")
    repair_parser.add_argument("--limit", type=int, default=200, help="Most papers to inspect.")
    repair_parser.add_argument("--dry-run", action="store_true", help="Print repairs without writing them.")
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
    reclassify_parser.add_argument(
        "--diagnose-restore",
        action="store_true",
        help="Count 14 Dec medicine reclassify rows by why they would not be restored. Writes nothing.",
    )
    reclassify_parser.add_argument(
        "--diagnose-fields",
        default="",
        help="Comma-separated paper ids. Print the current field, the proposed field, and the top topics. Writes nothing.",
    )
    reclassify_parser.add_argument(
        "--revert-since",
        default="",
        help="Undo reclassify moves applied at or after this UTC timestamp. Idempotent.",
    )
    reclassify_parser.add_argument("--from", dest="revert_from", default="", help="Only undo this old field.")
    reclassify_parser.add_argument("--to", dest="revert_to", default="", help="Only undo moves that landed on this field.")
    empty_parser = sub.add_parser(
        "confirm-empty",
        help="Confirm public papers that have confirmed items and no countable live items left.",
    )
    empty_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the papers that would confirm and write nothing.",
    )
    override_parser = sub.add_parser(
        "license-override",
        help="Set or clear an admin override for showing a paper's full text.",
    )
    override_parser.add_argument("--paper-id", default="", help="Paper id.")
    override_parser.add_argument("--doi", default="", help="Paper DOI.")
    override_parser.add_argument("--pmcid", default="", help="Paper PMCID.")
    override_parser.add_argument("--allow", action="store_true", help="Allow full text after human review.")
    override_parser.add_argument("--deny", action="store_true", help="Hide full text after human review.")
    override_parser.add_argument("--clear", action="store_true", help="Remove the override and use the license records.")
    override_parser.add_argument("--note", default="", help="Why the override was set.")
    override_parser.add_argument("--reviewed-by", default="", help="Operator who reviewed the license.")
    hidden_parser = sub.add_parser(
        "license-hidden-report",
        help="List confirmed public papers whose stored snapshot the license gate would hide.",
    )
    hidden_parser.add_argument("--json", action="store_true", help="Print JSON instead of text.")
    args = parser.parse_args(argv)
    if args.cmd == "repair-jats-metadata":
        return repair_jats_metadata_command(
            doi=args.doi,
            pmcid=args.pmcid,
            limit=args.limit,
            dry_run=bool(args.dry_run),
        )
    if args.cmd == "confirm-empty":
        return confirm_empty_command(dry_run=bool(args.dry_run))
    if args.cmd == "license-override":
        return license_override_command(
            paper_id=args.paper_id,
            doi=args.doi,
            pmcid=args.pmcid,
            allow=bool(args.allow),
            deny=bool(args.deny),
            clear=bool(args.clear),
            note=args.note,
            reviewed_by=args.reviewed_by,
        )
    if args.cmd == "license-hidden-report":
        return license_hidden_report_command(as_json=bool(args.json))
    if args.cmd != "reclassify":
        parser.error(f"unknown command {args.cmd}")
    if args.diagnose_fields:
        return diagnose_fields([part.strip() for part in args.diagnose_fields.split(",") if part.strip()])
    if args.diagnose_restore:
        return diagnose_restore()
    if args.revert_since:
        return revert_reclassify(
            since=_parse_since(args.revert_since),
            from_field=args.revert_from,
            to_field=args.revert_to,
            dry_run=bool(args.dry_run),
        )
    return reclassify(dry_run=bool(args.dry_run), doi_cap=args.doi_cap)


def _parse_since(value: str) -> datetime:
    text_value = value.strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text_value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _lock_timeout(session) -> None:
    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        session.execute(text("SET LOCAL lock_timeout = '5s'"))


def revert_reclassify(
    *,
    since: datetime,
    from_field: str = "",
    to_field: str = "",
    dry_run: bool = False,
    session=None,
) -> int:
    """Put fields back using the reclassify change log. A second run changes nothing.

    Commits every 200 writes. A lock timeout stops the run; rows already
    committed stay reverted.
    """
    from sqlalchemy.exc import DBAPIError

    own_session = session is None
    if own_session:
        settings = get_settings()
        engine = make_engine(settings.database_url)
        init_db(engine, corpus_indexes=False)
        session = make_session_factory(engine)()
    try:
        rows = list(
            session.scalars(
                select(MetadataChange)
                .where(
                    MetadataChange.source == "reclassify",
                    MetadataChange.applied_at >= since,
                )
                .order_by(MetadataChange.applied_at.desc(), MetadataChange.id.desc())
            )
        )
        chosen = [
            row
            for row in rows
            if (not from_field or (row.old_value or "") == from_field)
            and (not to_field or (row.new_value or "") == to_field)
        ]
        counts: Counter[str] = Counter()
        pending = 0
        for row in chosen:
            target = row.old_value or ""
            corpus = session.get(CorpusPaper, row.corpus_id) if row.corpus_id else None
            paper = session.get(Paper, row.paper_id) if row.paper_id else None
            if paper is None and corpus is not None and corpus.paper_id:
                paper = session.get(Paper, corpus.paper_id)
            if corpus is None and paper is None:
                counts["missing"] += 1
                continue
            current = (corpus.field if corpus is not None else paper.field) or ""
            if current == target:
                counts["already"] += 1
                continue
            if current != (row.new_value or ""):
                counts["skipped"] += 1
                continue
            counts["revert"] += 1
            if dry_run:
                continue
            try:
                _lock_timeout(session)
                if corpus is not None:
                    corpus.field = target
                if paper is not None and (paper.field or "") == (row.new_value or ""):
                    paper.field = target
                    _sync_question_fields(session, paper, target)
                elif paper is not None and (paper.field or "") == target:
                    _sync_question_fields(session, paper, target)
                from publicpapers.service import new_id as _new_id

                session.add(
                    MetadataChange(
                        id=_new_id(),
                        paper_id=None if paper is None else paper.id,
                        corpus_id=None if corpus is None else corpus.id,
                        suggestion_id=None,
                        kind="wrong_field",
                        old_value=row.new_value,
                        new_value=target,
                        suggester_login=None,
                        confirmer_count=0,
                        suggested_at=datetime.now(timezone.utc),
                        applied_at=datetime.now(timezone.utc),
                        source="reclassify_revert",
                    )
                )
                session.flush()
            except DBAPIError as exc:
                session.rollback()
                print(f"revert stopped: {type(exc).__name__}", flush=True)
                break
            pending += 1
            if pending >= 200:
                session.commit()
                pending = 0
        if not dry_run and pending:
            session.commit()
        print(
            "revert "
            f"since={since.isoformat()} from={from_field or '*'} to={to_field or '*'} "
            f"candidates={len(chosen)} revert={counts['revert']} already={counts['already']} "
            f"skipped={counts['skipped']} missing={counts['missing']} dry_run={dry_run}",
            flush=True,
        )
    finally:
        if own_session:
            session.close()
    return 0


# Set only by the reclassify job. Each stored-row batch then commits, or rolls
# back when this is a dry run, so no transaction holds corpus_papers for the
# whole pass or during the OpenAlex fetch.
_batch_hook: contextvars.ContextVar = contextvars.ContextVar("reclassify_batch_hook", default=None)
_batch_size: contextvars.ContextVar = contextvars.ContextVar("reclassify_batch_size", default=200)


def reclassify(*, dry_run: bool = False, doi_cap: int | None = None) -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine, corpus_indexes=False)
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
            session.rollback()
        else:
            # Miss marks are a short write. End that transaction before the
            # field pass. A dry run keeps none of them.
            if dry_run:
                session.rollback()
            else:
                session.commit()
        moves: list[tuple[str, str, str]] = []
        resume = ("", "") if dry_run else _reclassify_resume(session)
        if resume[0]:
            print(f"reclassify resume {resume[0]}:{resume[1]}", flush=True)
        token = _batch_hook.set(session.rollback if dry_run else session.commit)
        try:
            changed = reclassify_stored(session, works, moves, resume=resume)
        finally:
            _batch_hook.reset(token)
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
    """DOIs that still need a live topic. Keyword fields and needs_topic come first.

    Rows that already store a topic field id are skipped. An exact topic name
    in subject is also skipped, because that lookup needs no request.
    """
    from publicpapers.topics import field_for_topic_name
    from sqlalchemy import and_, case, or_

    if cap < 1:
        return []
    dois: list[str] = []
    priority = case(
        (model.field_source == "needs_fetch", 0),
        (model.field_source == "needs_topic", 1),
        (model.field_source == _OPENALEX_SOURCE, 2),
        else_=3,
    )
    columns = [model.id, model.doi, model.field, model.field_source]
    if hasattr(model, "subject"):
        columns.append(model.subject)
    last_key = (-1, "")
    while len(dois) < cap:
        batch = session.execute(
            select(*columns)
            .where(
                model.doi.is_not(None),
                model.topic_field_id.is_(None),
                model.field_override.is_(None),
                or_(
                    model.field_source.is_(None),
                    model.field_source == "needs_topic",
                    model.field_source == "needs_fetch",
                    # A stamp with no topic id was a guess. Ask again.
                    model.field_source == _OPENALEX_SOURCE,
                ),
                or_(priority > last_key[0], and_(priority == last_key[0], model.id > last_key[1])),
            )
            .order_by(priority, model.id)
            .limit(min(200, max(cap - len(dois), 1)))
        ).all()
        if not batch:
            break
        last = batch[-1]
        if last.field_source == "needs_fetch":
            last_rank = 0
        elif last.field_source == "needs_topic":
            last_rank = 1
        elif last.field_source == _OPENALEX_SOURCE:
            last_rank = 2
        else:
            last_rank = 3
        last_key = (last_rank, last.id)
        added = False
        for row in batch:
            subject = getattr(row, "subject", None) or ""
            if subject and field_for_topic_name(subject):
                continue
            doi = norm_doi(row.doi or "")
            if doi and doi not in seen:
                seen.add(doi)
                dois.append(doi)
                added = True
                if len(dois) >= cap:
                    break
        if not added and len(batch) < 200:
            break
        if not added:
            # The page was only exact topic names. Keep scanning.
            continue
    return dois


def _has_topics_json(row) -> bool:
    stored = getattr(row, "topics_json", None)
    return isinstance(stored, list) and any(isinstance(topic, dict) for topic in stored)


def _remember_doi(dois: list[str], seen: set[str], cap: int, doi: str | None) -> bool:
    """Append one DOI. Returns True when the cap is full."""
    key = norm_doi(doi or "")
    if not key or key in seen:
        return len(dois) >= cap
    seen.add(key)
    dois.append(key)
    return len(dois) >= cap


def _evening_misfile_ids(session) -> set[str]:
    """Paper and corpus ids moved by reclassify on Dec 14 19:00–22:00 EST."""
    rows = session.execute(
        select(MetadataChange.paper_id, MetadataChange.corpus_id).where(
            MetadataChange.source == "reclassify",
            MetadataChange.applied_at >= _MISFILE_START,
            MetadataChange.applied_at < _MISFILE_END,
        )
    ).all()
    found: set[str] = set()
    for paper_id, corpus_id in rows:
        if paper_id:
            found.add(paper_id)
        if corpus_id:
            found.add(corpus_id)
    return found


def _mapping_field(row) -> str | None:
    """New mapping of the stored topic, with no title and no hysteresis."""
    work = work_from_row(row)
    if not work:
        return None
    return explain_field(work).get("field")


def _take_ids(session, model, ids: set[str], dois: list[str], seen: set[str], cap: int) -> None:
    pending = [item for item in ids if item]
    while pending and len(dois) < cap:
        chunk = pending[:200]
        pending = pending[200:]
        for row in session.scalars(select(model).where(model.id.in_(chunk))):
            if row.field_override or _has_topics_json(row):
                continue
            if _remember_doi(dois, seen, cap, row.doi):
                return


def _take_disagreements(session, model, dois: list[str], seen: set[str], cap: int, *, kind: str) -> None:
    """Rows that store only a primary topic and disagree with the new mapping or a phrase."""
    last = ""
    while len(dois) < cap:
        rows = list(
            session.scalars(
                select(model)
                .where(
                    model.id > last,
                    model.doi.is_not(None),
                    model.field_override.is_(None),
                    model.topic_field_id.is_not(None),
                    model.topics_json.is_(None),
                )
                .order_by(model.id)
                .limit(200)
            )
        )
        if not rows:
            break
        last = rows[-1].id
        for row in rows:
            if kind == "keyword":
                hit = keyword_field(" ".join(part for part in (row.title or "", getattr(row, "abstract_text", "") or "") if part))
                if not hit or hit == (row.field or ""):
                    continue
            elif kind == "top3":
                parent = _field_from_topic_id(row.topic_field_id)
                stored = row.field or ""
                # A method or earth primary must not be resolved offline.
                if parent in {"other", "math", "physics"} and stored in _OFFLINE_PARENTS and stored != parent:
                    pass
                elif stored == "biology" and parent in _OFFLINE_PARENTS and parent != "biology":
                    pass
                else:
                    detailed = _mapping_field(row)
                    if not parent or not detailed or detailed == parent or stored != parent:
                        continue
            else:
                mapped = _mapping_field(row)
                if not mapped or mapped == (row.field or ""):
                    continue
            if _remember_doi(dois, seen, cap, row.doi):
                return


def _refresh_dois(session, cap: int, seen: set[str]) -> list[str]:
    """DOIs for this run, at most `cap`.

    Public papers come before the corpus. Paper misfiles, then public papers
    that still have no topic (including an openalex stamp that never stored a
    topic id), then corpus misfiles. A corpus misfile backlog cannot use the
    cap before those public papers are asked. Then a phrase that disagrees,
    then a stored topic whose mapping disagrees. Rows that already store
    top-3 topics are left for the offline decision.
    """
    if cap < 1:
        return []
    dois: list[str] = []
    misfiles = _evening_misfile_ids(session)
    if misfiles:
        _take_ids(session, Paper, misfiles, dois, seen, cap)
    if len(dois) < cap:
        dois.extend(_rows_missing_topic(session, Paper, cap - len(dois), seen))
    if misfiles and len(dois) < cap:
        _take_ids(session, CorpusPaper, misfiles, dois, seen, cap)
    if len(dois) < cap:
        dois.extend(_rows_missing_topic(session, CorpusPaper, cap - len(dois), seen))
    for kind in ("keyword", "mapping", "top3"):
        if len(dois) >= cap:
            break
        _take_disagreements(session, Paper, dois, seen, cap, kind=kind)
        if len(dois) < cap:
            _take_disagreements(session, CorpusPaper, dois, seen, cap, kind=kind)
    return dois


def _fetch_openalex_for_reclassify(session, contact: str, *, cap: int, floor: int) -> dict[str, dict]:
    """At most `cap` DOIs, in list batches of 100. Stop while credits remain.

    A row that already stores a topic field id is not asked again.
    """
    seen: set[str] = set()
    dois = _refresh_dois(session, cap, seen)
    # The DOI read must not stay open across the network calls.
    session.commit()
    if not dois:
        return {}
    print(f"openalex refresh dois={len(dois)} cap={cap}", flush=True)
    mailto, api_key = openalex_credentials(contact)
    http = PoliteClient(contact)
    found: dict[str, dict] = {}
    remaining: float | None = None
    missed: list[str] = []
    rate_limited = False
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
            except RateLimited:
                print("openalex rate limited; using stored topics", flush=True)
                rate_limited = True
                break
            except (UpstreamError, ValueError):
                print("openalex refresh stopped early", flush=True)
                break
            found.update(works)
            if remaining is not None and remaining <= floor:
                print("openalex refresh stopped: remaining credits at floor", flush=True)
                break
            for doi in chunk:
                if doi not in found:
                    missed.append(doi)
        for doi in [] if rate_limited else missed:
            if remaining is not None and remaining <= floor:
                print("openalex refresh stopped: remaining credits at floor", flush=True)
                break
            if not http.breaker_allow("api.openalex.org"):
                print("openalex refresh stopped early", flush=True)
                break
            try:
                works, remaining = openalex_batch(http, [doi], mailto, api_key, single=True)
            except (RateLimited, UpstreamError, ValueError):
                print("openalex refresh stopped early", flush=True)
                break
            found.update(works)
    finally:
        http.client.close()
    _mark_fetch_misses(session, [doi for doi in dois if doi not in found])
    return found


def _mark_fetch_misses(session, dois: list[str]) -> None:
    """Rows a batch and a single-DOI lookup both missed. The next run asks again."""
    if not dois:
        return
    wanted = set(dois)
    for model in (CorpusPaper, Paper):
        rows = session.scalars(select(model).where(model.doi.in_(list(wanted))))
        for row in rows:
            if norm_doi(row.doi or "") not in wanted:
                continue
            if row.topic_field_id or row.field_source == _OPENALEX_SOURCE:
                continue
            row.field_source = "needs_fetch"


def _log_field_decision(doi: str, old: str, new: str, decision: dict) -> None:
    """old, new, scores, and topic ids. No request headers and no keys."""
    scores = ",".join(
        f"{field}:{value:.2f}"
        for field, value in sorted((decision.get("scores") or {}).items(), key=lambda item: (-item[1], item[0]))
    )
    topics = ",".join(
        f"{topic.get('id') or '-'}:{topic.get('score')}" for topic in (decision.get("topics") or [])[:3]
    )
    print(f"field {doi} {old} -> {new} scores={scores} topics={topics}", flush=True)


def diagnose_fields(tokens: list[str]) -> int:
    """Print proposed fields for paper ids. Writes nothing."""
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    session = make_session_factory(engine)()
    try:
        for token in tokens:
            paper = _paper_by_token(session, token)
            if paper is None:
                print(f"id={token} missing", flush=True)
                continue
            decision = decision_for_stored(paper)
            scores = ",".join(
                f"{field}:{value:.2f}"
                for field, value in sorted((decision.get("scores") or {}).items(), key=lambda item: (-item[1], item[0]))
            )
            topics = ",".join(
                f"{topic.get('id') or '-'}:{topic.get('name') or '-'}:{topic.get('score')}"
                for topic in (decision.get("topics") or [])[:3]
            ) or "-"
            print(
                f"id={paper.id} current={paper.field or '-'} proposed={decision.get('field') or '-'} "
                f"scores={scores or '-'} topics={topics}",
                flush=True,
            )
        session.rollback()
    finally:
        session.close()
    return 0


def decision_for_stored(paper) -> dict:
    """The decision ``--diagnose-fields`` prints. Reclassify uses ``decide_field`` too."""
    return decide_field(
        paper=paper,
        work_or_stored_topics=work_from_row(paper),
        title=paper.title or "",
        abstract=getattr(paper, "abstract_text", "") or "",
        current=paper.field or "",
    )


def _paper_by_token(session, token: str):
    exact = session.get(Paper, token)
    if exact is not None:
        return exact
    rows = list(session.scalars(select(Paper).where(Paper.id.startswith(token)).limit(2)))
    if len(rows) == 1:
        return rows[0]
    return None


def _work_from_stored(paper) -> dict:
    """Stored top-3 topics, or the one primary topic a reclassify pass saved."""
    return work_from_row(paper)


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
    payload = topics_payload(work)
    if payload:
        row.topics_json = payload
    if work.get("cited_by_count") is not None and getattr(row, "cited_by_count", None) is None:
        try:
            row.cited_by_count = int(work.get("cited_by_count") or 0)
        except (TypeError, ValueError):
            pass


def _has_identifier(row, paper=None) -> bool:
    """A DOI or an OpenAlex id means keywords must not guess the field."""
    for item in (row, paper):
        if item is None:
            continue
        if item.doi or item.openalex_id:
            return True
    return False


_TOPIC_ATTRS = ("topic_field_id", "topic_subfield_id", "topic_field", "topic_subfield")


def _field_from_topic_id(field_id: str | None) -> str | None:
    if not field_id:
        return None
    from publicpapers.fields import _bucket_from_openalex_id

    return _bucket_from_openalex_id(f"https://openalex.org/fields/{field_id}")


def _authoritative_field(row, paper=None) -> str | None:
    """Topic field id, then an exact topic title.

    A stored field id always wins, including over an earlier keyword move and
    over an openalex stamp. Ids describe the OpenAlex field. An exact topic
    display name is the same fact when the id was never stored.
    """
    from publicpapers.topics import field_for_topic_name

    for item in (row, paper):
        if item is None:
            continue
        mapped = _field_from_topic_id(getattr(item, "topic_field_id", None))
        if mapped:
            return mapped
    subject = getattr(row, "subject", None) or ""
    named = field_for_topic_name(subject) if subject else None
    if named:
        return named
    stamped = (row is not None and row.field_source == _OPENALEX_SOURCE) or (
        paper is not None and paper.field_source == _OPENALEX_SOURCE
    )
    if stamped:
        return None
    return _stored_field(row) or _stored_field(paper)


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


def apply_topic_fields(
    session,
    works_by_doi: dict[str, dict],
    moves: list[tuple[str, str, str]] | None = None,
) -> tuple[int, set[str]]:
    """Set fields from OpenAlex works. The same works a second time change nothing.

    Returns the number of rows that changed and the corpus and paper ids this
    pass decided. ``reclassify_stored`` skips those ids so it cannot move a
    row back in the same pass. A stored field stays when the new score does
    not lead by a clear margin.
    """
    wanted = {norm_doi(doi): work for doi, work in works_by_doi.items() if norm_doi(doi) and isinstance(work, dict)}
    if not wanted:
        return 0, set()
    changed = 0
    decided: set[str] = set()
    seen: set[str] = set()
    for batch in _each_batch(session, CorpusPaper):
      for row in batch:
        doi = norm_doi(row.doi or "")
        work = wanted.get(doi)
        if work is None:
            continue
        paper = session.get(Paper, row.paper_id) if row.paper_id else None
        decided.add(row.id)
        if paper is not None:
            seen.add(paper.id)
            decided.add(paper.id)
        if row.field_override or (paper is not None and paper.field_override):
            locked = row.field_override or paper.field_override
            changed += _apply_override(row, paper, locked, moves, doi)
            continue
        old_row = row.field or ""
        old_paper = None if paper is None else (paper.field or "")
        title = " ".join(part for part in ((row.title or ""), (paper.title if paper is not None else "")) if part)
        abstract = " ".join(
            part
            for part in (
                getattr(row, "abstract_text", "") or "",
                (paper.abstract_text if paper is not None else "") or "",
            )
            if part
        )
        decision = decide_field(
            row=row,
            paper=paper,
            work_or_stored_topics=work,
            title=title,
            abstract=abstract,
            current=old_paper or old_row,
        )
        new = hold_medicine(old_paper or old_row, decision["field"], f"{title} {abstract}")
        if not new:
            continue
        _store_topic(row, work)
        _store_topic(paper, work)
        _mark_openalex(row)
        _mark_openalex(paper)
        row_changed = new != old_row
        paper_changed = paper is not None and new != old_paper
        if row_changed or paper_changed:
            _log_field_decision(doi, old_paper or old_row, new, decision)
        if not row_changed and not paper_changed:
            continue
        if row_changed:
            row.field = new
            _remember(moves, doi, old_row, new)
        if paper_changed:
            paper.field = new
            _sync_question_fields(session, paper, new)
            if not row_changed or old_paper != old_row:
                _remember(moves, doi, old_paper or "", new)
        note_reclassified_field(
            session,
            paper,
            old_paper if paper_changed else old_row,
            new,
            corpus=row,
        )
        changed += 1
    for batch in _each_batch(session, Paper):
      for paper in batch:
        if paper.source == "calibration" or paper.id in seen:
            continue
        doi = norm_doi(paper.doi or "")
        work = wanted.get(doi)
        if work is None:
            continue
        decided.add(paper.id)
        if paper.field_override:
            changed += _apply_override(None, paper, paper.field_override, moves, doi)
            continue
        old = paper.field or ""
        decision = decide_field(
            paper=paper,
            work_or_stored_topics=work,
            title=paper.title or "",
            abstract=paper.abstract_text or "",
            current=old,
        )
        new = hold_medicine(old, decision["field"], f"{paper.title or ''} {paper.abstract_text or ''}")
        if not new:
            continue
        _store_topic(paper, work)
        _mark_openalex(paper)
        if new == old:
            continue
        _log_field_decision(doi, old, new, decision)
        paper.field = new
        note_reclassified_field(session, paper, old, new)
        _remember(moves, doi, old, new)
        changed += 1
    return changed, decided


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


def _primary_only(row, paper) -> bool:
    """True when the only stored topic is the primary, with no top-3 list."""
    saw = False
    for item in (row, paper):
        if item is None:
            continue
        if _has_topics_json(item):
            return False
        if work_from_row(item):
            saw = True
    return saw


# A single stored primary may move only onto one of these parent-id fields.
_OFFLINE_PARENTS = frozenset(
    {
        "medicine",
        "biology",
        "chemistry",
        "engineering",
        "computer_science",
        "psychology",
        "social_science",
    }
)
def _stored_fields(row, paper) -> list[str]:
    stored = []
    if row is not None:
        stored.append(row.field or "")
    if paper is not None:
        stored.append(paper.field or "")
    return stored


_PLANT_NOT_ENGINEERING = re.compile(
    r"plant hydraulic|\bcrops?\b|food security|botanical",
    re.I,
)


def _row_text(row, paper, title: str) -> str:
    parts = [title or ""]
    for item in (row, paper):
        if item is None:
            continue
        for attr in ("title", "topic_field", "topic_subfield", "subject", "abstract_text"):
            parts.append(getattr(item, attr, None) or "")
    return " ".join(part for part in parts if part)


def _primary_destination(row, paper, title: str, proposed: str | None) -> str | None:
    """Field to write, or None when the row should stay as stored.

    A work with top-3 topics uses the full decision. A primary-only row may
    move only to its parent-id field, and only when that field is a concrete
    discipline. other, math, and physics wait for a top-3 fetch, as does any
    third field. A biology row also waits, so one Physiology or Biomedical
    Engineering primary cannot rename it.

    A clinical or veterinary medicine row stays medicine. A biochemistry,
    cell-biology, or animal parent id does not override a patient, a cancer,
    or a veterinary case. Plant hydraulics is not engineering.
    """
    if not _primary_only(row, paper):
        return proposed
    parent = _authoritative_field(row, paper)
    stored = _stored_fields(row, paper)
    blob = _row_text(row, paper, title)
    if parent not in _OFFLINE_PARENTS:
        # Math and physics are not offline parents, but a title can still correct them.
        # Earth and planetary science (other) may leave a math filing. It does not
        # pull a biology or chemistry row onto other.
        if parent == "other" and set(stored) == {"math"}:
            return "other"
        if parent in {"math", "physics"}:
            choice = _title_correction(parent, blob)
            if (
                choice
                and choice != parent
                and stored
                and not all(field == choice for field in stored)
                and "biology" not in stored
                and not (
                    "medicine" in stored
                    and hold_medicine("medicine", choice, blob) == "medicine"
                    and choice != "medicine"
                )
            ):
                return choice
        return None
    # The parent id is the fallback. A title can correct it, and the same
    # correction has to fire on every pass or the row flips back.
    choice = _title_correction(parent, blob)
    if not stored or all(field == choice for field in stored):
        return None
    if "biology" in stored:
        return None
    if "medicine" in stored and hold_medicine("medicine", choice, blob) == "medicine" and choice != "medicine":
        return None
    if choice == "engineering" and _PLANT_NOT_ENGINEERING.search(blob):
        return None
    return choice


def _title_correction(parent: str | None, blob: str) -> str | None:
    """A title signal the parent field id does not carry.

    The same title produces the same field on every pass.
    """
    if parent == "engineering" and re.search(
        r"\bnatural language\b|\btime[- ]series classification\b", blob, re.I
    ):
        return "computer_science"
    if (
        parent == "engineering"
        and re.search(r"electrical stimulation", blob, re.I)
        and re.search(r"\bpain\b|strength training", blob, re.I)
    ):
        return "medicine"
    if parent in {"math", "physics"} and re.search(
        r"\bexcess mortality\b|\bcovid-19\b|\btarget trial\b|\bheart failure\b", blob, re.I
    ):
        return "medicine"
    if (
        parent == "physics"
        and re.search(r"\bquantum\b", blob, re.I)
        and re.search(
            r"quantum comput|quantum algorithm|convolutional|neural networks?|architecture search",
            blob,
            re.I,
        )
    ):
        return "computer_science"
    if (
        parent == "computer_science"
        and re.search(r"\brfid\b", blob, re.I)
        and re.search(r"\bantennas?\b", blob, re.I)
    ):
        return "engineering"
    return parent


def _reclassify_resume(session) -> tuple[str, str]:
    """Phase and last finished id. Empty when the previous run completed."""
    row = session.get(JobWatermark, "reclassify")
    raw = (row.cursor or "") if row is not None else ""
    phase, _, ident = raw.partition(":")
    if phase not in {"corpus", "paper"}:
        return "", ""
    return phase, ident


def _save_reclassify_cursor(session, value: str) -> None:
    """Remember the last finished id. Tests that do not commit a batch skip this."""
    if _batch_hook.get() is None:
        return
    now = datetime.now(timezone.utc)
    row = session.get(JobWatermark, "reclassify")
    if row is None:
        session.add(JobWatermark(name="reclassify", completed_at=now, cursor=value or None))
        return
    row.cursor = value or None
    row.completed_at = now


def reclassify_stored(
    session,
    works_by_doi: dict[str, dict] | None = None,
    moves: list[tuple[str, str, str]] | None = None,
    resume: tuple[str, str] | None = None,
) -> int:
    """Recompute fields. The same rows and the same works change nothing the second time.

    Precedence is field_override, then an OpenAlex topic when that topic maps
    to a field, then title and subject keywords, then the stored field.
    Keywords never replace a field that came from OpenAlex.
    """
    changed, decided = apply_topic_fields(session, works_by_doi or {}, moves)
    linked: set[str] = set()
    openalex_dois: set[str] = set()
    phase, ident = resume or ("", "")
    corpus_start = ident if phase == "corpus" else ""
    # A resume that skips earlier corpus rows must still know which papers
    # those rows own. Otherwise the paper loop classifies them on its own.
    if phase == "paper" or (phase == "corpus" and ident):
        linked = set(
            session.scalars(select(CorpusPaper.paper_id).where(CorpusPaper.paper_id.is_not(None)))
        )
    corpus_batches = () if phase == "paper" else _each_batch(session, CorpusPaper, start=corpus_start)
    for batch in corpus_batches:
      for row in batch:
        doi = norm_doi(row.doi or "")
        paper = session.get(Paper, row.paper_id) if row.paper_id else None
        if row.paper_id:
            linked.add(row.paper_id)
        if row.id in decided or (paper is not None and paper.id in decided):
            continue
        locked = row.field_override or (paper.field_override if paper is not None else None)
        if locked:
            changed += _apply_override(row, paper, locked, moves, doi)
            continue
        stored_work = work_from_row(row) or (work_from_row(paper) if paper is not None else {})
        if stored_work:
            title = " ".join(
                part for part in ((row.title or ""), (paper.title if paper is not None else "") or "") if part
            )
            abstract = " ".join(
                part
                for part in (
                    getattr(row, "abstract_text", "") or "",
                    (paper.abstract_text if paper is not None else "") or "",
                )
                if part
            )
            current = (paper.field if paper is not None and paper.field else None) or row.field or ""
            decision = decide_field(
                row=row,
                paper=paper,
                work_or_stored_topics=stored_work,
                title=title,
                abstract=abstract,
                current=current,
            )
            mapped = _primary_destination(row, paper, title, decision.get("field"))
            if _primary_only(row, paper) and not mapped:
                _mark_openalex(row)
                _mark_openalex(paper)
                if doi:
                    openalex_dois.add(doi)
                continue
            if mapped:
                agreed = (row.field or "") == mapped and row.field_source == _OPENALEX_SOURCE
                if paper is not None:
                    agreed = agreed and (paper.field or "") == mapped and paper.field_source == _OPENALEX_SOURCE
                if not agreed:
                    changed += _assign_openalex(session, row, paper, mapped, moves, doi)
                if doi:
                    openalex_dois.add(doi)
                continue
        stored = _authoritative_field(row, paper)
        if stored:
            agreed = (row.field or "") == stored and row.field_source == _OPENALEX_SOURCE
            if paper is not None:
                agreed = agreed and (paper.field or "") == stored and paper.field_source == _OPENALEX_SOURCE
            if not agreed:
                changed += _assign_openalex(session, row, paper, stored, moves, doi)
            if doi:
                openalex_dois.add(doi)
            continue
        if _known_openalex(row, paper) or _has_identifier(row, paper):
            # No topic id and no exact topic name. Keywords must not guess.
            # A preprint can still be put back to the field intake would store.
            if (row.field or "") in _KEYWORD_FIELDS and not row.topic_field_id:
                recovered = _intake_field(row)
                if recovered and recovered != (row.field or ""):
                    changed += _assign_field(session, row, paper, recovered, moves, doi, source=None)
                    if doi:
                        openalex_dois.add(doi)
                    continue
                if row.field_source != "needs_topic":
                    row.field_source = "needs_topic"
                if doi:
                    openalex_dois.add(doi)
                continue
            target = _stamped_field(row, paper)
            if doi:
                openalex_dois.add(doi)
            if target is None:
                continue
            if hold_medicine("medicine", target, _row_text(row, paper, "")) == "medicine" and target != "medicine":
                if (row.field or "") == "medicine" or (
                    paper is not None and (paper.field or "") == "medicine"
                ):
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
                note_reclassified_field(session, paper, old, target, corpus=row)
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
            _sync_question_fields(session, paper, new)
            if not row_changed or old_paper != old_row:
                _remember(moves, doi, old_paper or "", new)
        note_reclassified_field(
            session,
            paper,
            old_paper if paper_changed else old_row,
            new,
            corpus=row,
        )
        changed += 1
      _save_reclassify_cursor(session, f"corpus:{batch[-1].id}")
    paper_start = ident if phase == "paper" else ""
    _save_reclassify_cursor(session, "paper:")
    for batch in _each_batch(session, Paper, start=paper_start):
      for paper in batch:
        if paper.source == "calibration" or paper.id in linked or paper.id in decided:
            continue
        doi = norm_doi(paper.doi or "")
        if paper.field_override:
            changed += _apply_override(None, paper, paper.field_override, moves, doi)
            continue
        stored_work = work_from_row(paper)
        if stored_work:
            decision = decide_field(
                paper=paper,
                work_or_stored_topics=stored_work,
                title=paper.title or "",
                abstract=paper.abstract_text or "",
                current=paper.field or "",
            )
            mapped = _primary_destination(None, paper, paper.title or "", decision.get("field"))
            if _primary_only(None, paper) and not mapped:
                _mark_openalex(paper)
                continue
            if mapped:
                if (paper.field or "") != mapped or paper.field_source != _OPENALEX_SOURCE:
                    changed += _assign_openalex(session, None, paper, mapped, moves, doi)
                continue
        stored = _authoritative_field(None, paper)
        if stored:
            if (paper.field or "") != stored or paper.field_source != _OPENALEX_SOURCE:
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
      _save_reclassify_cursor(session, f"paper:{batch[-1].id}")
    changed += _revert_pr35_medicine_moves(session, moves, decided)
    changed += close_satisfied_field_suggestions(session)
    _save_reclassify_cursor(session, "")
    return changed


def _each_batch(session, model, size: int | None = None, start: str = ""):
    """Load a slice, then drop it. A full table must not sit in memory.

    The reclassify job commits or rolls back after each slice, so the
    transaction does not stay open for the whole table. ``start`` is the last
    id already finished, so a timed-out run continues there.
    """
    if size is None:
        size = _batch_size.get()
    last = start or ""
    while True:
        rows = list(
            session.scalars(select(model).where(model.id > last).order_by(model.id).limit(size))
        )
        if not rows:
            break
        yield rows
        last = rows[-1].id
        session.flush()
        hook = _batch_hook.get()
        if hook is not None:
            hook()
        session.expire_all()


def _assign_openalex(session, row, paper, new: str, moves, doi: str) -> int:
    return _assign_field(session, row, paper, new, moves, doi, source=_OPENALEX_SOURCE)


def _sync_question_fields(session, paper, new: str) -> None:
    """Open questions store a copy of the paper field. Serving reads the paper."""
    if paper is None:
        return
    from publicpapers.models import OpenQuestion

    for question in session.scalars(select(OpenQuestion).where(OpenQuestion.paper_id == paper.id)):
        question.field = new


def _assign_field(session, row, paper, new: str, moves, doi: str, *, source: str | None) -> int:
    blob = _row_text(row, paper, "")
    row_new = hold_medicine(row.field if row is not None else None, new, blob) or new
    paper_new = hold_medicine(paper.field if paper is not None else None, new, blob) or new
    note_old = None
    note_new = None
    moved = False
    if row is not None and (row.field or "") != row_new:
        old = row.field or ""
        row.field = row_new
        _remember(moves, doi, old, row_new)
        note_old = old
        note_new = row_new
        moved = True
    if paper is not None and (paper.field or "") != paper_new:
        old = paper.field or ""
        paper.field = paper_new
        if note_old is None:
            _remember(moves, doi, old, paper_new)
        note_old = old
        note_new = paper_new
        moved = True
    if source == _OPENALEX_SOURCE:
        _mark_openalex(row)
        _mark_openalex(paper)
    if moved and paper is not None:
        _sync_question_fields(session, paper, paper.field or paper_new)
    if moved and note_old is not None and note_new is not None:
        note_reclassified_field(session, paper, note_old, note_new, corpus=row)
    return 1 if moved else 0


def _intake_field(row) -> str | None:
    """Replay preprint intake. That is the only stored path back to the original field.

    Europe PMC and PMC keep no separate original field. updated_at is not
    touched by reclassify, so it does not date the keyword move.
    """
    if row is None or row.source not in {"medrxiv", "biorxiv"}:
        return None
    from publicpapers.fields import field_from_text
    from publicpapers.topics import field_for_topic_name

    if row.subject and field_for_topic_name(row.subject):
        return None
    guessed = field_from_text(f"{row.subject or ''} {row.title or ''}")
    if guessed:
        return guessed
    if row.source == "medrxiv":
        return "medicine"
    return "biology"


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _day_reclassify_rows(session):
    """Reclassify history on 14 Dec 2026 UTC, in id order."""
    last = ""
    while True:
        rows = list(
            session.scalars(
                select(MetadataChange)
                .where(
                    MetadataChange.id > last,
                    MetadataChange.source == "reclassify",
                    MetadataChange.applied_at >= _DEC14_START,
                    MetadataChange.applied_at < _DEC14_END,
                )
                .order_by(MetadataChange.id)
                .limit(200)
            )
        )
        if not rows:
            break
        last = rows[-1].id
        copied = [
            (
                row.paper_id,
                _as_utc(row.applied_at) if row.applied_at is not None else None,
                row.old_value or "",
                row.new_value or "",
            )
            for row in rows
        ]
        session.expire_all()
        yield from copied


def _corpus_for_paper(session, paper_id: str) -> list:
    return list(session.scalars(select(CorpusPaper).where(CorpusPaper.paper_id == paper_id)))


def _subject_and_stamp(paper, corpus_rows) -> tuple[str, bool, str | None]:
    """Subject text, whether any row is stamped, and the exact topic field if known."""
    from publicpapers.topics import field_for_topic_name

    subject = ""
    for row in corpus_rows:
        if row.subject:
            subject = row.subject
            break
    mapped = field_for_topic_name(subject) if subject else None
    stamped = paper.field_source == _OPENALEX_SOURCE or any(
        row.field_source == _OPENALEX_SOURCE for row in corpus_rows
    )
    return subject, stamped, mapped


def _restore_decision(paper, corpus_rows, new_value: str) -> str:
    """Why a medicine->X history row is or is not put back.

    An openalex stamp is trusted only when the stored subject is an exact
    topic name. Otherwise the stamp came from a guess and the restore proceeds.
    """
    if paper is None:
        return "no_paper"
    if paper.field_override or any(row.field_override for row in corpus_rows):
        return "field_override"
    _subject, stamped, mapped = _subject_and_stamp(paper, corpus_rows)
    if stamped and mapped:
        return "trusted_topic"
    if paper.field != new_value:
        return "current_field_differs"
    if stamped:
        return "unreliable_stamp"
    return "would_restore"


def diagnose_restore(session=None) -> int:
    """Print why 14 Dec medicine reclassify rows would not be restored. Writes nothing."""
    own_session = session is None
    if own_session:
        settings = get_settings()
        engine = make_engine(settings.database_url)
        init_db(engine)
        session = make_session_factory(engine)()
    buckets: dict[str, list[str]] = {}
    hours: Counter[str] = Counter()
    pass1 = 0
    corpus_counts: Counter[str] = Counter()
    corpus_samples: dict[str, list[str]] = {}
    try:
        for paper_id, when, old_value, new_value in _day_reclassify_rows(session):
            if old_value != "medicine" or new_value not in _KEYWORD_TARGETS:
                continue
            hour = when.strftime("%H") if when is not None else "??"
            hours[hour] += 1
            if when is not None and _PR35_START <= when < _PR35_END:
                pass1 += 1
            paper = session.get(Paper, paper_id) if paper_id else None
            corpus_rows = _corpus_for_paper(session, paper_id) if paper_id else []
            reason = "no_paper" if paper is None else _restore_decision(paper, corpus_rows, new_value)
            subject, _stamped, mapped = ("", False, None)
            doi = ""
            current = ""
            if paper is not None:
                subject, _stamped, mapped = _subject_and_stamp(paper, corpus_rows)
                doi = norm_doi(paper.doi or "")
                current = paper.field or ""
            detail = doi or (paper_id or "")
            if reason == "trusted_topic":
                detail = f"{detail} subject={subject!s} lookup={mapped or '-'} current={current}"
            elif reason == "unreliable_stamp":
                detail = f"{detail} subject={subject!s} lookup=- current={current}"
            elif reason == "current_field_differs":
                detail = f"{detail} history={new_value} current={current}"
            buckets.setdefault(reason, []).append(detail)
        _collect_corpus_buckets(session, corpus_counts, corpus_samples)
    finally:
        if own_session:
            session.close()
    total = sum(len(items) for items in buckets.values())
    print(f"medicine reclassify rows on 2026-12-14 UTC: {total}", flush=True)
    print(f"pass1 window 05:40-06:20 UTC: {pass1}", flush=True)
    print(f"later on 2026-12-14 UTC: {total - pass1}", flush=True)
    if hours:
        print("by hour UTC:", flush=True)
        for hour, count in sorted(hours.items()):
            print(f"  {hour} {count}", flush=True)
    for reason in (
        "would_restore",
        "unreliable_stamp",
        "trusted_topic",
        "current_field_differs",
        "no_paper",
        "field_override",
    ):
        items = buckets.get(reason, [])
        print(f"{reason} {len(items)}", flush=True)
        for sample in items[:3]:
            print(f"  {sample}", flush=True)
    print("corpus rows:", flush=True)
    print(
        "signals: no original-field column; updated_at is not written by reclassify; "
        "field_source is openalex, needs_topic, or empty; subject is a topic title or a preprint category.",
        flush=True,
    )
    for key in (
        "topic_id_corrects",
        "topic_id_aligned",
        "exact_subject_corrects",
        "exact_subject_aligned",
        "intake_recover",
        "needs_fetch",
    ):
        print(f"{key} {corpus_counts[key]}", flush=True)
        for sample in corpus_samples.get(key, []):
            print(f"  {sample}", flush=True)
    return 0


def _collect_corpus_buckets(session, counts: Counter, samples: dict[str, list[str]]) -> None:
    """Read-only. How corpus rows would be corrected without a network call."""
    from publicpapers.topics import field_for_topic_name

    for batch in _each_batch(session, CorpusPaper):
        for row in batch:
            if not row.doi or row.field_override:
                continue
            doi = norm_doi(row.doi or "")
            mapped = _field_from_topic_id(row.topic_field_id)
            if mapped:
                key = "topic_id_corrects" if mapped != (row.field or "") else "topic_id_aligned"
            else:
                named = field_for_topic_name(row.subject) if row.subject else None
                if named:
                    key = "exact_subject_corrects" if named != (row.field or "") else "exact_subject_aligned"
                elif (row.field or "") in _KEYWORD_FIELDS:
                    recovered = _intake_field(row)
                    if recovered and recovered != (row.field or ""):
                        key = "intake_recover"
                    else:
                        key = "needs_fetch"
                else:
                    continue
            counts[key] += 1
            bucket = samples.setdefault(key, [])
            if doi and len(bucket) < 3:
                bucket.append(doi)


def _revert_pr35_medicine_moves(session, moves, decided: set[str] | None = None) -> int:
    """Restore medicine when the last 14 Dec reclassify move was medicine to a keyword field.

    The 40-minute window missed later passes that same morning. An openalex
    stamp is kept only when the stored subject is an exact topic name. A stamp
    with no known topic is ignored and the field goes back to medicine when it
    is still that keyword field. A move this pass already made from a fetched
    work is left alone, and so is any row that now stores a topic id. Chemistry
    and other non-keyword fields are not restored, or the same DOI is moved and
    put back on every pass.
    """
    decided = decided or set()
    latest: dict[str, tuple[datetime, str, str]] = {}
    for paper_id, when, old_value, new_value in _day_reclassify_rows(session):
        if not paper_id or when is None:
            continue
        previous = latest.get(paper_id)
        if previous is None or previous[0] <= when:
            latest[paper_id] = (when, old_value, new_value)
    changed = 0
    for paper_id, (_when, old_value, new_value) in latest.items():
        if old_value != "medicine" or not new_value or new_value == "medicine":
            continue
        if paper_id in decided:
            continue
        paper = session.get(Paper, paper_id)
        corpus_rows = _corpus_for_paper(session, paper_id)
        if paper is not None and paper.topic_field_id:
            continue
        if any(getattr(row, "topic_field_id", None) for row in corpus_rows):
            continue
        if _restore_decision(paper, corpus_rows, new_value) not in {"would_restore", "unreliable_stamp"}:
            continue
        old = paper.field or ""
        paper.field = "medicine"
        paper.field_source = None
        note_reclassified_field(session, paper, old, "medicine")
        _remember(moves, norm_doi(paper.doi or ""), old, "medicine")
        for corpus in corpus_rows:
            if corpus.field_override:
                continue
            if corpus.field == old or corpus.field_source == _OPENALEX_SOURCE:
                if corpus.field == old:
                    corpus.field = "medicine"
                corpus.field_source = None
        changed += 1
    return changed


def confirm_empty_command(*, dry_run: bool = False) -> int:
    """Confirm papers whose countable live items are gone. Safe to repeat."""
    from publicpapers.service import confirm_papers_without_live_items, utcnow

    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine, corpus_indexes=False)
    session = make_session_factory(engine)()
    try:
        result = confirm_papers_without_live_items(session, dry_run=dry_run, now=utcnow())
        if dry_run:
            session.rollback()
        else:
            session.commit()
    finally:
        session.close()
    mode = "dry-run" if dry_run else "wrote"
    print(f"confirm-empty {mode} matched={result['matched']}", flush=True)
    for paper_id in result["paper_ids"]:
        print(paper_id, flush=True)
    return 0


def repair_jats_metadata_command(
    *,
    doi: str = "",
    pmcid: str = "",
    limit: int = 200,
    dry_run: bool = False,
) -> int:
    """Re-extract damaged JATS metadata. Safe to run more than once."""
    from publicpapers.intake.repair import repair_jats_metadata
    from publicpapers.storage import build_storage

    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine, corpus_indexes=False)
    session = make_session_factory(engine)()
    storage = build_storage(settings.storage_backend, settings.storage_dir, settings.gcs_bucket)
    try:
        reports = repair_jats_metadata(
            session,
            storage,
            doi=doi.strip() or None,
            pmcid=pmcid.strip() or None,
            limit=limit,
            dry_run=dry_run,
        )
        if dry_run:
            session.rollback()
        else:
            session.commit()
    finally:
        session.close()
    changed = [row for row in reports if row.get("changed")]
    for row in changed:
        print(
            f"{row.get('pmcid') or row.get('doi') or row.get('paper_id')} "
            f"fields={','.join(row.get('fields') or [])}",
            flush=True,
        )
    return 0


def _paper_for_license_command(session, *, paper_id: str, doi: str, pmcid: str) -> Paper | None:
    if paper_id.strip():
        return session.get(Paper, paper_id.strip())
    if doi.strip():
        return session.scalar(select(Paper).where(Paper.doi == doi.strip()))
    if pmcid.strip():
        return session.scalar(select(Paper).where(Paper.pmcid == pmcid.strip().upper()))
    return None


def license_override_command(
    *,
    paper_id: str = "",
    doi: str = "",
    pmcid: str = "",
    allow: bool = False,
    deny: bool = False,
    clear: bool = False,
    note: str = "",
    reviewed_by: str = "",
    session=None,
) -> int:
    """Set or clear the admin full-text override. Does not print secrets."""
    from publicpapers.models import PaperLicenseOverride

    chosen = sum(1 for flag in (allow, deny, clear) if flag)
    if chosen != 1:
        print("Pass exactly one of --allow, --deny, or --clear.", flush=True)
        return 2
    if not (paper_id.strip() or doi.strip() or pmcid.strip()):
        print("Pass --paper-id, --doi, or --pmcid.", flush=True)
        return 2
    own_session = session is None
    engine = None
    if own_session:
        settings = get_settings()
        engine = make_engine(settings.database_url)
        init_db(engine, corpus_indexes=False)
        session = make_session_factory(engine)()
    try:
        paper = _paper_for_license_command(session, paper_id=paper_id, doi=doi, pmcid=pmcid)
        if paper is None:
            print("No paper matched that identifier.", flush=True)
            return 1
        existing = session.get(PaperLicenseOverride, paper.id)
        if clear:
            if existing is not None:
                session.delete(existing)
                session.commit()
            print(f"cleared paper_id={paper.id}", flush=True)
            return 0
        now = datetime.now(timezone.utc)
        allowed = bool(allow)
        if existing is None:
            session.add(
                PaperLicenseOverride(
                    paper_id=paper.id,
                    allowed=allowed,
                    note=(note or "").strip(),
                    reviewed_by=(reviewed_by or "").strip(),
                    reviewed_at=now,
                )
            )
        else:
            existing.allowed = allowed
            existing.note = (note or "").strip()
            existing.reviewed_by = (reviewed_by or "").strip()
            existing.reviewed_at = now
        session.commit()
        print(
            f"{'allowed' if allowed else 'denied'} paper_id={paper.id}",
            flush=True,
        )
        return 0
    finally:
        if own_session:
            session.close()
            if engine is not None:
                engine.dispose()


def license_hidden_report_rows(session) -> list[dict]:
    """Confirmed public papers whose stored snapshot the gate would hide."""
    from publicpapers.corpus.license import paper_license_records, paper_may_show_full_text
    from publicpapers.service import _public_confirmed_paper_filter

    rows = []
    papers = session.scalars(
        select(Paper)
        .where(
            *_public_confirmed_paper_filter(),
            Paper.storage_key != "",
        )
        .order_by(Paper.confirmed_at.desc(), Paper.id)
    ).all()
    for paper in papers:
        if paper_may_show_full_text(session, paper):
            continue
        records = paper_license_records(session, paper)
        rows.append(
            {
                "paper_id": paper.id,
                "doi": paper.doi,
                "pmcid": paper.pmcid,
                "title": paper.title,
                "intake_license": records["intake_license"],
                "corpus_license": records["corpus_license"],
                "corpus_license_code": records["corpus_license_code"],
            }
        )
    return rows


def license_hidden_report_command(*, as_json: bool = False, session=None) -> int:
    """Read-only report. Writes nothing."""
    import json

    own_session = session is None
    engine = None
    if own_session:
        settings = get_settings()
        engine = make_engine(settings.database_url)
        init_db(engine, corpus_indexes=False)
        session = make_session_factory(engine)()
    try:
        rows = license_hidden_report_rows(session)
        if as_json:
            print(json.dumps({"count": len(rows), "papers": rows}, indent=2), flush=True)
            return 0
        print(f"hidden_confirmed_snapshots {len(rows)}", flush=True)
        for row in rows:
            print(
                " ".join(
                    [
                        f"paper_id={row['paper_id']}",
                        f"doi={row['doi'] or ''}",
                        f"pmcid={row['pmcid'] or ''}",
                        f"intake_license={row['intake_license'] or ''}",
                        f"corpus_license={row['corpus_license'] or ''}",
                        f"corpus_license_code={row['corpus_license_code'] or ''}",
                    ]
                ),
                flush=True,
            )
        return 0
    finally:
        if own_session:
            session.close()
            if engine is not None:
                engine.dispose()

