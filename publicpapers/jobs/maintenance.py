"""Repair credits, open questions, and code units outside the web process.

`python -m publicpapers maintenance run` is safe to repeat. Postgres takes a
session advisory lock so only one run writes at a time. Web startup does not
call this.
"""

from __future__ import annotations

import argparse
import logging
import time
from datetime import datetime, timezone

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from publicpapers.config import get_settings
from publicpapers.db import (
    apply_request_timeouts,
    init_db,
    make_engine,
    make_session_factory,
)
from publicpapers.models import Item, JobWatermark
from publicpapers.service import as_utc, utcnow

log = logging.getLogger("publicpapers.maintenance")

# Session-scoped. Distinct from the per-step transaction locks.
MAINTENANCE_LOCK = 7432100333
CREDIT_WATERMARK = "maint_credits"
QUESTION_WATERMARK = "maint_questions"
CODE_WATERMARK = "maint_code"
CREDIT_BATCH = 200
QUESTION_BATCH = 50
CODE_BATCH = 50
DEFAULT_BUDGET_SECONDS = 180
STATEMENT_TIMEOUT = "30s"
LOCK_TIMEOUT = "5s"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run bounded data repair")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="Credit backfill, question cleanup, and code-link cleanup")
    run.add_argument("--budget", type=int, default=DEFAULT_BUDGET_SECONDS, help="Seconds before this run stops")
    args = parser.parse_args(argv)
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine, corpus_indexes=False)
    factory = make_session_factory(engine)
    result = run_maintenance(engine, factory, budget_seconds=max(1, int(args.budget)))
    print(
        "maintenance "
        f"skipped={int(result['skipped'])} "
        f"credits={result['credits']} "
        f"questions={result['questions']} "
        f"code_bad={result['code_bad']} "
        f"code_data={result['code_data']} "
        f"elapsed={result['elapsed']:.2f}",
        flush=True,
    )
    return 0


def run_maintenance(engine, factory, *, budget_seconds: int = DEFAULT_BUDGET_SECONDS) -> dict:
    """Run repair under one advisory lock. A second caller skips."""
    started = time.perf_counter()
    hold = None
    locked = False
    try:
        if engine.dialect.name == "postgresql":
            hold = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
            locked = _try_lock(hold)
        else:
            locked = True
        if not locked:
            log.info("maintenance skipped: lock held")
            return {
                "skipped": True,
                "credits": 0,
                "questions": 0,
                "code_bad": 0,
                "code_data": 0,
                "elapsed": time.perf_counter() - started,
            }
        deadline = started + budget_seconds
        credits = _run_credits(factory, deadline)
        questions = _run_questions(factory, deadline)
        code_bad, code_data = _run_code(factory, deadline)
        elapsed = time.perf_counter() - started
        log.info(
            "maintenance done credits=%s questions=%s code_bad=%s code_data=%s elapsed=%.2f",
            credits,
            questions,
            code_bad,
            code_data,
            elapsed,
        )
        return {
            "skipped": False,
            "credits": credits,
            "questions": questions,
            "code_bad": code_bad,
            "code_data": code_data,
            "elapsed": elapsed,
        }
    finally:
        if locked and hold is not None:
            _unlock(hold)
        if hold is not None:
            hold.close()


