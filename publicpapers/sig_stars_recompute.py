"""Preview sig_stars labels after asterisk-marker normalization.

The dry run finds stored submissions whose stars or legend keys still use a
non-ASCII asterisk, recomputes the server label with the current logic, and
reports how many labels change. It also reports whether any affected item is
currently confirmed as a flag. Nothing is written.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.runner import run_check
from publicpapers.checks.stars import has_non_ascii_asterisk
from publicpapers.labels import FLAG_LABELS
from publicpapers.models import Item, Submission
from publicpapers.service import _bundle_extraction, _pack_rows


def _legend_markers(legend: object) -> list[str]:
    if isinstance(legend, dict):
        return [str(marker) for marker in legend]
    if isinstance(legend, list):
        markers = []
        for row in legend:
            if isinstance(row, dict):
                markers.append(str(row.get("marker") or ""))
            elif isinstance(row, str):
                markers.append(row)
        return markers
    if isinstance(legend, str):
        return [legend]
    return []


def submission_has_non_ascii_star_markers(extraction: object) -> bool:
    if not isinstance(extraction, dict):
        return False
    for payload in _bundle_extraction(extraction):
        if str(payload.get("check") or "") != "sig_stars":
            continue
        if has_non_ascii_asterisk(str(payload.get("stars") or "")):
            return True
        if any(has_non_ascii_asterisk(marker) for marker in _legend_markers(payload.get("legend"))):
            return True
    return False


def _recomputed_label(submission: Submission, item: Item) -> str | None:
    payloads = _bundle_extraction(submission.extraction if isinstance(submission.extraction, dict) else {})
    if not payloads:
        return None
    evaluated = []
    try:
        for payload in payloads:
            normalized = normalize_extraction(payload, item.kind)
            label, evidence = run_check(
                normalized,
                item_kind=item.kind,
                quote=submission.quote,
                item_text=item.text,
            )
            evaluated.append(
                {
                    "check": str(normalized.get("check") or ""),
                    "label": label,
                    "evidence": evidence,
                    "fingerprint": "",
                    "normalized": normalized,
                }
            )
    except ExtractionError:
        return None
    if not evaluated:
        return None
    label, _evidence, _digest, _stored = _pack_rows(evaluated)
    return label


def preview_sig_stars_recompute(session: Session) -> dict:
    """Recompute matching submissions in memory. The session is not flushed."""
    rows = list(session.scalars(select(Submission).where(Submission.voided_at.is_(None))))
    matched = 0
    changed = 0
    skipped = 0
    changes: list[dict] = []
    affected_item_ids: set[str] = set()
    for submission in rows:
        if not submission_has_non_ascii_star_markers(submission.extraction):
            continue
        matched += 1
        item = session.get(Item, submission.item_id)
        if item is None:
            skipped += 1
            continue
        new_label = _recomputed_label(submission, item)
        if new_label is None:
            skipped += 1
            continue
        affected_item_ids.add(item.id)
        if new_label != submission.server_label:
            changed += 1
            changes.append(
                {
                    "submission_id": submission.id,
                    "item_id": item.id,
                    "from": submission.server_label,
                    "to": new_label,
                }
            )
    confirmed_flags: list[dict] = []
    for item_id in sorted(affected_item_ids):
        item = session.get(Item, item_id)
        if item is None or item.confirmed_at is None or not item.confirmed_label:
            continue
        if item.confirmed_label in FLAG_LABELS:
            confirmed_flags.append({"item_id": item.id, "label": item.confirmed_label})
    return {
        "matched": matched,
        "changed": changed,
        "skipped": skipped,
        "affected_items": len(affected_item_ids),
        "confirmed_flag_items": confirmed_flags,
        "changes": changes,
    }
