"""Recompute confirmed labels. Incremental unless --full is passed.

Schema setup skips corpus indexes so a corpus backfill is not locked.
Question supply may read stored corpus abstracts and stored XML. It does not
fetch a new URL. Open metadata suggestions are resolved here.

Confirmation work runs first. Housekeeping phases keep their own watermarks
and stop between batches when the job budget is spent. A budget stop still
exits 0 so the next hourly run can resume.
"""

from __future__ import annotations

import argparse
import json
import logging
import time
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from publicpapers.config import Settings, get_settings
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.models import Item, JobWatermark, MetadataSuggestion, MetadataVote, Paper, Submission
from publicpapers.service import (
    backfill_normalized_fingerprints,
    demote_confirmed_below_threshold,
    ensure_hidden_tests,
    mixed_label_unconfirmed_paper_ids,
    paper_ids_for_item_ids,
    recompute_papers,
)
from publicpapers.storage import Storage, build_storage
from publicpapers.suggestions import resolve_open_suggestions

log = logging.getLogger("publicpapers.consensus")

WATERMARK = "consensus"
FINGERPRINT_WATERMARK = "cons_fp"
MIXED_WATERMARK = "cons_mixed"
DEMOTE_WATERMARK = "cons_demote"
DEMOTE_SWEEP_WATERMARK = "cons_dsweep"
_DEMOTE_SWEEP_SECONDS = 24 * 3600
_PAPER_CHUNK = 25
_LOG_EVERY = 1000
_DEFAULT_BUDGET_SECONDS = 480
_QUALITY_BATCH = 20
_QUALITY_PRECHECK_SECONDS = 240
_QUALITY_WATERMARK = "cons_quality"
_RETRY_WATERMARK = "cons_retry"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_BATCH_LOCK_TIMEOUT = "3s"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Recompute item consensus")
    parser.add_argument(
        "--full",
        action="store_true",
        help="Recompute every public item. The default is items touched since the last success.",
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    started = time.perf_counter()
    log.info("consensus start full=%s", args.full)
    engine = make_engine(settings.database_url)
    log.info("consensus phase=schema")
    # Corpus sample indexes are created by the corpus job, not here. CREATE INDEX
    # on corpus_papers locks that table while the backfill is writing it.
    init_db(engine, corpus_indexes=False)
    # The paper_id lookup index is partial. Postgres builds it concurrently so
    # a corpus backfill can keep writing. Other corpus indexes stay with the
    # corpus job.
    from publicpapers.db import ensure_corpus_paper_id_index

    ensure_corpus_paper_id_index(engine)
    log.info("consensus phase=schema done elapsed=%.2f", time.perf_counter() - started)
    factory = make_session_factory(engine)
    storage = build_storage(settings.storage_backend, settings.storage_dir, settings.gcs_bucket)
    try:
        with factory() as session:
            result = run_consensus(session, storage, settings, full=args.full, started=started)
    except Exception as exc:
        log.warning("consensus failed: %s", type(exc).__name__)
        return 0
    log.info(
        "consensus done items=%s papers=%s suggestions=%s full=%s stopped=%s elapsed=%.2f",
        result["items"],
        result["papers"],
        result["suggestions"],
        result["full"],
        result.get("stopped", False),
        result["elapsed"],
    )
    return 0


def job_budget_seconds(settings: Settings | None = None) -> int:
    raw = _DEFAULT_BUDGET_SECONDS
    if settings is not None:
        raw = int(getattr(settings, "consensus_budget_seconds", _DEFAULT_BUDGET_SECONDS) or _DEFAULT_BUDGET_SECONDS)
    return max(0, raw)


def _budget_hit(deadline: float) -> bool:
    return time.perf_counter() >= deadline


def run_consensus(
    session: Session,
    storage: Storage,
    settings: Settings,
    *,
    full: bool = False,
    started: float | None = None,
    budget_seconds: int | None = None,
) -> dict:
    """Recompute dirty papers, then open metadata suggestions. Commits in chunks.

    A missing watermark runs a full pass once and stores the clock captured
    at the start, so touches that arrive during the run are picked up next time.
    Progress is committed per batch. A budget stop leaves a cursor so the next
    run continues, and the process still returns success.
    """
    from publicpapers.service import as_utc, utcnow

    clock = started if started is not None else time.perf_counter()
    budget = job_budget_seconds(settings) if budget_seconds is None else max(0, int(budget_seconds))
    deadline = clock + budget
    stopped = False
    mark = utcnow()
    session.info["ledger_lock"] = "try"
    log.info("consensus phase=hidden_tests")
    try:
        from publicpapers.db import is_lock_timeout, set_lock_timeout
        from publicpapers.service import retire_burned_public_hidden_tests

        set_lock_timeout(session, _BATCH_LOCK_TIMEOUT)
        ensure_hidden_tests(session, storage, settings)
        retire_burned_public_hidden_tests(session)
        session.commit()
    except Exception as exc:
        from publicpapers.db import is_lock_timeout

        session.rollback()
        session.info["ledger_lock"] = "try"
        if not is_lock_timeout(exc):
            log.warning("consensus phase=hidden_tests skipped: %s", type(exc).__name__)
        else:
            log.warning("consensus phase=hidden_tests skipped: lock timeout")
        stopped = True
    log.info("consensus phase=hidden_tests done elapsed=%.2f", time.perf_counter() - clock)

    # Refresh agreement before any recompute or demotion pass. Reserve the rest
    # of the budget for confirmation work; unrefreshed old statistics are
    # ignored by the agreement version guard.
    try:
        remaining_for_quality = max(0.0, deadline - time.perf_counter())
        quality_deadline = min(
            deadline,
            time.perf_counter() + min(_QUALITY_PRECHECK_SECONDS, remaining_for_quality / 2.0),
        )
        stopped = _run_quality(session, settings, quality_deadline, clock) or stopped
    except Exception as exc:
        session.rollback()
        session.info["ledger_lock"] = "try"
        log.warning("quality refresh skipped: %s", type(exc).__name__)

    resume = _recompute_resume(session)
    if resume is not None:
        ran_full = bool(resume["full"])
        since = None if resume["since"] is None else as_utc(_parse_stamp(resume["since"]))
        mark = as_utc(_parse_stamp(resume["mark"]))
        after_id = resume.get("after") or ""
        log.info("consensus phase=select resume after=%s since=%s", after_id or "-", "full" if since is None else since.isoformat())
    else:
        watermark = None if full else _watermark(session)
        ran_full = full or watermark is None
        since = None if ran_full else watermark
        after_id = ""
        if watermark is None and not full:
            log.info("consensus phase=select no watermark, full recompute")
        log.info(
            "consensus phase=select since=%s",
            "full" if ran_full else watermark.isoformat(),
        )
    paper_ids = consensus_paper_ids(session, None if ran_full else since)
    if after_id:
        paper_ids = [paper_id for paper_id in paper_ids if paper_id > after_id]
    retry_ids = _load_retry_papers(session)
    if retry_ids:
        known = set(paper_ids)
        paper_ids = [paper_id for paper_id in retry_ids if paper_id not in known] + paper_ids
        log.info("consensus phase=select retry=%s", len(retry_ids))
    session.commit()
    log.info(
        "consensus phase=select papers=%s elapsed=%.2f",
        len(paper_ids),
        time.perf_counter() - clock,
    )

    log.info("consensus phase=recompute start papers=%s", len(paper_ids))
    items = 0
    next_log = _LOG_EVERY
    hold_mark = _hold_mark(session, WATERMARK)
    recompute_finished = True
    last_ok = after_id
    busy: list[str] = []
    from publicpapers.db import is_lock_timeout, set_lock_timeout

    def _lock_ready_chunk(chunk: list[str]) -> tuple[list[str], list[str]]:
        """Lock papers and items in one SKIP LOCKED pass. Busy rows stay unlocked."""
        ready, busy = _lock_ready_papers(session, chunk)
        for paper_id in busy:
            log.warning("consensus phase=recompute skipped paper=%s: locked", paper_id)
        return ready, busy

    def _flush_ready(ready: list[str]) -> None:
        nonlocal items, last_ok, next_log
        if not ready:
            return
        counted = recompute_papers(session, storage, settings, ready, mark)
        items += counted
        last_ok = ready[-1]
        if not walk_stopped:
            _save_job(
                session,
                WATERMARK,
                hold_mark,
                _dump_resume(since=since, mark=mark, after=last_ok, full=ran_full),
            )
        session.commit()
        session.expire_all()
        session.info["ledger_lock"] = "try"
        if items >= next_log:
            log.info(
                "consensus phase=recompute processed=%s elapsed=%.2f",
                items,
                time.perf_counter() - clock,
            )
            while next_log <= items:
                next_log += _LOG_EVERY

    def _walk(ids: list[str]) -> tuple[list[str], bool]:
        leftover: list[str] = []
        unfinished = False
        for offset in range(0, len(ids), _PAPER_CHUNK):
            if _budget_hit(deadline):
                leftover.extend(ids[offset:])
                unfinished = True
                log.info(
                    "consensus budget exhausted phase=recompute processed=%s elapsed=%.2f",
                    items,
                    time.perf_counter() - clock,
                )
                return leftover, unfinished
            chunk = ids[offset : offset + _PAPER_CHUNK]
            try:
                set_lock_timeout(session, _BATCH_LOCK_TIMEOUT)
                ready, busy_chunk = _lock_ready_chunk(chunk)
                leftover.extend(busy_chunk)
                _flush_ready(ready)
            except Exception as exc:
                session.rollback()
                session.info["ledger_lock"] = "try"
                leftover.extend(chunk)
                if is_lock_timeout(exc):
                    log.warning("consensus phase=recompute skipped batch: lock timeout")
                else:
                    log.warning("consensus phase=recompute batch failed: %s", type(exc).__name__)
        return leftover, unfinished

    walk_stopped = False
    try:
        busy, unfinished = _walk(paper_ids)
        if unfinished:
            walk_stopped = True
            recompute_finished = False
            stopped = True
        elif busy and not _budget_hit(deadline):
            busy, retry_unfinished = _walk(busy)
            if retry_unfinished:
                walk_stopped = True
                recompute_finished = False
                stopped = True
        elif busy:
            walk_stopped = True
            recompute_finished = False
            stopped = True
    except Exception as exc:
        session.rollback()
        session.info["ledger_lock"] = "try"
        log.warning("consensus phase=recompute failed: %s", type(exc).__name__)
        recompute_finished = False
        stopped = True
        walk_stopped = True

    if walk_stopped:
        _save_job(
            session,
            WATERMARK,
            hold_mark,
            _dump_resume(since=since, mark=mark, after=last_ok, full=ran_full),
        )
        _save_retry_papers(session, busy, hold_mark)
        session.commit()
        log.info("consensus phase=recompute resume held after=%s retry=%s", last_ok or "-", len(busy))
    else:
        # Busy rows stay on the retry list. They do not hold the time watermark.
        _save_job(session, WATERMARK, mark, None)
        _save_retry_papers(session, busy, mark)
        session.commit()
        if busy:
            log.info("consensus phase=recompute retry held papers=%s", len(busy))
        recompute_finished = True
    if items:
        log.info(
            "consensus phase=recompute processed=%s elapsed=%.2f",
            items,
            time.perf_counter() - clock,
        )

    resolved = 0
    if recompute_finished and not _budget_hit(deadline):
        log.info("consensus phase=suggestions")
        try:
            resolved = resolve_open_suggestions(session, settings)
            session.commit()
        except Exception as exc:
            session.rollback()
            session.info["ledger_lock"] = "try"
            log.warning("consensus phase=suggestions failed: %s", type(exc).__name__)
            resolved = 0
            stopped = True
        log.info(
            "consensus phase=suggestions done resolved=%s elapsed=%.2f",
            resolved,
            time.perf_counter() - clock,
        )
        # Confirmation commits already landed in the recompute chunks. Persist the
        # watermark before housekeeping so a later timeout does not replay
        # the same papers on the next hourly run.
        _save_job(session, WATERMARK, mark, None)
        session.commit()
        log.info("consensus phase=watermark saved elapsed=%.2f", time.perf_counter() - clock)
    elif not recompute_finished:
        log.info("consensus phase=watermark held elapsed=%.2f", time.perf_counter() - clock)
    else:
        stopped = True
        log.info(
            "consensus budget exhausted phase=suggestions elapsed=%.2f",
            time.perf_counter() - clock,
        )

    if recompute_finished and not _budget_hit(deadline):
        try:
            stopped = _run_fingerprints(session, storage, settings, deadline, clock) or stopped
        except Exception as exc:
            session.rollback()
            session.info["ledger_lock"] = "try"
            log.warning("consensus phase=fingerprints failed: %s", type(exc).__name__)
            stopped = True
    elif not stopped and _budget_hit(deadline):
        stopped = True

    if recompute_finished and not _budget_hit(deadline):
        try:
            stopped = _run_mixed_labels(session, storage, settings, deadline, clock) or stopped
        except Exception as exc:
            session.rollback()
            session.info["ledger_lock"] = "try"
            log.warning("consensus phase=mixed_labels failed: %s", type(exc).__name__)
            stopped = True

    if recompute_finished and not _budget_hit(deadline):
        log.info("consensus phase=demote")
        # Confirmed rows with no new touch are not in the incremental watermark.
        # Recheck them so a higher bar, age step, or hidden-test accuracy change
        # returns a public pass or flag to in review without deleting it.
        try:
            stopped = _run_demote(session, storage, settings, deadline, clock) or stopped
        except Exception as exc:
            session.rollback()
            session.info["ledger_lock"] = "try"
            log.warning("consensus phase=demote failed: %s", type(exc).__name__)
            stopped = True
    elif not recompute_finished:
        log.info("consensus phase=demote skipped: recompute unfinished")

    if not _budget_hit(deadline):
        stopped = _run_housekeeping(session, storage, settings, clock, deadline) or stopped
    else:
        stopped = True
        log.info("consensus housekeeping skipped: budget elapsed=%.2f", time.perf_counter() - clock)

    if not _budget_hit(deadline):
        log.info("consensus phase=empty_live_confirm")
        try:
            from publicpapers.service import confirm_papers_without_live_items, utcnow

            swept = confirm_papers_without_live_items(session, dry_run=False, now=utcnow())
            session.commit()
            log.info(
                "consensus phase=empty_live_confirm done matched=%s elapsed=%.2f",
                swept["matched"],
                time.perf_counter() - clock,
            )
        except Exception as exc:
            session.rollback()
            log.warning("consensus phase=empty_live_confirm skipped: %s", type(exc).__name__)

    log.info("consensus phase=maintenance")
    try:
        from publicpapers.jobs.maintenance import (
            CONSENSUS_SKIP_AFTER_SECONDS,
            budget_seconds,
            run_maintenance,
        )

        consensus_elapsed = time.perf_counter() - clock
        remaining = deadline - time.perf_counter()
        if consensus_elapsed > CONSENSUS_SKIP_AFTER_SECONDS or remaining <= 0 or _budget_hit(deadline):
            stopped = stopped or remaining <= 0
            log.info(
                "consensus phase=maintenance skipped: consensus elapsed=%.2f limit=%s",
                consensus_elapsed,
                CONSENSUS_SKIP_AFTER_SECONDS,
            )
        else:
            bind = session.get_bind()
            engine = bind.engine if hasattr(bind, "engine") else bind
            factory = make_session_factory(engine)
            maintained = run_maintenance(
                engine,
                factory,
                budget_seconds=min(budget_seconds(settings), max(0, int(remaining))),
            )
            log.info(
                "consensus phase=maintenance done skipped=%s stopped=%s credits=%s questions=%s elapsed=%.2f",
                maintained["skipped"],
                maintained.get("stopped", False),
                maintained["credits"],
                maintained["questions"],
                time.perf_counter() - clock,
            )
    except Exception as exc:
        log.warning("maintenance skipped: %s", type(exc).__name__)
    citation_limit = int(getattr(settings, "citation_expand_per_consensus", 0) or 0)
    if citation_limit > 0 and not _budget_hit(deadline):
        log.info("consensus phase=citations")
        try:
            from publicpapers.citations import expand_confirmed_seeds
            from publicpapers.corpus.http import PoliteClient

            http = PoliteClient(settings.contact_email, pace=True)
            try:
                citation_result = expand_confirmed_seeds(
                    session,
                    http,
                    contact=settings.contact_email,
                    limit=citation_limit,
                )
            finally:
                http.close()
            log.info(
                "consensus citations expanded=%s queued=%s errors=%s",
                citation_result.get("expanded"),
                citation_result.get("queued"),
                citation_result.get("errors"),
            )
        except Exception as exc:
            session.rollback()
            log.warning("citation expand skipped: %s", type(exc).__name__)
        log.info(
            "consensus phase=citations done elapsed=%.2f",
            time.perf_counter() - clock,
        )
    log.info("consensus phase=assignment_frontier")
    try:
        from publicpapers.frontier import refresh_assignment_frontier_safe

        refreshed = refresh_assignment_frontier_safe(session, settings)
        if refreshed is not None:
            session.commit()
            log.info(
                "consensus phase=assignment_frontier done papers=%s in_progress=%s elapsed=%.2f",
                refreshed["papers"],
                refreshed["in_progress_count"],
                time.perf_counter() - clock,
            )
        else:
            log.info(
                "consensus phase=assignment_frontier kept previous elapsed=%.2f",
                time.perf_counter() - clock,
            )
    except Exception as exc:
        session.rollback()
        log.warning("consensus phase=assignment_frontier skipped: %s", type(exc).__name__)
    elapsed = time.perf_counter() - clock
    if stopped:
        log.info("consensus stopped for budget elapsed=%.2f", elapsed)
    log.info(
        "consensus phase=maintenance done resolved=%s elapsed=%.2f",
        resolved,
        elapsed,
    )
    return {
        "items": items,
        "papers": len(paper_ids),
        "suggestions": resolved,
        "full": ran_full,
        "elapsed": elapsed,
        "stopped": stopped,
        "recompute_finished": recompute_finished,
    }


def consensus_paper_ids(session: Session, since) -> list[str]:
    """Public papers to recompute. ``since`` None means every one.

    Incremental papers are those with a submission touch or a metadata vote
    at or after ``since``. The whole paper is included because a new touch
    can change cluster weights on its other items.
    """
    public_items = (
        select(Item.paper_id)
        .join(Paper, Paper.id == Item.paper_id)
        .where(Item.is_hidden_test.is_(False), Paper.public.is_(True))
        .distinct()
    )
    if since is None:
        return sorted(session.scalars(public_items))
    touched = (
        select(Item.paper_id)
        .join(Paper, Paper.id == Item.paper_id)
        .join(Submission, Submission.item_id == Item.id)
        .where(
            Item.is_hidden_test.is_(False),
            Paper.public.is_(True),
            Submission.touched_at >= since,
        )
    )
    voted = (
        select(MetadataSuggestion.paper_id)
        .join(Paper, Paper.id == MetadataSuggestion.paper_id)
        .join(MetadataVote, MetadataVote.suggestion_id == MetadataSuggestion.id)
        .where(Paper.public.is_(True), MetadataVote.created_at >= since)
    )
    return sorted(session.scalars(touched.union(voted)))


def _run_fingerprints(session, storage, settings, deadline: float, clock: float) -> bool:
    log.info("consensus phase=fingerprints")
    mode, since, after_id, hold_mark, finished_mark = _phase_cursor(session, FINGERPRINT_WATERMARK)
    progress: dict = {}
    rewritten = backfill_normalized_fingerprints(
        session,
        commit_batches=True,
        deadline=deadline,
        since=since if mode == "inc" else None,
        after_id=after_id,
        progress=progress,
    )
    now = finished_mark
    rewritten_papers = paper_ids_for_item_ids(session, rewritten)
    recomputed_fingerprint_items = 0
    stopped = False
    from publicpapers.db import is_lock_timeout, set_lock_timeout

    for paper_id in rewritten_papers:
        if _budget_hit(deadline):
            stopped = True
            break
        try:
            set_lock_timeout(session, _BATCH_LOCK_TIMEOUT)
            if not _try_lock_paper(session, paper_id):
                session.rollback()
                session.info["ledger_lock"] = "try"
                log.warning("consensus phase=fingerprints skipped paper=%s: locked", paper_id)
                stopped = True
                continue
            recomputed_fingerprint_items += recompute_papers(session, storage, settings, [paper_id], now)
            session.commit()
            session.expire_all()
            session.info["ledger_lock"] = "try"
        except Exception as exc:
            session.rollback()
            session.info["ledger_lock"] = "try"
            if not is_lock_timeout(exc):
                log.warning("consensus phase=fingerprints paper=%s failed: %s", paper_id, type(exc).__name__)
                stopped = True
                continue
            log.warning("consensus phase=fingerprints skipped paper=%s: lock timeout", paper_id)
            stopped = True
            continue
    finished = bool(progress.get("finished")) and not stopped
    if finished:
        _save_job(session, FINGERPRINT_WATERMARK, finished_mark, None)
    else:
        stopped = True
        cursor = _format_phase_cursor(mode, progress.get("last_id") or after_id, since)
        _save_job(session, FINGERPRINT_WATERMARK, hold_mark, cursor)
    session.commit()
    log.info(
        "consensus phase=fingerprints done items=%s papers=%s recomputed=%s finished=%s elapsed=%.2f",
        len(rewritten),
        len(rewritten_papers),
        recomputed_fingerprint_items,
        finished,
        time.perf_counter() - clock,
    )
    return stopped


def _run_mixed_labels(session, storage, settings, deadline: float, clock: float) -> bool:
    log.info("consensus phase=mixed_labels")
    mode, since, after_id, hold_mark, finished_mark = _phase_cursor(session, MIXED_WATERMARK)
    progress: dict = {}
    mixed_papers = mixed_label_unconfirmed_paper_ids(
        session,
        since=since if mode == "inc" else None,
        after_id=after_id,
        deadline=deadline,
        progress=progress,
    )
    mixed_items = 0
    now = finished_mark
    stopped = False
    from publicpapers.db import is_lock_timeout, set_lock_timeout

    for paper_id in mixed_papers:
        if _budget_hit(deadline):
            stopped = True
            break
        try:
            set_lock_timeout(session, _BATCH_LOCK_TIMEOUT)
            if not _try_lock_paper(session, paper_id):
                session.rollback()
                session.info["ledger_lock"] = "try"
                log.warning("consensus phase=mixed_labels skipped paper=%s: locked", paper_id)
                stopped = True
                continue
            mixed_items += recompute_papers(session, storage, settings, [paper_id], now)
            session.commit()
            session.expire_all()
            session.info["ledger_lock"] = "try"
        except Exception as exc:
            session.rollback()
            session.info["ledger_lock"] = "try"
            if not is_lock_timeout(exc):
                log.warning("consensus phase=mixed_labels paper=%s failed: %s", paper_id, type(exc).__name__)
                stopped = True
                continue
            log.warning("consensus phase=mixed_labels skipped paper=%s: lock timeout", paper_id)
            stopped = True
            continue
    finished = bool(progress.get("finished")) and not stopped
    if finished:
        _save_job(session, MIXED_WATERMARK, finished_mark, None)
    else:
        stopped = True
        cursor = _format_phase_cursor(mode, progress.get("last_id") or after_id, since)
        _save_job(session, MIXED_WATERMARK, hold_mark, cursor)
    session.commit()
    log.info(
        "consensus phase=mixed_labels done papers=%s items=%s finished=%s elapsed=%.2f",
        len(mixed_papers),
        mixed_items,
        finished,
        time.perf_counter() - clock,
    )
    return stopped


def _run_demote(session, storage, settings, deadline: float, clock: float) -> bool:
    from publicpapers.service import as_utc, utcnow

    finished_mark = utcnow()
    row = session.get(JobWatermark, DEMOTE_WATERMARK)
    sweep = session.get(JobWatermark, DEMOTE_SWEEP_WATERMARK)
    clean = 0
    flag = 0
    stopped = False

    if row is not None and not (sweep is not None and sweep.cursor):
        progress: dict = {}
        demoted = demote_confirmed_below_threshold(
            session,
            storage,
            settings,
            deadline=deadline,
            progress=progress,
            since=as_utc(row.completed_at),
        )
        clean += demoted["clean"]
        flag += demoted["flag"]
        if progress.get("finished"):
            _save_job(session, DEMOTE_WATERMARK, finished_mark, None)
        else:
            stopped = True
            _save_job(session, DEMOTE_WATERMARK, as_utc(row.completed_at), None)
        session.commit()

    sweep_due = (
        sweep is None
        or bool(sweep.cursor)
        or (finished_mark - as_utc(sweep.completed_at)).total_seconds() >= _DEMOTE_SWEEP_SECONDS
    )
    sweep_finished = True
    if sweep_due and not stopped and not _budget_hit(deadline):
        after_id = ""
        hold_mark = _EPOCH
        if sweep is not None:
            after_id = sweep.cursor or ""
            hold_mark = as_utc(sweep.completed_at)
        progress = {}
        demoted = demote_confirmed_below_threshold(
            session,
            storage,
            settings,
            after_id=after_id or None,
            deadline=deadline,
            progress=progress,
        )
        clean += demoted["clean"]
        flag += demoted["flag"]
        sweep_finished = bool(progress.get("finished"))
        if sweep_finished:
            _save_job(session, DEMOTE_SWEEP_WATERMARK, finished_mark, None)
            if row is None:
                _save_job(session, DEMOTE_WATERMARK, finished_mark, None)
        else:
            stopped = True
            _save_job(
                session,
                DEMOTE_SWEEP_WATERMARK,
                hold_mark,
                progress.get("last_id") or after_id or None,
            )
        session.commit()
    elif sweep_due and (_budget_hit(deadline) or stopped):
        stopped = True
        sweep_finished = False

    log.info("consensus demoted clean=%s flag=%s", clean, flag)
    log.info(
        "consensus phase=demote done finished=%s elapsed=%.2f",
        (not stopped) and sweep_finished,
        time.perf_counter() - clock,
    )
    # Keep the historical phase name in the log so operators can compare runs.
    log.info("consensus phase=hidden_tests done elapsed=%.2f", time.perf_counter() - clock)
    return stopped


def _lock_ready_papers(session: Session, paper_ids: list[str]) -> tuple[list[str], list[str]]:
    """Return papers whose rows this transaction locked, and papers that were busy.

    SQLite has no SKIP LOCKED, so every id is ready. One busy paper or item
    does not drop the rest of the chunk.
    """
    if not paper_ids:
        return [], []
    bind = session.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return list(paper_ids), []
    locked_papers = set(
        session.scalars(select(Paper.id).where(Paper.id.in_(paper_ids)).with_for_update(skip_locked=True))
    )
    missing = [paper_id for paper_id in paper_ids if paper_id not in locked_papers]
    existing_missing = set()
    if missing:
        existing_missing = set(session.scalars(select(Paper.id).where(Paper.id.in_(missing))))
    busy = [paper_id for paper_id in missing if paper_id in existing_missing]
    gone = [paper_id for paper_id in missing if paper_id not in existing_missing]
    candidates = [paper_id for paper_id in paper_ids if paper_id in locked_papers]
    if not candidates:
        return gone, busy
    item_rows = list(
        session.execute(
            select(Item.id, Item.paper_id).where(
                Item.paper_id.in_(candidates),
                Item.is_hidden_test.is_(False),
            )
        )
    )
    item_ids = [item_id for item_id, _paper_id in item_rows]
    locked_items: set[str] = set()
    if item_ids:
        locked_items = set(
            session.scalars(select(Item.id).where(Item.id.in_(item_ids)).with_for_update(skip_locked=True))
        )
    items_by_paper: dict[str, list[str]] = {}
    for item_id, paper_id in item_rows:
        items_by_paper.setdefault(paper_id, []).append(item_id)
    ready: list[str] = []
    for paper_id in candidates:
        ids = items_by_paper.get(paper_id, [])
        if all(item_id in locked_items for item_id in ids):
            ready.append(paper_id)
        else:
            busy.append(paper_id)
    return gone + ready, busy


def _try_lock_paper(session: Session, paper_id: str) -> bool:
    """Lock one paper and its public items. False when another transaction holds a row."""
    ready, _busy = _lock_ready_papers(session, [paper_id] if paper_id else [])
    return bool(paper_id) and paper_id in ready


def _load_retry_papers(session: Session) -> list[str]:
    row = session.get(JobWatermark, _RETRY_WATERMARK)
    if row is None or not row.cursor:
        return []
    try:
        payload = json.loads(row.cursor)
    except json.JSONDecodeError:
        return []
    if not isinstance(payload, list):
        return []
    return [str(paper_id) for paper_id in payload if paper_id]


def _save_retry_papers(session: Session, paper_ids: list[str], mark) -> None:
    cursor = json.dumps(paper_ids, separators=(",", ":")) if paper_ids else None
    _save_job(session, _RETRY_WATERMARK, mark, cursor)


def _run_quality(session, settings, deadline: float, clock: float) -> bool:
    from publicpapers.db import is_lock_timeout, set_lock_timeout
    from publicpapers.quality import (
        _refresh_one_contributor,
        farming_signals,
        outdated_agreement_contributors,
        quality_refresh_needed,
        refresh_contributor_quality,
    )
    from publicpapers.service import as_utc, utcnow as quality_now

    log.info("consensus phase=quality")
    if not quality_refresh_needed(session, settings):
        log.info("consensus phase=quality skipped: quality refresh not needed")
        return False
    row = session.get(JobWatermark, _QUALITY_WATERMARK)
    after_id = (row.cursor or "") if row is not None else ""
    since = None
    if row is not None and not after_id:
        since = as_utc(row.completed_at)
    refreshed = 0
    stopped = False
    finished = False
    moment = quality_now()
    migrated: set[str] = set()
    # Upgrade missing and old-version statistics independently of a saved
    # cursor, which may already be past some of these contributors.
    try:
        pending = outdated_agreement_contributors(session)
        session.commit()
        for contributor_id in pending:
            if _budget_hit(deadline):
                stopped = True
                break
            set_lock_timeout(session, _BATCH_LOCK_TIMEOUT)
            _refresh_one_contributor(session, settings, moment, contributor_id)
            session.commit()
            migrated.add(contributor_id)
            refreshed += 1
    except Exception as exc:
        session.rollback()
        session.info["ledger_lock"] = "try"
        log.warning("consensus phase=quality skipped: %s", type(exc).__name__)
        stopped = True
    while not stopped and not _budget_hit(deadline):
        progress: dict = {}
        try:
            set_lock_timeout(session, _BATCH_LOCK_TIMEOUT)
            refreshed += refresh_contributor_quality(
                session,
                settings,
                moment,
                after_id=after_id,
                limit=_QUALITY_BATCH,
                progress=progress,
                since=since,
                **({"skip_ids": migrated} if migrated else {}),
            )
            after_id = progress.get("last_id") or after_id
            finished = bool(progress.get("finished"))
            if finished:
                _save_job(session, _QUALITY_WATERMARK, moment, None)
            else:
                hold = as_utc(row.completed_at) if row is not None else _EPOCH
                _save_job(session, _QUALITY_WATERMARK, hold, after_id or None)
            session.commit()
            session.expire_all()
            session.info["ledger_lock"] = "try"
        except Exception as exc:
            session.rollback()
            session.info["ledger_lock"] = "try"
            if is_lock_timeout(exc):
                log.warning("consensus phase=quality skipped batch: lock timeout")
            else:
                log.warning("consensus phase=quality skipped: %s", type(exc).__name__)
            stopped = True
            break
        if finished:
            break
        row = session.get(JobWatermark, _QUALITY_WATERMARK)
    if not finished:
        stopped = True
    flagged = []
    if finished and not _budget_hit(deadline):
        try:
            flagged = farming_signals(session, settings, moment)
            session.commit()
        except Exception as exc:
            session.rollback()
            log.warning("farming signals skipped: %s", type(exc).__name__)
    log.info(
        "consensus quality refreshed=%s farming_signals=%s finished=%s elapsed=%.2f",
        refreshed,
        len(flagged),
        finished,
        time.perf_counter() - clock,
    )
    return stopped


def _run_housekeeping(session, storage, settings, clock: float, deadline: float) -> bool:
    from publicpapers.checks.code_links import recheck_code_links
    from publicpapers.discovery import backfill_paper_abstracts, refill_question_pool, repair_garbled_units

    if _budget_hit(deadline):
        return True
    log.info("consensus phase=recheck_code_links")
    recheck_code_links(session)
    log.info(
        "consensus phase=recheck_code_links done elapsed=%.2f",
        time.perf_counter() - clock,
    )
    if _budget_hit(deadline):
        log.info("consensus housekeeping paused after recheck_code_links")
        return True
    log.info("consensus phase=abstracts")
    try:
        copied = backfill_paper_abstracts(session)
        session.commit()
    except Exception as exc:
        session.rollback()
        log.warning("question_pool abstract backfill skipped: %s", type(exc).__name__)
        copied = 0
    log.info("question_pool abstracts_copied=%s", copied)
    log.info(
        "consensus phase=abstracts done copied=%s elapsed=%.2f",
        copied,
        time.perf_counter() - clock,
    )
    if _budget_hit(deadline):
        log.info("consensus housekeeping paused after abstracts")
        return True
    log.info("consensus phase=garbled_units")
    try:
        repaired, garbled = repair_garbled_units(session)
        session.commit()
    except Exception as exc:
        session.rollback()
        log.warning("garbled unit repair skipped: %s", type(exc).__name__)
        repaired, garbled = 0, 0
    log.info("repaired_garbled_units repaired=%s retired=%s", repaired, garbled)
    log.info(
        "consensus phase=garbled_units done repaired=%s retired=%s elapsed=%.2f",
        repaired,
        garbled,
        time.perf_counter() - clock,
    )
    if _budget_hit(deadline):
        log.info("consensus housekeeping paused after garbled_units")
        return True
    log.info("consensus phase=question_pool")
    try:
        with session.begin_nested():
            added = refill_question_pool(
                session,
                storage=storage,
                settings=settings,
                promote_per_field=settings.question_promote_per_field,
            )
    except Exception as exc:
        log.warning("question_pool skipped: %s", type(exc).__name__)
        added = 0
    log.info("question_pool added=%s", added)
    log.info(
        "consensus phase=question_pool done added=%s elapsed=%.2f",
        added,
        time.perf_counter() - clock,
    )
    session.commit()
    return _budget_hit(deadline)


def _watermark(session: Session):
    from publicpapers.service import as_utc

    row = session.get(JobWatermark, WATERMARK)
    if row is None:
        return None
    if row.cursor:
        return None
    return as_utc(row.completed_at)


def _save_watermark(session: Session, mark) -> None:
    _save_job(session, WATERMARK, mark, None)


def _save_job(session: Session, name: str, mark, cursor: str | None) -> None:
    row = session.get(JobWatermark, name)
    if row is None:
        session.add(JobWatermark(name=name, completed_at=mark, cursor=cursor))
    else:
        row.completed_at = mark
        row.cursor = cursor


def _hold_mark(session: Session, name: str):
    row = session.get(JobWatermark, name)
    if row is None:
        return _EPOCH
    from publicpapers.service import as_utc

    return as_utc(row.completed_at)


def _recompute_resume(session: Session) -> dict | None:
    row = session.get(JobWatermark, WATERMARK)
    if row is None or not row.cursor:
        return None
    try:
        payload = json.loads(row.cursor)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or "mark" not in payload:
        return None
    return payload


def _dump_resume(*, since, mark, after: str, full: bool) -> str:
    return json.dumps(
        {
            "since": None if since is None else since.isoformat(),
            "mark": mark.isoformat(),
            "after": after,
            "full": full,
        },
        separators=(",", ":"),
    )


def _parse_stamp(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        return stamp.replace(tzinfo=timezone.utc)
    return stamp


def as_utc_or_epoch(value):
    from publicpapers.service import as_utc

    if value is None:
        return _EPOCH
    return as_utc(value)


def _phase_cursor(session: Session, name: str):
    from publicpapers.service import as_utc, utcnow

    row = session.get(JobWatermark, name)
    finished_mark = utcnow()
    if row is None:
        return "full", None, "", _EPOCH, finished_mark
    hold_mark = as_utc(row.completed_at)
    mode, after_id, since = _parse_phase_cursor(row.cursor)
    if mode is None:
        return "inc", as_utc(row.completed_at), "", hold_mark, finished_mark
    return mode, since, after_id, hold_mark, finished_mark


def _parse_phase_cursor(raw: str | None) -> tuple[str | None, str, object]:
    if not raw:
        return None, "", None
    parts = raw.split("|", 2)
    mode = parts[0] or "full"
    if mode == "inc":
        since = _parse_stamp(parts[1]) if len(parts) > 1 and parts[1] else None
        after_id = parts[2] if len(parts) > 2 else ""
        return "inc", after_id, since
    after_id = parts[1] if len(parts) > 1 else raw
    return "full", after_id, None


def _format_phase_cursor(mode: str, after_id: str, since) -> str | None:
    if not after_id:
        return f"{mode}|"
    if mode == "inc":
        stamp = since.isoformat() if since is not None else ""
        return f"inc|{stamp}|{after_id}"
    return f"full|{after_id}"


if __name__ == "__main__":
    raise SystemExit(main())
