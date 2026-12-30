"""Batched, checkpointed ingest. A failed batch is safe to run again."""

from __future__ import annotations

from collections.abc import Callable, Iterator

from sqlalchemy.orm import Session

from publicpapers.config import Settings
from publicpapers.corpus.checkpoint import load_checkpoint, save_checkpoint
from publicpapers.corpus.metadata import enrich_drafts
from publicpapers.corpus.records import CorpusDraft
from publicpapers.corpus.store import accept_draft, find_existing
from publicpapers.storage import Storage

Known = Callable[..., bool]


class BatchSource:
    """Yields (cursor_after_batch, drafts). `known` skips work already indexed."""

    name: str

    def batches(self, cursor: str, known: Known | None = None) -> Iterator[tuple[str, list[CorpusDraft]]]:
        raise NotImplementedError


def run_source(
    session: Session,
    storage: Storage,
    source: BatchSource,
    *,
    settings: Settings,
    mode: str,
    limit: int,
    require_checkable: bool,
    enrich,
) -> dict:
    """Store at most `limit` new indexed rows. Retracted rows are recorded and do not count."""
    if limit <= 0:
        checkpoint = load_checkpoint(session, source.name, mode)
        return {
            "source": source.name,
            "mode": mode,
            "stored": 0,
            "cumulative": checkpoint.stored,
            "cursor": checkpoint.cursor or "",
        }
    checkpoint = load_checkpoint(session, source.name, mode)
    seen = checkpoint.seen
    stored_total = checkpoint.stored
    stored_run = 0
    cursor = checkpoint.cursor or ""

    def known(*, doi=None, pmcid=None, pmid=None) -> bool:
        return find_existing(session, doi=doi, pmcid=pmcid, pmid=pmid) is not None

    # Close the checkpoint read so ingest does not sit idle across the next fetch.
    session.commit()
    for next_cursor, drafts in source.batches(cursor, known):
        # known() lookups during the fetch start a read transaction. End it
        # before writes so consensus is not waiting on a long corpus snapshot.
        session.commit()
        if enrich is not None and drafts:
            enrich(drafts)
        for draft in drafts:
            seen += 1
            outcome = accept_draft(
                session,
                storage,
                draft,
                settings=settings,
                require_checkable=require_checkable,
            )
            if outcome == "stored":
                stored_run += 1
                stored_total += 1
            draft.xml = None
            # One indexed row per commit. A long batch must not sit on locks
            # while consensus and assignment write the same database.
            session.commit()
        drafts.clear()
        cursor = next_cursor
        save_checkpoint(
            session,
            source.name,
            mode,
            cursor=cursor,
            seen=seen,
            stored=stored_total,
        )
        session.commit()
        print(
            f"corpus {mode} {source.name} batch={len(drafts)} "
            f"run={stored_run} cumulative={stored_total} cursor={cursor[:120]}",
            flush=True,
        )
        if stored_run >= limit:
            break
    return {"source": source.name, "mode": mode, "stored": stored_run, "cumulative": stored_total, "cursor": cursor}


def enrich_with(http, contact: str):
    def _enrich(drafts: list[CorpusDraft]) -> None:
        enrich_drafts(http, drafts, contact=contact)

    return _enrich
