"""Dry-run and apply the reference note and false-flag rules.

The dry run re-evaluates confirmed reference flags and lists the items whose
confirmed label would change. It writes nothing. ``--apply`` re-evaluates
only those items. This module is not run on web startup.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.runner import run_check
from publicpapers.fingerprint import fingerprint
from publicpapers.intake.fetch import UpstreamError
from publicpapers.labels import (
    FLAG_LABELS,
    REFERENCE_METADATA_MISMATCH,
    REFERENCE_UNRESOLVED,
    RETRACTED_CITATION,
)
from publicpapers.models import Item, Submission
from publicpapers.reference_check import prepare_reference_text
from publicpapers.resolver import WorkResolver
from publicpapers.service import recompute_item, utcnow

REFERENCE_FLAG_LABELS = frozenset(
    {
        REFERENCE_METADATA_MISMATCH,
        REFERENCE_UNRESOLVED,
        RETRACTED_CITATION,
    }
)


def _confirmed_reference_flags(session: Session, item_ids: list[str] | None = None) -> list[Item]:
    stmt = select(Item).where(
        Item.kind == "reference",
        Item.retired_at.is_(None),
        Item.confirmed_at.is_not(None),
        Item.confirmed_label.in_(tuple(sorted(REFERENCE_FLAG_LABELS))),
    )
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


def _evaluate_item(session: Session, resolver: WorkResolver, item: Item) -> dict | None:
    """Re-run stored reference submissions. Returns the label the item would confirm."""
    submissions = list(
        session.scalars(
            select(Submission).where(
                Submission.item_id == item.id,
                Submission.voided_at.is_(None),
            )
        )
    )
    labels: list[str] = []
    changed_submissions = 0
    checked = 0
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
        labels.append(label)
        if (
            label != submission.server_label
            or digest != submission.fingerprint
            or evidence != submission.server_evidence
        ):
            changed_submissions += 1
    if not labels:
        return None
    # The item stays a flag only when a re-evaluated submission is still a flag
    # and no clean result replaced it. Report the label the current checker
    # would store for the confirmed finding.
    new_label = item.confirmed_label
    unique = list(dict.fromkeys(labels))
    if len(unique) == 1:
        new_label = unique[0]
    elif any(label not in FLAG_LABELS for label in unique):
        clean = [label for label in unique if label not in FLAG_LABELS]
        new_label = clean[0]
    return {
        "item_id": item.id,
        "from": item.confirmed_label,
        "to": new_label,
        "checked": checked,
        "changed_submissions": changed_submissions,
        "would_change": new_label != item.confirmed_label,
    }


def preview_reference_note_recheck(
    session: Session,
    resolver: WorkResolver,
    item_ids: list[str] | None = None,
) -> dict:
    """List confirmed reference flags whose label would change. Writes nothing."""
    items = _confirmed_reference_flags(session, item_ids)
    changes: list[dict] = []
    checked = 0
    for item in items:
        row = _evaluate_item(session, resolver, item)
        if row is None:
            continue
        checked += row["checked"]
        if row["would_change"]:
            changes.append(row)
    return {
        "confirmed_reference_flags": len(items),
        "checked": checked,
        "would_change": len(changes),
        "changes": changes,
        "changed": 0,
    }


def recheck_reference_notes(
    session: Session,
    storage,
    settings,
    resolver: WorkResolver,
    *,
    dry_run: bool = True,
    item_ids: list[str] | None = None,
) -> dict:
    preview = preview_reference_note_recheck(session, resolver, item_ids=item_ids)
    if dry_run:
        return preview
    changed_items = [row["item_id"] for row in preview["changes"]]
    if not changed_items:
        return preview
    items = _confirmed_reference_flags(session, changed_items)
    by_paper: dict[str, list[Item]] = {}
    for item in items:
        by_paper.setdefault(item.paper_id, []).append(item)
    checked = 0
    changed = 0
    touched: set[str] = set()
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
                if (
                    label == submission.server_label
                    and digest == submission.fingerprint
                    and evidence == submission.server_evidence
                ):
                    continue
                submission.server_label = label
                submission.server_evidence = evidence
                submission.fingerprint = digest
                submission.touched_at = utcnow()
                changed += 1
                touched.add(item.id)
        session.commit()
    now = utcnow()
    for item_id in touched:
        item = session.get(Item, item_id)
        if item is not None:
            recompute_item(session, storage, item, settings, now)
    session.commit()
    preview["checked"] = checked
    preview["changed"] = changed
    return preview
