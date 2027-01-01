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
import random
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
HOUSEKEEPING_WATERMARK = "cons_hk"
_DEMOTE_SWEEP_SECONDS = 24 * 3600
_PAPER_CHUNK = 5
_ITEM_CHUNK = 250
_PAPER_CHUNK_MAX = 10
_ITEM_CHUNK_MAX = 500
_CREDIT_DRAIN_BATCH = 10
_LOG_EVERY = 1000
_DEFAULT_BUDGET_SECONDS = 480
_QUALITY_BATCH = 20
_QUALITY_PRECHECK_SECONDS = 60
_QUALITY_WATERMARK = "cons_quality"
_RETRY_WATERMARK = "cons_retry"
_DEMOTE_RETRY_WATERMARK = "cons_dretry"
_SUGGEST_WATERMARK = "cons_sug"
_EMPTY_WATERMARK = "cons_empty"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_BATCH_LOCK_TIMEOUT = "500ms"
_BATCH_STATEMENT_TIMEOUT = "10s"
_CREDIT_LOCK_TIMEOUT = "250ms"
_RECOMPUTE_SHARE = 300 / 480
_HOUSEKEEPING_SHARE = 420 / 480
_QUALITY_SHARE = 60 / 480
_CREDIT_SLICE_SECONDS = 15
_PHASE_SLICE_SECONDS = 12
_HK_PHASES = (
    "suggestions",
    "fingerprints",
    "mixed_labels",
    "demote",
    "code_links",
    "abstracts",
    "garbled_units",
    "question_pool",
    "empty_live_confirm",
    "maint_questions",
    "maint_code",
    "citations",
)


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


def _scaled_seconds(budget: int, share: float) -> float:
    if budget <= 0:
        return 0.0
    return max(0.0, float(budget) * share)


def _apply_decision_timeouts(session: Session) -> None:
    from publicpapers.db import set_lock_timeout, set_statement_timeout

    set_lock_timeout(session, _BATCH_LOCK_TIMEOUT)
    set_statement_timeout(session, _BATCH_STATEMENT_TIMEOUT)


def _reset_job_session(session: Session) -> None:
    from publicpapers.service import discard_deferred_storage

    session.rollback()
    discard_deferred_storage(session)
    session.info["ledger_lock"] = "try"
    session.info["defer_storage"] = []


def _commit_job(session: Session) -> None:
    from publicpapers.service import flush_deferred_storage

    session.commit()
    flush_deferred_storage(session)
    session.info["defer_storage"] = []
    session.expire_all()
    session.info["ledger_lock"] = "try"


def _log_tx_error(phase: str, exc: BaseException, *, papers: int = 0, items: int = 0, elapsed: float = 0.0) -> None:
    from publicpapers.db import is_deadlock, is_lock_timeout, is_serialization_failure, pg_constraint_name, pg_sqlstate

    sqlstate = pg_sqlstate(exc) or "-"
    target = pg_constraint_name(exc) or "-"
    if is_lock_timeout(exc):
        kind = "lock timeout"
    elif is_deadlock(exc):
        kind = "deadlock"
    elif is_serialization_failure(exc):
        kind = "serialization failure"
    else:
        kind = type(exc).__name__
    log.warning(
        "consensus phase=%s skipped: %s sqlstate=%s target=%s papers=%s items=%s elapsed=%.3f",
        phase,
        kind,
        sqlstate,
        target,
        papers,
        items,
        elapsed,
    )


def _paper_item_counts(session: Session, paper_ids: list[str]) -> dict[str, int]:
    from publicpapers.rowlocks import item_counts_for_papers

    return item_counts_for_papers(session, paper_ids)


