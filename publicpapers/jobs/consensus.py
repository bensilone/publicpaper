"""Recompute confirmed labels. Incremental unless --full is passed.

Schema setup skips corpus indexes so a corpus backfill is not locked.
Question supply may read stored corpus abstracts and stored XML. It does not
fetch a new URL. Open metadata suggestions are resolved here.
"""

from __future__ import annotations

import argparse
import logging
import time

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
_PAPER_CHUNK = 200
_LOG_EVERY = 1000
_FINGERPRINT_BUDGET_SECONDS = 240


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
    with factory() as session:
        result = run_consensus(session, storage, settings, full=args.full, started=started)
    log.info(
        "consensus done items=%s papers=%s suggestions=%s full=%s elapsed=%.2f",
        result["items"],
        result["papers"],
        result["suggestions"],
        result["full"],
        result["elapsed"],
    )
    return 0


def run_consensus(
    session: Session,
    storage: Storage,
    settings: Settings,
    *,
    full: bool = False,
    started: float | None = None,
) -> dict:
    """Recompute dirty papers, then open metadata suggestions. Commits in chunks.

    A missing watermark runs a full pass once and stores the clock captured
    at the start, so touches that arrive during the run are picked up next time.
    """
    from publicpapers.service import utcnow

    clock = started if started is not None else time.perf_counter()
    mark = utcnow()
    log.info("consensus phase=hidden_tests")
    ensure_hidden_tests(session, storage, settings)
    session.commit()
    # Confirmed rows are not in the incremental watermark. Recompute them so a
    # higher bar returns a public pass or flag to in review without deleting it.
    demoted = demote_confirmed_below_threshold(session, storage, settings)
    session.commit()
    log.info("consensus demoted clean=%s flag=%s", demoted["clean"], demoted["flag"])
    log.info("consensus phase=hidden_tests done elapsed=%.2f", time.perf_counter() - clock)

    log.info("consensus phase=fingerprints")
    fingerprint_deadline = time.perf_counter() + _FINGERPRINT_BUDGET_SECONDS
    rewritten = backfill_normalized_fingerprints(
        session,
        commit_batches=True,
        deadline=fingerprint_deadline,
    )
    now = utcnow()
    rewritten_papers = paper_ids_for_item_ids(session, rewritten)
    recomputed_fingerprint_items = 0
    for offset in range(0, len(rewritten_papers), _PAPER_CHUNK):
        chunk = rewritten_papers[offset : offset + _PAPER_CHUNK]
        recomputed_fingerprint_items += recompute_papers(session, storage, settings, chunk, now)
        session.commit()
        session.expire_all()
    log.info(
        "consensus phase=fingerprints done items=%s papers=%s recomputed=%s elapsed=%.2f",
        len(rewritten),
        len(rewritten_papers),
        recomputed_fingerprint_items,
        time.perf_counter() - clock,
    )

    log.info("consensus phase=mixed_labels")
    mixed_papers = mixed_label_unconfirmed_paper_ids(session)
    mixed_items = 0
    now = utcnow()
    for offset in range(0, len(mixed_papers), _PAPER_CHUNK):
        chunk = mixed_papers[offset : offset + _PAPER_CHUNK]
        mixed_items += recompute_papers(session, storage, settings, chunk, now)
        session.commit()
        session.expire_all()
    log.info(
        "consensus phase=mixed_labels done papers=%s items=%s elapsed=%.2f",
        len(mixed_papers),
        mixed_items,
        time.perf_counter() - clock,
    )

    watermark = None if full else _watermark(session)
    ran_full = full or watermark is None
    if watermark is None and not full:
        log.info("consensus phase=select no watermark, full recompute")
    log.info(
        "consensus phase=select since=%s",
        "full" if ran_full else watermark.isoformat(),
    )
    paper_ids = consensus_paper_ids(session, None if ran_full else watermark)
    session.commit()
    log.info(
        "consensus phase=select papers=%s elapsed=%.2f",
        len(paper_ids),
        time.perf_counter() - clock,
    )

    log.info("consensus phase=recompute start papers=%s", len(paper_ids))
    items = 0
    next_log = _LOG_EVERY
    for offset in range(0, len(paper_ids), _PAPER_CHUNK):
        chunk = paper_ids[offset : offset + _PAPER_CHUNK]
        counted = recompute_papers(session, storage, settings, chunk, mark)
        session.commit()
        items += counted
        finished_chunk = offset + len(chunk) >= len(paper_ids)
        if items >= next_log or finished_chunk:
            log.info(
                "consensus phase=recompute processed=%s elapsed=%.2f",
                items,
                time.perf_counter() - clock,
            )
            while next_log <= items:
                next_log += _LOG_EVERY

    log.info("consensus phase=suggestions")
    resolved = resolve_open_suggestions(session, settings)
    session.commit()
    log.info(
        "consensus phase=suggestions done resolved=%s elapsed=%.2f",
        resolved,
        time.perf_counter() - clock,
    )
    # Confirmation commits already landed in the recompute chunks. Persist the
    # watermark before corpus maintenance so a later timeout does not replay
    # the same papers on the next hourly run.
    _save_watermark(session, mark)
    session.commit()
    log.info("consensus phase=watermark saved elapsed=%.2f", time.perf_counter() - clock)

    from publicpapers.checks.code_links import recheck_code_links
    from publicpapers.discovery import backfill_paper_abstracts, refill_question_pool, repair_garbled_units

    log.info("consensus phase=recheck_code_links")
    recheck_code_links(session)
    log.info(
        "consensus phase=recheck_code_links done elapsed=%.2f",
        time.perf_counter() - clock,
    )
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
    log.info("consensus phase=maintenance")
    try:
        from publicpapers.jobs.maintenance import (
            CONSENSUS_SKIP_AFTER_SECONDS,
            budget_seconds,
            run_maintenance,
        )

        consensus_elapsed = time.perf_counter() - clock
        if consensus_elapsed > CONSENSUS_SKIP_AFTER_SECONDS:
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
                budget_seconds=budget_seconds(settings),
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
    if citation_limit > 0:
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
    try:
        from publicpapers.quality import farming_signals, refresh_contributor_quality
        from publicpapers.service import utcnow as quality_now

        moment = quality_now()
        refreshed = refresh_contributor_quality(session, settings, moment)
        session.commit()
        flagged = farming_signals(session, settings, moment)
        log.info("consensus quality refreshed=%s farming_signals=%s", refreshed, len(flagged))
    except Exception as exc:
        session.rollback()
        log.warning("quality refresh skipped: %s", type(exc).__name__)
    elapsed = time.perf_counter() - clock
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
        return list(session.scalars(public_items))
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
    return list(session.scalars(touched.union(voted)))


def _watermark(session: Session):
    from publicpapers.service import as_utc

    row = session.get(JobWatermark, WATERMARK)
    if row is None:
        return None
    return as_utc(row.completed_at)


def _save_watermark(session: Session, mark) -> None:
    row = session.get(JobWatermark, WATERMARK)
    if row is None:
        session.add(JobWatermark(name=WATERMARK, completed_at=mark))
    else:
        row.completed_at = mark


if __name__ == "__main__":
    raise SystemExit(main())
