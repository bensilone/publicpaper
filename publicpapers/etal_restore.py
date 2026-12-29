"""Restore dropped et-al markers and re-check affected reference results.

JATS stores a shortened author list as an empty <etal/> tag. Older item
text omitted that marker, so a correct citation was stored as
reference_metadata_mismatch. This job re-reads stored snapshots, puts
"et al." back on those reference items, and re-checks the stored
comparisons. A second run changes nothing. Dry-run reports counts and
writes nothing. Trust weights, thresholds, and contributor-point rules
are not changed here. Consensus is recomputed only for items whose
stored labels change, which can change confirmation the same way any
other corrected result would.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass

from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.references import (
    ResolvedWork,
    citation_has_et_al,
    reference_result,
    strip_et_al_markers,
)
from publicpapers.config import Settings
from publicpapers.context import snapshot_bytes
from publicpapers.intake.jats import parse_jats
from publicpapers.labels import CONSISTENT, REFERENCE_METADATA_MISMATCH
from publicpapers.models import Item, Paper, Submission
from publicpapers.service import recompute_item, utcnow
from publicpapers.storage import Storage

logger = logging.getLogger("publicpapers")

_SPACE = re.compile(r"\s+")


def _norm(value: str) -> str:
    return _SPACE.sub(" ", value or "").strip()


def _same_citation(left: str, right: str) -> bool:
    return strip_et_al_markers(left) == strip_et_al_markers(right) and bool(
        strip_et_al_markers(left)
    )


def _work_from_evidence(evidence: dict) -> ResolvedWork | None:
    authors = evidence.get("record_authors")
    if not isinstance(authors, list):
        return None
    year = evidence.get("record_year")
    if year is None:
        year = evidence.get("cited_work_year")
    try:
        year_i = int(year) if year is not None else None
    except (TypeError, ValueError):
        year_i = None
    title = evidence.get("record_title")
    doi = evidence.get("doi")
    return ResolvedWork(
        found=True,
        doi=str(doi) if doi else None,
        title=str(title) if title else None,
        authors=[str(name) for name in authors if str(name).strip()],
        year=year_i,
        retracted=bool(evidence.get("retracted")),
        source=str(evidence.get("source") or ""),
        years=[year_i] if year_i is not None else [],
    )


def _parsed_references(raw: bytes) -> list[str]:
    try:
        parsed = parse_jats(raw)
    except ValueError:
        return []
    return [item.text for item in parsed.items if item.kind == "reference"]


def _pair_reference_texts(stored: list[Item], parsed: list[str]) -> tuple[dict[str, str], int]:
    """Map stored reference items to newly parsed text when only et al. changed.

    Returns the planned text by item id and how many stored items found no
    matching parsed reference. Exact matches are paired first, in order, so a
    repeated citation that lost "et al." cannot take the parsed text of an
    identical citation that is stored unchanged.
    """
    planned: dict[str, str] = {}
    unused = list(parsed)
    matched: dict[str, str] = {}
    pending: list[Item] = []
    for item in stored:
        current = item.text or ""
        match_at = next(
            (index for index, text in enumerate(unused) if _norm(text) == _norm(current)),
            None,
        )
        if match_at is None:
            pending.append(item)
            continue
        matched[item.id] = unused.pop(match_at)
    unpaired = 0
    for item in pending:
        current = item.text or ""
        match_at = next(
            (index for index, text in enumerate(unused) if _same_citation(current, text)),
            None,
        )
        if match_at is None:
            unpaired += 1
            continue
        matched[item.id] = unused.pop(match_at)
    for item in stored:
        if item.id not in matched:
            continue
        current = item.text or ""
        new_text = matched[item.id]
        if _norm(new_text) != _norm(current) and citation_has_et_al(new_text):
            planned[item.id] = new_text
        elif citation_has_et_al(current) or citation_has_et_al(new_text):
            planned[item.id] = current if citation_has_et_al(current) else new_text
    return planned, unpaired


@dataclass
class _Counts:
    papers_scanned: int = 0
    papers_without_snapshot: int = 0
    items_updated: int = 0
    submissions_corrected: int = 0
    skipped_unpaired: int = 0
    items_recomputed: int = 0


def _plan_paper(
    session: Session, storage: Storage, paper: Paper, counts: _Counts
) -> tuple[dict[str, str], list[Item]]:
    """Restored text by item id for one paper, and its stored reference items."""
    raw = snapshot_bytes(storage, paper)
    if not raw:
        counts.papers_without_snapshot += 1
        return {}, []
    counts.papers_scanned += 1
    parsed = _parsed_references(raw)
    stored = list(
        session.scalars(
            select(Item)
            .where(
                Item.paper_id == paper.id,
                Item.kind == "reference",
                Item.is_hidden_test.is_(False),
            )
            .order_by(Item.position, Item.id)
        )
    )
    paired, unpaired = _pair_reference_texts(stored, parsed)
    counts.skipped_unpaired += unpaired
    planned: dict[str, str] = {}
    for item in stored:
        new_text = paired.get(item.id)
        if not new_text:
            continue
        planned[item.id] = new_text
        if _norm(new_text) != _norm(item.text or ""):
            counts.items_updated += 1
    return planned, stored


def _corrections(
    session: Session,
    rows: list[Submission],
    planned_text: dict[str, str],
    items: dict[str, Item],
) -> list[tuple[Submission, Item, dict]]:
    """Mismatch rows that become consistent once the restored citation is used."""
    found: list[tuple[Submission, Item, dict]] = []
    for row in rows:
        extraction = row.extraction if isinstance(row.extraction, dict) else {}
        if extraction.get("check") != "reference":
            continue
        evidence = dict(row.server_evidence or {})
        if evidence.get("title_matches") is not True:
            continue
        if evidence.get("year_matches") is False or evidence.get("doi_matches") is False:
            continue
        item = items.get(row.item_id)
        if item is None:
            item = session.get(Item, row.item_id)
        if item is None or item.is_hidden_test:
            continue
        citation = planned_text.get(item.id, item.text)
        printed = extraction.get("authors") or []
        if not citation_has_et_al(printed, row.quote, citation):
            continue
        work = _work_from_evidence(evidence)
        if work is None or not work.authors:
            continue
        try:
            label, new_evidence = reference_result(
                extraction,
                work,
                quote=row.quote,
                citation=citation,
            )
        except ExtractionError:
            logger.warning("restore_dropped_etal skipped submission=%s", row.id)
            continue
        if label != CONSISTENT:
            continue
        found.append((row, item, new_evidence))
    return found


def _mismatch_rows(session: Session, item_ids: list[str] | None = None) -> list[Submission]:
    query = select(Submission).where(
        Submission.server_label == REFERENCE_METADATA_MISMATCH,
        Submission.voided_at.is_(None),
    )
    if item_ids is not None:
        if not item_ids:
            return []
        query = query.where(Submission.item_id.in_(item_ids))
    return list(session.scalars(query))


def _result(counts: _Counts, *, dry_run: bool) -> dict:
    result = {
        "dry_run": dry_run,
        "papers_scanned": counts.papers_scanned,
        "papers_without_snapshot": counts.papers_without_snapshot,
        "items_updated": counts.items_updated,
        "submissions_corrected": counts.submissions_corrected,
        "skipped_unpaired": counts.skipped_unpaired,
        "items_recomputed": counts.items_recomputed,
    }
    logger.info(
        "restore_dropped_etal dry_run=%s papers_scanned=%s items_updated=%s submissions_corrected=%s",
        dry_run,
        counts.papers_scanned,
        counts.items_updated,
        counts.submissions_corrected,
    )
    return result


def restore_dropped_etal(
    session: Session,
    storage: Storage,
    settings: Settings,
    *,
    dry_run: bool = False,
) -> dict:
    """Re-read snapshots, restore et al., and correct affected mismatch rows.

    Dry run only: it reports counts and changes nothing. The apply path is
    restore_dropped_etal_batched, which commits in small batches.
    """
    if not dry_run:
        raise ValueError("use restore_dropped_etal_batched to apply")
    papers = list(
        session.scalars(
            select(Paper).where(
                Paper.source != "calibration",
                Paper.storage_key != "",
            )
        )
    )
    counts = _Counts()
    planned_text: dict[str, str] = {}
    for paper in papers:
        planned, _stored = _plan_paper(session, storage, paper, counts)
        planned_text.update(planned)
    found = _corrections(session, _mismatch_rows(session), planned_text, {})
    counts.submissions_corrected = len(found)
    return _result(counts, dry_run=True)


def _set_batch_timeouts(session: Session) -> None:
    if session.get_bind().dialect.name != "postgresql":
        return
    session.execute(text("SET LOCAL lock_timeout = '3s'"))
    session.execute(text("SET LOCAL statement_timeout = '60s'"))


def _is_retryable(exc: OperationalError) -> bool:
    message = str(exc).lower()
    return "lock timeout" in message or "deadlock" in message


def restore_dropped_etal_batched(
    session: Session,
    storage: Storage,
    settings: Settings,
    *,
    batch_size: int = 50,
    sleep_seconds: float = 1.0,
    progress=None,
) -> dict:
    """Apply the restore in short transactions of batch_size papers each.

    Each batch re-reads its papers' snapshots, writes the restored reference
    text, corrects mismatch rows that become consistent, recomputes consensus
    for the items whose rows changed, and commits. Each batch is one
    transaction, so an interruption leaves no half-applied batch. A rerun
    skips text that is already restored and rows that are already consistent,
    so the end state matches one full run and a second full run changes
    nothing.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    paper_ids = list(
        session.scalars(
            select(Paper.id)
            .where(Paper.source != "calibration", Paper.storage_key != "")
            .order_by(Paper.id)
        )
    )
    session.rollback()
    counts = _Counts()
    batches = 0
    for start in range(0, len(paper_ids), batch_size):
        chunk = paper_ids[start : start + batch_size]
        for attempt in range(5):
            batch_counts = _Counts()
            try:
                _apply_batch(session, storage, settings, chunk, batch_counts)
                session.commit()
                break
            except OperationalError as exc:
                session.rollback()
                if attempt == 4 or not _is_retryable(exc):
                    raise
                logger.warning("restore_dropped_etal batch retry after %s", type(exc).__name__)
                time.sleep(5.0 * (attempt + 1))
        for name in vars(batch_counts):
            setattr(counts, name, getattr(counts, name) + getattr(batch_counts, name))
        batches += 1
        if progress is not None:
            progress(batches, min(start + batch_size, len(paper_ids)), len(paper_ids), counts)
        session.rollback()
        if sleep_seconds > 0 and start + batch_size < len(paper_ids):
            time.sleep(sleep_seconds)
    result = _result(counts, dry_run=False)
    result["batches"] = batches
    return result


def _apply_batch(
    session: Session,
    storage: Storage,
    settings: Settings,
    paper_ids: list[str],
    counts: _Counts,
) -> None:
    _set_batch_timeouts(session)
    now = utcnow()
    planned_text: dict[str, str] = {}
    stored_by_id: dict[str, Item] = {}
    for paper in session.scalars(select(Paper).where(Paper.id.in_(paper_ids))):
        planned, stored = _plan_paper(session, storage, paper, counts)
        planned_text.update(planned)
        for item in stored:
            stored_by_id[item.id] = item
    for item_id, new_text in planned_text.items():
        item = stored_by_id[item_id]
        if _norm(new_text) != _norm(item.text or ""):
            item.text = new_text
    touched: set[str] = set()
    rows = _mismatch_rows(session, list(stored_by_id))
    for row, item, new_evidence in _corrections(session, rows, planned_text, stored_by_id):
        row.server_label = CONSISTENT
        row.server_evidence = new_evidence
        row.touched_at = now
        touched.add(item.id)
        counts.submissions_corrected += 1
    session.flush()
    for item_id in sorted(touched):
        item = session.get(Item, item_id)
        if item is not None:
            recompute_item(session, storage, item, settings, now)
            counts.items_recomputed += 1
    session.flush()
