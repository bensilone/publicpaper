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

from sqlalchemy import select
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


def restore_dropped_etal(
    session: Session,
    storage: Storage,
    settings: Settings,
    *,
    dry_run: bool = False,
) -> dict:
    """Re-read snapshots, restore et al., and correct affected mismatch rows."""
    papers = list(
        session.scalars(
            select(Paper).where(
                Paper.source != "calibration",
                Paper.storage_key != "",
            )
        )
    )
    items_updated = 0
    submissions_corrected = 0
    papers_scanned = 0
    papers_without_snapshot = 0
    skipped_unpaired = 0
    touched_items: set[str] = set()
    planned_text: dict[str, str] = {}

    for paper in papers:
        raw = snapshot_bytes(storage, paper)
        if not raw:
            papers_without_snapshot += 1
            continue
        papers_scanned += 1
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
        skipped_unpaired += unpaired
        for item in stored:
            new_text = paired.get(item.id)
            if not new_text:
                continue
            planned_text[item.id] = new_text
            if _norm(new_text) != _norm(item.text or ""):
                items_updated += 1
                if not dry_run:
                    item.text = new_text

    rows = list(
        session.scalars(
            select(Submission).where(
                Submission.server_label == REFERENCE_METADATA_MISMATCH,
                Submission.voided_at.is_(None),
            )
        )
    )
    now = utcnow()
    for row in rows:
        extraction = row.extraction if isinstance(row.extraction, dict) else {}
        if extraction.get("check") != "reference":
            continue
        evidence = dict(row.server_evidence or {})
        if evidence.get("title_matches") is not True:
            continue
        if evidence.get("year_matches") is False or evidence.get("doi_matches") is False:
            continue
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
        submissions_corrected += 1
        touched_items.add(item.id)
        if dry_run:
            continue
        row.server_label = CONSISTENT
        row.server_evidence = new_evidence
        row.touched_at = now

    if not dry_run:
        session.flush()
        for item_id in touched_items:
            item = session.get(Item, item_id)
            if item is not None:
                recompute_item(session, storage, item, settings, now)

    result = {
        "dry_run": dry_run,
        "papers_scanned": papers_scanned,
        "papers_without_snapshot": papers_without_snapshot,
        "items_updated": items_updated,
        "submissions_corrected": submissions_corrected,
        "skipped_unpaired": skipped_unpaired,
    }
    logger.info(
        "restore_dropped_etal dry_run=%s papers_scanned=%s items_updated=%s submissions_corrected=%s",
        dry_run,
        papers_scanned,
        items_updated,
        submissions_corrected,
    )
    return result