def build_paper_chunks(
    paper_ids: list[str],
    counts: dict[str, int],
    *,
    paper_limit: int,
    item_limit: int,
) -> list[list[str]]:
    """Greedy chunks that keep input order. A paper over the item limit runs alone."""
    chunks: list[list[str]] = []
    current: list[str] = []
    items = 0
    paper_limit = max(1, int(paper_limit))
    item_limit = max(1, int(item_limit))
    for paper_id in paper_ids:
        count = int(counts.get(paper_id, 0))
        if count > item_limit:
            if current:
                chunks.append(current)
                current = []
                items = 0
            chunks.append([paper_id])
            continue
        if current and (len(current) >= paper_limit or items + count > item_limit):
            chunks.append(current)
            current = []
            items = 0
        current.append(paper_id)
        items += count
    if current:
        chunks.append(current)
    return chunks


def _drain_credits(session: Session, *, max_batches: int | None = None) -> bool:
    from publicpapers.ledger import drain_pending_credits_committed

    _written, busy = drain_pending_credits_committed(
        session,
        limit=_CREDIT_DRAIN_BATCH,
        max_batches=max_batches,
    )
    return busy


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
    session.info["defer_storage"] = []
    session.expunge_all()
    log.info("consensus phase=hidden_tests")
    hidden_status = "completed"
    try:
        from publicpapers.db import is_lock_timeout
        from publicpapers.service import retire_burned_public_hidden_tests

        _apply_decision_timeouts(session)
        ensure_hidden_tests(session, storage, settings)
        retire_burned_public_hidden_tests(session)
        _commit_job(session)
    except Exception as exc:
        from publicpapers.db import is_lock_timeout

        _reset_job_session(session)
        if not is_lock_timeout(exc):
            hidden_status = "failed"
            log.warning("consensus phase=hidden_tests failed: %s", type(exc).__name__)
        else:
            hidden_status = "locked"
            log.warning("consensus phase=hidden_tests locked: lock timeout")
        stopped = True
    log.info(
        "consensus phase=hidden_tests done status=%s elapsed=%.2f",
        hidden_status,
        time.perf_counter() - clock,
    )

    # Refresh agreement before any recompute or demotion pass. Quality is
    # capped so confirmation work still has a reserved window.
    quality_status = "completed"
    try:
        quality_cap = min(_QUALITY_PRECHECK_SECONDS, _scaled_seconds(budget, _QUALITY_SHARE) or _QUALITY_PRECHECK_SECONDS)
        if budget and budget != _DEFAULT_BUDGET_SECONDS:
            quality_cap = max(0.0, _scaled_seconds(budget, _QUALITY_SHARE))
        remaining_for_quality = max(0.0, deadline - time.perf_counter())
        quality_deadline = min(deadline, time.perf_counter() + min(quality_cap, remaining_for_quality))
        if _run_quality(session, settings, quality_deadline, clock):
            quality_status = "deferred"
            stopped = True
    except Exception as exc:
        _reset_job_session(session)
        quality_status = "failed"
        log.warning("quality refresh skipped: %s", type(exc).__name__)
    log.info("consensus phase=quality status=%s elapsed=%.2f", quality_status, time.perf_counter() - clock)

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
        log.info("consensus phase=select retry=%s", len(retry_ids))
    session.commit()
    log.info(
        "consensus phase=select papers=%s elapsed=%.2f",
        len(paper_ids),
        time.perf_counter() - clock,
    )

    try:
        _drain_credits(session)
    except Exception as exc:
        _reset_job_session(session)
        log.warning("consensus phase=credits skipped: %s", type(exc).__name__)

    recompute_deadline = clock + _scaled_seconds(budget, _RECOMPUTE_SHARE)
    housekeeping_deadline = clock + _scaled_seconds(budget, _HOUSEKEEPING_SHARE)
    log.info("consensus phase=recompute start papers=%s", len(paper_ids))
    items = 0
    next_log = _LOG_EVERY
    hold_mark = _hold_mark(session, WATERMARK)
    recompute_finished = True
    last_ok = after_id
    busy: list[str] = []
    pending_retry: list[str] = list(retry_ids)
    from publicpapers.db import is_retryable_tx_error

    batch_state = {
        "paper_limit": _PAPER_CHUNK,
        "item_limit": _ITEM_CHUNK,
        "fast": 0,
        "commits": 0,
        "timeouts": 0,
        "baseline": None,
        "started": time.perf_counter(),
        "papers_done": 0,
        "contention": False,
    }

    def _persist_retry(ids: list[str]) -> None:
        _save_retry_papers(session, ids, hold_mark if walk_stopped else mark)

    def _lock_ready_chunk(chunk: list[str]) -> tuple[list[str], list[str]]:
        """Lock papers and items in one SKIP LOCKED pass. Busy rows stay unlocked."""
        ready, busy_ids, partial = _lock_ready_papers(session, chunk)
        for _attempt in range(2):
            if not partial:
                break
            session.rollback()
            session.info["ledger_lock"] = "try"
            session.info["defer_storage"] = []
            _apply_decision_timeouts(session)
            remain = [paper_id for paper_id in chunk if paper_id not in partial]
            ready, busy_ids, partial_again = _lock_ready_papers(session, remain)
            busy_ids = list(dict.fromkeys(busy_ids + partial))
            partial = partial_again
        busy_ids = list(dict.fromkeys(busy_ids + partial))
        for paper_id in busy_ids:
            log.warning("consensus phase=recompute skipped paper=%s: locked", paper_id)
        return ready, busy_ids

    def _adapt_batch(duration: float, papers: int, timed_out: bool) -> None:
        if timed_out:
            batch_state["timeouts"] += 1
            batch_state["contention"] = True
            batch_state["fast"] = 0
            batch_state["paper_limit"] = max(1, batch_state["paper_limit"] // 2)
            batch_state["item_limit"] = max(1, batch_state["item_limit"] // 2)
            return
        if duration > 1.0:
            batch_state["fast"] = 0
            batch_state["paper_limit"] = max(1, batch_state["paper_limit"] // 2)
            batch_state["item_limit"] = max(50, batch_state["item_limit"] // 2)
            return
        if duration < 0.5:
            batch_state["fast"] += 1
        else:
            batch_state["fast"] = 0
        if batch_state["fast"] >= 10:
            cap_papers = _PAPER_CHUNK
            cap_items = _ITEM_CHUNK
            elapsed = max(0.001, time.perf_counter() - batch_state["started"])
            throughput = batch_state["papers_done"] / elapsed
            baseline = batch_state["baseline"]
            if baseline is None and batch_state["papers_done"] >= 5:
                batch_state["baseline"] = throughput
                baseline = throughput
            if (
                baseline
                and throughput < baseline * 0.75
                and batch_state["timeouts"] == 0
            ):
                cap_papers = _PAPER_CHUNK_MAX
                cap_items = _ITEM_CHUNK_MAX
            batch_state["paper_limit"] = min(cap_papers, max(1, batch_state["paper_limit"] * 2))
            batch_state["item_limit"] = min(cap_items, max(1, batch_state["item_limit"] * 2))
            batch_state["fast"] = 0
        batch_state["papers_done"] += papers

    def _flush_ready(ready: list[str], *, advance_cursor: bool) -> None:
        nonlocal items, last_ok, next_log
        if not ready:
            session.rollback()
            session.info["ledger_lock"] = "try"
            session.info["defer_storage"] = []
            return
        started_tx = time.perf_counter()
        counted = recompute_papers(session, storage, settings, ready, mark, queue_credits=True)
        items += counted
        if advance_cursor:
            last_ok = ready[-1]
            if not walk_stopped:
                _save_job(
                    session,
                    WATERMARK,
                    hold_mark,
                    _dump_resume(since=since, mark=mark, after=last_ok, full=ran_full),
                )
        if pending_retry:
            _save_retry_papers(session, pending_retry, hold_mark)
        queued = int(session.info.pop("queued_credits", 0) or 0)
        _commit_job(session)
        if queued:
            _drain_credits(session)
        duration = time.perf_counter() - started_tx
        _adapt_batch(duration, len(ready), False)
        batch_state["commits"] += 1
        if batch_state["contention"] and batch_state["commits"] % 5 == 0:
            time.sleep(random.uniform(0.02, 0.05))
        log.debug(
            "consensus phase=recompute batch papers=%s items=%s elapsed=%.3f",
            len(ready),
            counted,
            duration,
        )
        if items >= next_log:
            log.info(
                "consensus phase=recompute processed=%s elapsed=%.2f",
                items,
                time.perf_counter() - clock,
            )
            while next_log <= items:
                next_log += _LOG_EVERY

    def _walk(ids: list[str], *, advance_cursor: bool, phase_deadline: float, retry_pass: bool = False) -> tuple[list[str], bool, list[str]]:
        leftover: list[str] = []
        unfinished = False
        unvisited: list[str] = []
        offset = 0
        counts = _paper_item_counts(session, ids)
        session.commit()
        while offset < len(ids):
            if _budget_hit(phase_deadline):
                unvisited.extend(ids[offset:])
                unfinished = True
                log.info(
                    "consensus budget exhausted phase=recompute processed=%s elapsed=%.2f",
                    items,
                    time.perf_counter() - clock,
                )
                return leftover, unfinished, unvisited
            window = ids[offset : offset + max(batch_state["paper_limit"] * 4, batch_state["paper_limit"])]
            chunks = build_paper_chunks(
                window,
                counts,
                paper_limit=1 if retry_pass else batch_state["paper_limit"],
                item_limit=batch_state["item_limit"],
            )
            chunk = chunks[0] if chunks else window[:1]
            offset += len(chunk)
            if retry_pass:
                time.sleep(random.uniform(0.1, 0.3))
            started_tx = time.perf_counter()
            try:
                _apply_decision_timeouts(session)
                ready, busy_chunk = _lock_ready_chunk(chunk)
                leftover.extend(busy_chunk)
                pending_retry[:] = list(dict.fromkeys(pending_retry + busy_chunk))
                _flush_ready(ready, advance_cursor=advance_cursor)
            except Exception as exc:
                duration = time.perf_counter() - started_tx
                _reset_job_session(session)
                leftover.extend(chunk)
                pending_retry[:] = list(dict.fromkeys(pending_retry + chunk))
                _adapt_batch(duration, 0, True)
                if is_retryable_tx_error(exc):
                    _log_tx_error("recompute", exc, papers=len(chunk), elapsed=duration)
                else:
                    log.warning("consensus phase=recompute batch failed: %s", type(exc).__name__)
            if pending_retry:
                _save_retry_papers(session, pending_retry, hold_mark)
                session.commit()
        return leftover, unfinished, unvisited

    walk_stopped = False
    try:
        carried = list(pending_retry)
        pending_retry.clear()
        if carried:
            busy_retry, retry_unfinished, unvisited_retry = _walk(
                carried,
                advance_cursor=False,
                phase_deadline=recompute_deadline,
            )
            pending_retry[:] = list(dict.fromkeys(busy_retry + unvisited_retry))
            if retry_unfinished:
                walk_stopped = True
                recompute_finished = False
                stopped = True
        if not walk_stopped:
            busy, unfinished, unvisited = _walk(
                paper_ids,
                advance_cursor=True,
                phase_deadline=recompute_deadline,
            )
            pending_retry[:] = list(dict.fromkeys(pending_retry + busy))
            if unfinished:
                walk_stopped = True
                recompute_finished = False
                stopped = True
                pending_retry[:] = list(dict.fromkeys(pending_retry + unvisited))
            elif pending_retry and not _budget_hit(recompute_deadline):
                retry_now = list(pending_retry)
                pending_retry.clear()
                busy, retry_unfinished, unvisited_retry = _walk(
                    retry_now,
                    advance_cursor=False,
                    phase_deadline=recompute_deadline,
                    retry_pass=True,
                )
                pending_retry[:] = list(dict.fromkeys(busy + unvisited_retry))
                if retry_unfinished:
                    walk_stopped = True
                    recompute_finished = False
                    stopped = True
            elif pending_retry:
                walk_stopped = True
                recompute_finished = False
                stopped = True
        busy = list(pending_retry)
    except Exception as exc:
        _reset_job_session(session)
        log.warning("consensus phase=recompute failed: %s", type(exc).__name__)
        recompute_finished = False
        stopped = True
        walk_stopped = True
        busy = list(pending_retry)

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
        log.info("consensus phase=recompute status=deferred elapsed=%.2f", time.perf_counter() - clock)
    else:
        # Busy rows stay on the retry list. They do not hold the time watermark.
        _save_job(session, WATERMARK, mark, None)
        _save_retry_papers(session, busy, mark)
        session.commit()
        if busy:
            log.info("consensus phase=recompute retry held papers=%s", len(busy))
        recompute_finished = True
        log.info("consensus phase=recompute status=completed elapsed=%.2f", time.perf_counter() - clock)
        log.info("consensus phase=watermark saved elapsed=%.2f", time.perf_counter() - clock)
    if items:
        log.info(
            "consensus phase=recompute processed=%s elapsed=%.2f",
            items,
            time.perf_counter() - clock,
        )

    resolved = 0
    fingerprints_finished = False
    hk_deadline = housekeeping_deadline
    if not recompute_finished:
        log.info("consensus phase=watermark held elapsed=%.2f", time.perf_counter() - clock)
    try:
        resolved, hk_stopped, fingerprints_finished = _run_reserved_housekeeping(
            session,
            storage,
            settings,
            clock,
            hk_deadline,
            recompute_finished=recompute_finished,
        )
        stopped = stopped or hk_stopped
    except Exception as exc:
        _reset_job_session(session)
        log.warning("consensus housekeeping failed: %s", type(exc).__name__)
        stopped = True

    if (
        not recompute_finished
        and not _budget_hit(housekeeping_deadline)
        and paper_ids
    ):
        log.info("consensus phase=recompute resume after housekeeping")
        try:
            walk_stopped = False
            busy_more, unfinished, unvisited = _walk(
                [paper_id for paper_id in paper_ids if paper_id > last_ok],
                advance_cursor=True,
                phase_deadline=housekeeping_deadline,
            )
            pending_retry[:] = list(dict.fromkeys(pending_retry + busy_more + unvisited))
            if unfinished or pending_retry:
                walk_stopped = True
                recompute_finished = False
                stopped = True
                _save_job(
                    session,
                    WATERMARK,
                    hold_mark,
                    _dump_resume(since=since, mark=mark, after=last_ok, full=ran_full),
                )
                _save_retry_papers(session, pending_retry, hold_mark)
                session.commit()
            else:
                _save_job(session, WATERMARK, mark, None)
                _save_retry_papers(session, [], mark)
                session.commit()
                recompute_finished = True
                log.info("consensus phase=watermark saved elapsed=%.2f", time.perf_counter() - clock)
        except Exception as exc:
            _reset_job_session(session)
            log.warning("consensus phase=recompute resume failed: %s", type(exc).__name__)
            stopped = True
            recompute_finished = False
    elif not recompute_finished:
        log.info("consensus phase=watermark held elapsed=%.2f", time.perf_counter() - clock)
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
        if not recompute_finished:
            log.info("consensus deferred unfinished recompute elapsed=%.2f", elapsed)
        else:
            log.info("consensus finished with deferred work elapsed=%.2f", elapsed)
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
            _apply_decision_timeouts(session)
            if not _try_lock_paper(session, paper_id):
                _reset_job_session(session)
                log.warning("consensus phase=fingerprints skipped paper=%s: locked", paper_id)
                stopped = True
                continue
            recomputed_fingerprint_items += recompute_papers(
                session, storage, settings, [paper_id], now, queue_credits=True
            )
            _commit_job(session)
            _drain_credits(session)
        except Exception as exc:
            _reset_job_session(session)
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
            _apply_decision_timeouts(session)
            if not _try_lock_paper(session, paper_id):
                _reset_job_session(session)
                log.warning("consensus phase=mixed_labels skipped paper=%s: locked", paper_id)
                stopped = True
                continue
            mixed_items += recompute_papers(
                session, storage, settings, [paper_id], now, queue_credits=True
            )
            _commit_job(session)
            _drain_credits(session)
        except Exception as exc:
            _reset_job_session(session)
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
            queue_credits=True,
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
            queue_credits=True,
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


def _lock_ready_papers(session: Session, paper_ids: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Return locked papers, fully busy papers, and partially busy papers.

    SQLite has no SKIP LOCKED, so every id is ready. One busy paper or item
    does not drop the rest of the chunk.
    """
    from publicpapers.rowlocks import lock_ready_papers

    return lock_ready_papers(session, paper_ids)


def _try_lock_paper(session: Session, paper_id: str) -> bool:
    """Lock one paper and its public items. False when another transaction holds a row."""
    ready, busy, partial = _lock_ready_papers(session, [paper_id] if paper_id else [])
    if partial:
        session.rollback()
        session.info["ledger_lock"] = "try"
        session.info["defer_storage"] = []
        return False
    return bool(paper_id) and paper_id in ready and paper_id not in busy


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


def _hk_next_phase(session: Session) -> str:
    row = session.get(JobWatermark, HOUSEKEEPING_WATERMARK)
    if row is None or not row.cursor or row.cursor not in _HK_PHASES:
        return _HK_PHASES[0]
    return row.cursor


def _save_hk_phase(session: Session, phase: str, mark) -> None:
    _save_job(session, HOUSEKEEPING_WATERMARK, mark, phase)
    session.commit()


def _fingerprints_ready(session: Session) -> bool:
    row = session.get(JobWatermark, FINGERPRINT_WATERMARK)
    return row is not None and not row.cursor


def _run_reserved_housekeeping(
    session,
    storage,
    settings,
    clock: float,
    deadline: float,
    *,
    recompute_finished: bool,
) -> tuple[int, bool, bool]:
    """Run reserved housekeeping. Returns suggestions resolved, stopped, fingerprints finished."""
    from publicpapers.service import utcnow

    stopped = False
    resolved = 0
    fingerprints_finished = _fingerprints_ready(session)
    mark = utcnow()
    log.info("consensus phase=housekeeping start elapsed=%.2f", time.perf_counter() - clock)
    credit_deadline = min(deadline, time.perf_counter() + _CREDIT_SLICE_SECONDS)
    try:
        log.info("consensus phase=credits")
        while not _budget_hit(credit_deadline):
            busy = _drain_credits(session, max_batches=1)
            if busy:
                log.info("consensus phase=credits status=locked")
                break
            from publicpapers.models import PendingCredit

            remaining = session.scalar(select(PendingCredit.id).limit(1))
            session.commit()
            if remaining is None:
                break
        bind = session.get_bind()
        engine = bind.engine if hasattr(bind, "engine") else bind
        factory = make_session_factory(engine)
        from publicpapers.jobs.maintenance import run_maintenance_task

        remaining = max(0, int(credit_deadline - time.perf_counter()))
        if remaining > 0:
            try:
                maintained = run_maintenance_task(engine, factory, "credits", budget_seconds=remaining)
            except Exception as exc:
                log.warning("maintenance skipped: %s", type(exc).__name__)
                raise
            log.info(
                "consensus phase=maintenance done skipped=%s stopped=%s credits=%s questions=%s elapsed=%.2f",
                maintained["skipped"],
                maintained.get("stopped", False),
                maintained["credits"],
                maintained["questions"],
                time.perf_counter() - clock,
            )
        log.info("consensus phase=credits status=completed elapsed=%.2f", time.perf_counter() - clock)
    except Exception as exc:
        _reset_job_session(session)
        log.warning("consensus phase=credits failed: %s", type(exc).__name__)
        stopped = True

    start = _hk_next_phase(session)
    order = list(_HK_PHASES)
    if start in order:
        index = order.index(start)
        order = order[index:] + order[:index]
    ran = 0
    for phase in order:
        if _budget_hit(deadline):
            _save_hk_phase(session, phase, mark)
            stopped = True
            log.info("consensus phase=housekeeping status=deferred next=%s", phase)
            break
        if phase in {"mixed_labels", "demote"} and not fingerprints_finished and not _fingerprints_ready(session):
            log.info("consensus phase=%s status=deferred prerequisite=fingerprints", phase)
            continue
        slice_deadline = min(deadline, time.perf_counter() + _PHASE_SLICE_SECONDS)
        status = "completed"
        try:
            if phase == "suggestions":
                log.info("consensus phase=suggestions")
                progress: dict = {}
                row = session.get(JobWatermark, _SUGGEST_WATERMARK)
                after_id = (row.cursor or "") if row is not None else ""
                resolved += resolve_open_suggestions(
                    session,
                    settings,
                    limit=50,
                    after_id=after_id or None,
                    deadline=slice_deadline,
                    progress=progress,
                )
                if progress.get("finished"):
                    _save_job(session, _SUGGEST_WATERMARK, mark, None)
                else:
                    status = "deferred"
                    stopped = True
                    _save_job(session, _SUGGEST_WATERMARK, mark, progress.get("last_id") or after_id or None)
                _commit_job(session)
                log.info(
                    "consensus phase=suggestions done resolved=%s elapsed=%.2f",
                    resolved,
                    time.perf_counter() - clock,
                )
            elif phase == "fingerprints":
                phase_stopped = _run_fingerprints(session, storage, settings, slice_deadline, clock)
                fingerprints_finished = not phase_stopped and _fingerprints_ready(session)
                if phase_stopped:
                    status = "deferred"
                    stopped = True
            elif phase == "mixed_labels":
                if _run_mixed_labels(session, storage, settings, slice_deadline, clock):
                    status = "deferred"
                    stopped = True
            elif phase == "demote":
                log.info("consensus phase=demote")
                if _run_demote(session, storage, settings, slice_deadline, clock):
                    status = "deferred"
                    stopped = True
            elif phase == "code_links":
                from publicpapers.checks.code_links import recheck_code_links

                log.info("consensus phase=recheck_code_links")
                recheck_code_links(session, limit=20, delay=0, deadline=slice_deadline)
                log.info(
                    "consensus phase=recheck_code_links done elapsed=%.2f",
                    time.perf_counter() - clock,
                )
            elif phase == "abstracts":
                from publicpapers.discovery import backfill_paper_abstracts

                log.info("consensus phase=abstracts")
                copied = backfill_paper_abstracts(session, limit=50)
                _commit_job(session)
                log.info("question_pool abstracts_copied=%s", copied)
                log.info(
                    "consensus phase=abstracts done copied=%s elapsed=%.2f",
                    copied,
                    time.perf_counter() - clock,
                )
            elif phase == "garbled_units":
                from publicpapers.discovery import repair_garbled_units

                log.info("consensus phase=garbled_units")
                repaired, garbled = repair_garbled_units(session, limit=50)
                _commit_job(session)
                log.info("repaired_garbled_units repaired=%s retired=%s", repaired, garbled)
                log.info(
                    "consensus phase=garbled_units done repaired=%s retired=%s elapsed=%.2f",
                    repaired,
                    garbled,
                    time.perf_counter() - clock,
                )
            elif phase == "question_pool":
                from publicpapers.discovery import refill_question_pool

                log.info("consensus phase=question_pool")
                with session.begin_nested():
                    added = refill_question_pool(
                        session,
                        storage=storage,
                        settings=settings,
                        promote_per_field=settings.question_promote_per_field,
                        deadline=slice_deadline,
                        limit=20,
                    )
                _commit_job(session)
                log.info("question_pool added=%s", added)
                log.info(
                    "consensus phase=question_pool done added=%s elapsed=%.2f",
                    added,
                    time.perf_counter() - clock,
                )
            elif phase == "empty_live_confirm":
                from publicpapers.service import confirm_papers_without_live_items, utcnow as confirm_now

                log.info("consensus phase=empty_live_confirm")
                row = session.get(JobWatermark, _EMPTY_WATERMARK)
                after_id = (row.cursor or "") if row is not None else ""
                progress = {}
                swept = confirm_papers_without_live_items(
                    session,
                    dry_run=False,
                    now=confirm_now(),
                    after_id=after_id or None,
                    limit=20,
                    deadline=slice_deadline,
                    progress=progress,
                )
                if progress.get("finished"):
                    _save_job(session, _EMPTY_WATERMARK, mark, None)
                else:
                    status = "deferred"
                    stopped = True
                    _save_job(session, _EMPTY_WATERMARK, mark, progress.get("last_id") or after_id or None)
                _commit_job(session)
                log.info(
                    "consensus phase=empty_live_confirm done matched=%s elapsed=%.2f",
                    swept["matched"],
                    time.perf_counter() - clock,
                )
            elif phase == "maint_questions":
                from publicpapers.jobs.maintenance import run_maintenance_task

                bind = session.get_bind()
                engine = bind.engine if hasattr(bind, "engine") else bind
                factory = make_session_factory(engine)
                try:
                    maintained = run_maintenance_task(
                        engine,
                        factory,
                        "questions",
                        budget_seconds=max(1, int(slice_deadline - time.perf_counter())),
                    )
                except Exception as exc:
                    log.warning("maintenance skipped: %s", type(exc).__name__)
                    raise
                if maintained.get("stopped"):
                    status = "deferred"
                    stopped = True
            elif phase == "maint_code":
                from publicpapers.jobs.maintenance import run_maintenance_task

                bind = session.get_bind()
                engine = bind.engine if hasattr(bind, "engine") else bind
                factory = make_session_factory(engine)
                try:
                    maintained = run_maintenance_task(
                        engine,
                        factory,
                        "code",
                        budget_seconds=max(1, int(slice_deadline - time.perf_counter())),
                    )
                except Exception as exc:
                    log.warning("maintenance skipped: %s", type(exc).__name__)
                    raise
                if maintained.get("stopped"):
                    status = "deferred"
                    stopped = True
            elif phase == "citations":
                citation_limit = int(getattr(settings, "citation_expand_per_consensus", 0) or 0)
                if citation_limit > 0:
                    log.info("consensus phase=citations")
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
                    log.info(
                        "consensus phase=citations done elapsed=%.2f",
                        time.perf_counter() - clock,
                    )
        except Exception as exc:
            _reset_job_session(session)
            status = "failed"
            stopped = True
            log.warning("consensus phase=%s failed: %s", phase, type(exc).__name__)
        log.info("consensus phase=%s status=%s elapsed=%.2f", phase, status, time.perf_counter() - clock)
        ran += 1
        nxt = order[(order.index(phase) + 1) % len(order)]
        _save_hk_phase(session, nxt, mark)
        if ran >= len(_HK_PHASES):
            break
    log.info("consensus phase=housekeeping done elapsed=%.2f", time.perf_counter() - clock)
    return resolved, stopped, fingerprints_finished


def _run_housekeeping(session, storage, settings, clock: float, deadline: float) -> bool:
    _resolved, stopped, _fp = _run_reserved_housekeeping(
        session, storage, settings, clock, deadline, recompute_finished=True
    )
    return stopped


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