def _try_lock(conn) -> bool:
    if conn.dialect.name != "postgresql":
        return True
    return bool(conn.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": MAINTENANCE_LOCK}).scalar())


def _unlock(conn) -> None:
    if conn.dialect.name != "postgresql":
        return
    conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": MAINTENANCE_LOCK})


def _prepare(session: Session) -> None:
    apply_request_timeouts(session, lock=LOCK_TIMEOUT, statement=STATEMENT_TIMEOUT)


def _parse_cursor(raw: str | None) -> tuple[str | None, str | None]:
    if not raw:
        return None, None
    if "|" not in raw:
        return "full", raw
    mode, item_id = raw.split("|", 1)
    return mode or "full", item_id or None


def _format_cursor(mode: str, item_id: str | None) -> str | None:
    if not item_id:
        return None
    return f"{mode}|{item_id}"


def _save_watermark(session: Session, name: str, mark, cursor: str | None) -> None:
    row = session.get(JobWatermark, name)
    if row is None:
        session.add(JobWatermark(name=name, completed_at=mark, cursor=cursor))
    else:
        row.completed_at = mark
        row.cursor = cursor


def _run_credits(factory, deadline: float) -> int:
    from publicpapers.ledger import backfill_confirmed_checks

    added = 0
    with factory() as session:
        row = session.get(JobWatermark, CREDIT_WATERMARK)
        mode, after_id = _parse_cursor(row.cursor if row is not None else None)
        if mode is None:
            mode = "inc" if row is not None else "full"
        since = as_utc(row.completed_at) if row is not None and mode == "inc" else None
        finished_mark = utcnow()
        hold_mark = as_utc(row.completed_at) if row is not None else _EPOCH
        session.commit()
    while time.perf_counter() < deadline:
        with factory() as session:
            _prepare(session)
            query = select(Item.id).where(
                Item.confirmed_at.is_not(None),
                Item.is_hidden_test.is_(False),
                Item.confirmed_label.is_not(None),
            )
            if since is not None:
                query = query.where(Item.confirmed_at >= since)
            if after_id:
                query = query.where(Item.id > after_id)
            batch_ids = list(session.scalars(query.order_by(Item.id).limit(CREDIT_BATCH)))
            if not batch_ids:
                _save_watermark(session, CREDIT_WATERMARK, finished_mark, None)
                session.commit()
                break
            added += backfill_confirmed_checks(
                session, since=since, limit=CREDIT_BATCH, after_id=after_id
            )
            after_id = batch_ids[-1]
            finished = len(batch_ids) < CREDIT_BATCH
            if finished:
                _save_watermark(session, CREDIT_WATERMARK, finished_mark, None)
            else:
                _save_watermark(session, CREDIT_WATERMARK, hold_mark, _format_cursor(mode, after_id))
            session.commit()
            if finished:
                break
    return added


def _open_ids(session: Session, kind: str, after_id: str | None, limit: int) -> list[str]:
    query = select(Item.id).where(Item.kind == kind, Item.retired_at.is_(None))
    if after_id:
        query = query.where(Item.id > after_id)
    return list(session.scalars(query.order_by(Item.id).limit(limit)))


def _run_questions(factory, deadline: float) -> int:
    from publicpapers.discovery import retire_reference_question_items

    retired = 0
    with factory() as session:
        row = session.get(JobWatermark, QUESTION_WATERMARK)
        _mode, after_id = _parse_cursor(row.cursor if row is not None else None)
        finished_mark = utcnow()
        hold_mark = as_utc(row.completed_at) if row is not None else _EPOCH
        session.commit()
    while time.perf_counter() < deadline:
        with factory() as session:
            _prepare(session)
            batch_ids = _open_ids(session, "question_extraction", after_id, QUESTION_BATCH)
            if not batch_ids:
                _save_watermark(session, QUESTION_WATERMARK, finished_mark, None)
                session.commit()
                break
            retired += retire_reference_question_items(
                session, limit=QUESTION_BATCH, after_id=after_id
            )
            after_id = batch_ids[-1]
            finished = len(batch_ids) < QUESTION_BATCH
            if finished:
                _save_watermark(session, QUESTION_WATERMARK, finished_mark, None)
            else:
                _save_watermark(session, QUESTION_WATERMARK, hold_mark, _format_cursor("full", after_id))
            session.commit()
            if finished:
                break
    return retired


def _run_code(factory, deadline: float) -> tuple[int, int]:
    from publicpapers.checks.code_links import retire_unusable_code_units

    bad = 0
    data = 0
    with factory() as session:
        row = session.get(JobWatermark, CODE_WATERMARK)
        _mode, after_id = _parse_cursor(row.cursor if row is not None else None)
        finished_mark = utcnow()
        hold_mark = as_utc(row.completed_at) if row is not None else _EPOCH
        session.commit()
    while time.perf_counter() < deadline:
        with factory() as session:
            _prepare(session)
            batch_ids = _open_ids(session, "code_consistency", after_id, CODE_BATCH)
            if not batch_ids:
                _save_watermark(session, CODE_WATERMARK, finished_mark, None)
                session.commit()
                break
            step_bad, step_data = retire_unusable_code_units(
                session, limit=CODE_BATCH, after_id=after_id
            )
            bad += step_bad
            data += step_data
            after_id = batch_ids[-1]
            finished = len(batch_ids) < CODE_BATCH
            if finished:
                _save_watermark(session, CODE_WATERMARK, finished_mark, None)
            else:
                _save_watermark(session, CODE_WATERMARK, hold_mark, _format_cursor("full", after_id))
            session.commit()
            if finished:
                break
    return bad, data


if __name__ == "__main__":
    raise SystemExit(main())
