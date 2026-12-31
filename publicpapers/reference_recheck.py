"""Re-check stored references with the OpenAlex reference checker.

Dry-run reports how many stored titles look cut at 60 characters. The apply
path sends each paper's references in lists of at most 100, one list at a
time, and rewrites submission outcomes. ``not_found`` never becomes a
mismatch. This module is not run on web startup.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.runner import run_check
from publicpapers.fingerprint import fingerprint
from publicpapers.intake.fetch import UpstreamError
from publicpapers.models import Item, Submission
from publicpapers.reference_check import MAX_BATCH, prepare_reference_text
from publicpapers.resolver import WorkResolver
from publicpapers.service import recompute_item, utcnow


def title_looks_truncated(title: object, item_text: str) -> bool:
    """True when a stored title is 60 characters and the item text is longer."""
    if not isinstance(title, str):
        return False
    printed = " ".join(title.split())
    full = " ".join((item_text or "").split())
    if len(printed) != 60:
        return False
    return len(full) > 60


def _reference_items(session: Session, item_ids: list[str] | None = None) -> list[Item]:
    stmt = select(Item).where(Item.kind == "reference", Item.retired_at.is_(None))
    items = list(session.scalars(stmt))
    if not item_ids:
        return items
    wanted = [token.strip() for token in item_ids if isinstance(token, str) and token.strip()]
    if not wanted:
        return items
    matched: list[Item] = []
    seen: set[str] = set()
    for token in wanted:
        exact = [item for item in items if item.id == token]
        hits = exact or [item for item in items if item.id.startswith(token)]
        if len(hits) != 1:
            continue
        item = hits[0]
        if item.id not in seen:
            seen.add(item.id)
            matched.append(item)
    return matched


def preview_reference_recheck(session: Session, item_ids: list[str] | None = None) -> dict:
    items = _reference_items(session, item_ids)
    submissions = list(
        session.scalars(
            select(Submission).where(Submission.voided_at.is_(None))
        )
    )
    by_item = {item.id: item for item in items}
    truncated_titles = 0
    truncated_items = 0
    seen_items: set[str] = set()
    reference_submissions = 0
    for submission in submissions:
        item = by_item.get(submission.item_id)
        if item is None:
            continue
        reference_submissions += 1
        extraction = submission.extraction if isinstance(submission.extraction, dict) else {}
        title = extraction.get("title")
        if title_looks_truncated(title, item.text):
            truncated_titles += 1
            if item.id not in seen_items:
                seen_items.add(item.id)
                truncated_items += 1
    return {
        "reference_items": len(items),
        "reference_submissions": reference_submissions,
        "titles_cut_at_60": truncated_titles,
        "items_with_title_cut_at_60": truncated_items,
        "batch_size": MAX_BATCH,
    }


def recheck_references(
    session: Session,
    storage,
    settings,
    resolver: WorkResolver,
    *,
    dry_run: bool = True,
    item_ids: list[str] | None = None,
) -> dict:
    preview = preview_reference_recheck(session, item_ids=item_ids)
    if dry_run:
        preview["changed"] = 0
        preview["checked"] = 0
        return preview
    items = _reference_items(session, item_ids)
    by_paper: dict[str, list[Item]] = {}
    for item in items:
        by_paper.setdefault(item.paper_id, []).append(item)
    checked = 0
    changed = 0
    item_ids: set[str] = set()
    for paper_items in by_paper.values():
        paper_items.sort(key=lambda row: row.position)
        texts = [prepare_reference_text(item.text) for item in paper_items]
        checker = getattr(resolver, "check_references", None)
        if callable(checker):
            checker([text for text in texts if text])
        for item in paper_items:
            submissions = list(
                session.scalars(
                    select(Submission).where(
                        Submission.item_id == item.id,
                        Submission.voided_at.is_(None),
                    )
                )
            )
            for submission in submissions:
                if not isinstance(submission.extraction, dict):
                    continue
                try:
                    normalized = normalize_extraction(submission.extraction, item.kind)
                    work = resolver.resolve(normalized, citation=item.text)
                    label, evidence = run_check(
                        normalized,
                        item_kind=item.kind,
                        work=work,
                        quote=submission.quote,
                        item_text=item.text,
                    )
                except (ExtractionError, UpstreamError):
                    continue
                checked += 1
                digest = fingerprint(normalized, item.kind)
                previous = submission.server_label
                if label == previous and digest == submission.fingerprint and evidence == submission.server_evidence:
                    continue
                submission.server_label = label
                submission.server_evidence = evidence
                submission.fingerprint = digest
                submission.touched_at = utcnow()
                changed += 1
                item_ids.add(item.id)
        session.commit()
    now = utcnow()
    for item_id in item_ids:
        item = session.get(Item, item_id)
        if item is not None:
            recompute_item(session, storage, item, settings, now)
    session.commit()
    preview["changed"] = changed
    preview["checked"] = checked
    return preview
