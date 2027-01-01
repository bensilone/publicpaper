"""Rebuild or retire stored items whose text is incomplete.

Dry-run is the default. Automatic in-place repair is limited to items with
no submissions, so existing quotes stay valid for audit. Replacements are
matched by content, never by item position. A second run changes nothing.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from publicpapers.checks.references import fold_text, norm_doi
from publicpapers.context import snapshot_bytes
from publicpapers.intake.jats import parse_jats, reference_title_words
from publicpapers.item_quality import incomplete_reason
from publicpapers.models import Item, Lease, Paper, Submission
from publicpapers.service import recompute_paper, utcnow
from publicpapers.storage import Storage

logger = logging.getLogger("publicpapers")

_DOI = re.compile(r"\b(?:doi:\s*)?(10\.\d{4,9}/\S+)", re.I)
_YEAR = re.compile(r"\b(?:1[6-9]\d{2}|20\d{2})\b")
_TABLE_LABEL = re.compile(r"\b(?:table|tab\.?)\s*(\d+[A-Za-z]?)\b", re.I)
_AUTHOR_TOKEN = re.compile(r"\b[A-Z][A-Za-z'’-]{2,}\b")
_AUTHOR_STOP = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "table",
    "figure",
    "journal",
    "university",
    "press",
    "nature",
    "science",
    "lancet",
}


@dataclass
class RebuildPreview:
    item_id: str
    kind: str
    old_text: str
    new_text: str


@dataclass
class RepairCounts:
    scanned: int = 0
    incomplete: int = 0
    rebuilt: int = 0
    retired: int = 0
    skipped_submitted: int = 0
    skipped_unmatched: int = 0
    leases_released: int = 0
    papers_recomputed: int = 0
    reasons: dict[str, int] = field(default_factory=dict)
    rebuilds: list[RebuildPreview] = field(default_factory=list)


def _release_open_leases(session: Session, item_id: str, now) -> int:
    released = 0
    rows = session.scalars(
        select(Lease).where(
            Lease.item_id == item_id,
            Lease.submitted_at.is_(None),
            Lease.released_at.is_(None),
        )
    )
    for lease in rows:
        lease.released_at = now
        lease.release_reason = lease.release_reason or "cannot_process"
        released += 1
    return released


def _dois(text: str) -> set[str]:
    found: set[str] = set()
    for match in _DOI.finditer(text or ""):
        doi = norm_doi(match.group(1).rstrip(" .,)"))
        if doi:
            found.add(doi)
    return found


def _years(text: str) -> set[str]:
    return set(_YEAR.findall(text or ""))


def _title_words(text: str) -> set[str]:
    return {fold_text(word) for word in reference_title_words(text or "") if word}


def _author_tokens(text: str) -> set[str]:
    head = text or ""
    year = _YEAR.search(head)
    if year is not None:
        head = head[: year.start()]
    tokens = set()
    for match in _AUTHOR_TOKEN.finditer(head):
        token = fold_text(match.group(0))
        if token and token not in _AUTHOR_STOP:
            tokens.add(token)
    return tokens


def _table_labels(text: str) -> set[str]:
    return {match.group(1).casefold() for match in _TABLE_LABEL.finditer(text or "")}


def _reference_matches(stored: str, candidate: str) -> bool:
    stored_dois = _dois(stored)
    candidate_dois = _dois(candidate)
    if stored_dois:
        return bool(stored_dois & candidate_dois)
    stored_years = _years(stored)
    candidate_years = _years(candidate)
    if stored_years and not (stored_years & candidate_years):
        return False
    stored_authors = _author_tokens(stored)
    candidate_authors = _author_tokens(candidate)
    author_overlap = stored_authors & candidate_authors
    stored_titles = _title_words(stored)
    candidate_titles = _title_words(candidate)
    title_overlap = stored_titles & candidate_titles
    if stored_authors and not author_overlap:
        return False
    if stored_titles:
        needed = 2 if len(stored_titles) >= 2 else 1
        if len(title_overlap) < needed:
            return False
    if not stored_dois and not stored_years and not stored_authors and not stored_titles:
        return False
    return bool(author_overlap or title_overlap or (stored_years and stored_years & candidate_years))


def _table_matches(stored: str, candidate: str) -> bool:
    stored_labels = _table_labels(stored)
    candidate_labels = _table_labels(candidate)
    if not stored_labels or not candidate_labels:
        return False
    return bool(stored_labels & candidate_labels) and stored_labels <= candidate_labels


def _statistic_matches(stored: str, candidate: str) -> bool:
    left = fold_text(stored or "")
    right = fold_text(candidate or "")
    if not left or not right:
        return False
    compact_left = re.sub(r"\s+", " ", left).strip()
    compact_right = re.sub(r"\s+", " ", right).strip()
    stem = compact_left.rstrip(" .")
    if len(stem) >= 12 and stem in compact_right:
        return True
    stored_tokens = {token for token in re.findall(r"[a-z0-9.]+", compact_left) if len(token) > 1}
    candidate_tokens = {token for token in re.findall(r"[a-z0-9.]+", compact_right) if len(token) > 1}
    if not stored_tokens:
        return False
    return stored_tokens <= candidate_tokens and len(stored_tokens) >= 3


def _content_matches(kind: str, stored: str, candidate: str) -> bool:
    if kind == "reference":
        return _reference_matches(stored, candidate)
    if kind == "table":
        return _table_matches(stored, candidate)
    if kind == "statistic":
        return _statistic_matches(stored, candidate)
    stored_fold = fold_text(stored or "")
    candidate_fold = fold_text(candidate or "")
    return bool(stored_fold) and stored_fold in candidate_fold


def _rebuilt_text(
    item: Item,
    parsed_items: list,
    live_texts: set[str],
) -> str | None:
    """Return one confident content match, or None when the match is not unique."""
    stored = (item.text or "").strip()
    matches: list[str] = []
    for row in parsed_items:
        if row.kind != item.kind:
            continue
        candidate = (row.text or "").strip()
        if not candidate or incomplete_reason(item.kind, candidate) is not None:
            continue
        if candidate == stored:
            continue
        if not _content_matches(item.kind, stored, candidate):
            continue
        if candidate in live_texts:
            continue
        if candidate not in matches:
            matches.append(candidate)
    if len(matches) != 1:
        return None
    return matches[0]


def repair_incomplete_items(
    session: Session,
    storage: Storage | None,
    *,
    dry_run: bool = True,
    batch_size: int = 50,
    limit: int | None = None,
) -> RepairCounts:
    """Scan public items. Dry-run writes nothing."""
    counts = RepairCounts()
    batch_size = max(1, int(batch_size or 50))
    stmt = (
        select(Item)
        .where(Item.is_hidden_test.is_(False), Item.retired_at.is_(None))
        .order_by(Item.id)
    )
    if limit is not None:
        stmt = stmt.limit(max(0, int(limit)))
    rows = list(session.scalars(stmt))
    submitted = set(session.scalars(select(Submission.item_id).distinct()))
    parsed_cache: dict[str, list] = {}
    live_by_paper: dict[str, set[str]] = {}
    touched_papers: set[str] = set()
    pending = 0
    now = utcnow()

    for item in rows:
        counts.scanned += 1
        reason = incomplete_reason(item.kind, item.text)
        if reason is None:
            continue
        counts.incomplete += 1
        counts.reasons[reason] = counts.reasons.get(reason, 0) + 1
        paper = session.get(Paper, item.paper_id)
        rebuilt = None
        if paper is not None:
            if paper.id not in parsed_cache:
                raw = snapshot_bytes(storage, paper)
                parsed_cache[paper.id] = parse_jats(raw).items if raw else []
            if paper.id not in live_by_paper:
                live_by_paper[paper.id] = {
                    (row.text or "").strip()
                    for row in session.scalars(
                        select(Item).where(
                            Item.paper_id == paper.id,
                            Item.retired_at.is_(None),
                        )
                    )
                }
            others = set(live_by_paper[paper.id])
            others.discard((item.text or "").strip())
            rebuilt = _rebuilt_text(item, parsed_cache[paper.id], others)
        has_submission = item.id in submitted
        if rebuilt and rebuilt != item.text and not has_submission:
            counts.rebuilt += 1
            counts.rebuilds.append(
                RebuildPreview(
                    item_id=item.id,
                    kind=item.kind,
                    old_text=item.text or "",
                    new_text=rebuilt,
                )
            )
            if paper is not None:
                live = live_by_paper.setdefault(paper.id, set())
                live.discard((item.text or "").strip())
                live.add(rebuilt)
            if not dry_run:
                item.text = rebuilt
                pending += 1
            continue
        if has_submission:
            counts.skipped_submitted += 1
            continue
        if rebuilt is None:
            counts.skipped_unmatched += 1
        counts.retired += 1
        if not dry_run:
            item.retired_at = now
            counts.leases_released += _release_open_leases(session, item.id, now)
            touched_papers.add(item.paper_id)
            pending += 1
        if not dry_run and pending >= batch_size:
            session.commit()
            pending = 0

    if dry_run:
        session.rollback()
        return counts
    if pending:
        session.commit()
    for paper_id in touched_papers:
        paper = session.get(Paper, paper_id)
        if paper is None:
            continue
        recompute_paper(session, paper, utcnow())
        counts.papers_recomputed += 1
    if touched_papers:
        session.commit()
    logger.info(
        "repair_incomplete scanned=%s incomplete=%s rebuilt=%s retired=%s skipped_submitted=%s",
        counts.scanned,
        counts.incomplete,
        counts.rebuilt,
        counts.retired,
        counts.skipped_submitted,
    )
    return counts
