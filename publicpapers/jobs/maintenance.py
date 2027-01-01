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
DEFAULT_BUDGET_SECONDS = 90
# Skip the consensus-time pass when consensus itself has already used this long.
CONSENSUS_SKIP_AFTER_SECONDS = 420
STATEMENT_TIMEOUT = "30s"
LOCK_TIMEOUT = "5s"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def budget_seconds(settings=None) -> int:
    """Return the configured maintenance wall-clock budget, default 90."""
    raw = DEFAULT_BUDGET_SECONDS
    if settings is not None:
        raw = int(getattr(settings, "maintenance_budget_seconds", DEFAULT_BUDGET_SECONDS) or DEFAULT_BUDGET_SECONDS)
    return max(0, raw)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run bounded data repair")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="Credit backfill, question cleanup, and code-link cleanup")
    run.add_argument(
        "--budget",
        type=int,
        default=None,
        help="Seconds before this run stops. Default is PUBLICPAPERS_MAINTENANCE_BUDGET_SECONDS or 90.",
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine, corpus_indexes=False)
    factory = make_session_factory(engine)
    budget = budget_seconds(settings) if args.budget is None else max(0, int(args.budget))
    result = run_maintenance(engine, factory, budget_seconds=budget)
    print(
        "maintenance "
        f"skipped={int(result['skipped'])} "
        f"stopped={int(result.get('stopped', False))} "
        f"credits={result['credits']} "
        f"questions={result['questions']} "
        f"code_bad={result['code_bad']} "
        f"code_data={result['code_data']} "
        f"elapsed={result['elapsed']:.2f}",
        flush=True,
    )
    return 0


def _budget_hit(deadline: float) -> bool:
    return time.perf_counter() >= deadline


def run_maintenance(engine, factory, *, budget_seconds: int = DEFAULT_BUDGET_SECONDS) -> dict:
    """Run repair under one advisory lock. A second caller skips.

    Work stops between batches when ``budget_seconds`` of wall clock have
    passed. Watermarks are committed after every batch so the next run resumes.
    """
    started = time.perf_counter()
    hold = None
    locked = False
    empty = {
        "skipped": True,
        "stopped": False,
        "credits": 0,
        "questions": 0,
        "code_bad": 0,
        "code_data": 0,
        "elapsed": 0.0,
    }
    try:
        if engine.dialect.name == "postgresql":
            hold = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
            locked = _try_lock(hold)
        else:
            locked = True
        if not locked:
            log.info("maintenance skipped: lock held")
            empty["elapsed"] = time.perf_counter() - started
            return empty
        deadline = started + max(0, int(budget_seconds))
        credits, credits_done = _run_credits(factory, deadline)
        questions, questions_done = (0, False)
        code_bad, code_data, code_done = 0, 0, False
        if credits_done and not _budget_hit(deadline):
            questions, questions_done = _run_questions(factory, deadline)
        if credits_done and questions_done and not _budget_hit(deadline):
            code_bad, code_data, code_done = _run_code(factory, deadline)
        stopped = not (credits_done and questions_done and code_done)
        elapsed = time.perf_counter() - started
        if stopped:
            log.info(
                "maintenance budget exhausted credits=%s questions=%s code_bad=%s elapsed=%.2f",
                credits,
                questions,
                code_bad,
                elapsed,
            )
        log.info(
            "maintenance done credits=%s questions=%s code_bad=%s code_data=%s stopped=%s elapsed=%.2f",
            credits,
            questions,
            code_bad,
            code_data,
            stopped,
            elapsed,
        )
        return {
            "skipped": False,
            "stopped": stopped,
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


def run_maintenance_task(engine, factory, task: str, *, budget_seconds: int) -> dict:
    """Run one maintenance task under the same single-run advisory lock."""
    started = time.perf_counter()
    hold = None
    locked = False
    result = {
        "skipped": True,
        "stopped": False,
        "credits": 0,
        "questions": 0,
        "code_bad": 0,
        "code_data": 0,
        "elapsed": 0.0,
        "done": False,
    }
    try:
        if engine.dialect.name == "postgresql":
            hold = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
            locked = _try_lock(hold)
        else:
            locked = True
        if not locked:
            log.info("maintenance skipped: lock held")
            result["elapsed"] = time.perf_counter() - started
            return result
        deadline = started + max(0, int(budget_seconds))
        if task == "credits":
            credits, done = _run_credits(factory, deadline)
            result["credits"] = credits
            result["done"] = done
            result["stopped"] = not done
        elif task == "questions":
            questions, done = _run_questions(factory, deadline)
            result["questions"] = questions
            result["done"] = done
            result["stopped"] = not done
        elif task == "code":
            code_bad, code_data, done = _run_code(factory, deadline)
            result["code_bad"] = code_bad
            result["code_data"] = code_data
            result["done"] = done
            result["stopped"] = not done
        else:
            raise ValueError("unknown maintenance task")
        result["skipped"] = False
        result["elapsed"] = time.perf_counter() - started
        return result
    finally:
        if locked and hold is not None:
            _unlock(hold)
        if hold is not None:
            hold.close()


def _run_credits(factory, deadline: float) -> tuple[int, bool]:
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
    while True:
        if _budget_hit(deadline):
            return added, False
        with factory() as session:
            _prepare(session)
            session.info["ledger_lock"] = "try"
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
                return added, True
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
                return added, True


def _open_ids(session: Session, kind: str, after_id: str | None, limit: int) -> list[str]:
    query = select(Item.id).where(Item.kind == kind, Item.retired_at.is_(None))
    if after_id:
        query = query.where(Item.id > after_id)
    return list(session.scalars(query.order_by(Item.id).limit(limit)))


def _run_questions(factory, deadline: float) -> tuple[int, bool]:
    from publicpapers.discovery import retire_reference_question_items

    retired = 0
    with factory() as session:
        row = session.get(JobWatermark, QUESTION_WATERMARK)
        _mode, after_id = _parse_cursor(row.cursor if row is not None else None)
        finished_mark = utcnow()
        hold_mark = as_utc(row.completed_at) if row is not None else _EPOCH
        session.commit()
    while True:
        if _budget_hit(deadline):
            return retired, False
        with factory() as session:
            _prepare(session)
            batch_ids = _open_ids(session, "question_extraction", after_id, QUESTION_BATCH)
            if not batch_ids:
                _save_watermark(session, QUESTION_WATERMARK, finished_mark, None)
                session.commit()
                return retired, True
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
                return retired, True


def _run_code(factory, deadline: float) -> tuple[int, int, bool]:
    from publicpapers.checks.code_links import retire_unusable_code_units

    bad = 0
    data = 0
    with factory() as session:
        row = session.get(JobWatermark, CODE_WATERMARK)
        _mode, after_id = _parse_cursor(row.cursor if row is not None else None)
        finished_mark = utcnow()
        hold_mark = as_utc(row.completed_at) if row is not None else _EPOCH
        session.commit()
    while True:
        if _budget_hit(deadline):
            return bad, data, False
        with factory() as session:
            _prepare(session)
            batch_ids = _open_ids(session, "code_consistency", after_id, CODE_BATCH)
            if not batch_ids:
                _save_watermark(session, CODE_WATERMARK, finished_mark, None)
                session.commit()
                return bad, data, True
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
                return bad, data, True


if __name__ == "__main__":
    raise SystemExit(main())
