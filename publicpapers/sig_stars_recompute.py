"""Recompute sig_stars labels after marker and legend repairs.

The dry run finds stored submissions whose stars or legend keys still use a
non-ASCII asterisk, or whose stored legend still has a threshold of at least
1 from a stripped percent. It recomputes the server label with the current
logic and reports how many labels change. It also reports whether any
affected item is currently confirmed as a flag. Nothing is written.

``--apply`` rewrites those stored server labels in small committed batches,
touches the submissions so the next consensus pass picks up the items, and
reports how many labels changed.
"""

from __future__ import annotations

import json
import logging
import time
from decimal import Decimal, InvalidOperation

from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.runner import run_check
from publicpapers.checks.stars import has_non_ascii_asterisk
from publicpapers.fingerprint import fingerprint
from publicpapers.labels import FLAG_LABELS
from publicpapers.models import Item, JobWatermark, Submission
from publicpapers.service import _bundle_extraction, _pack_rows, utcnow

logger = logging.getLogger("publicpapers")

_RETRY_WATERMARK = "cons_retry"
_DEFAULT_BATCH = 50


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


def _legend_alphas(legend: object) -> list[object]:
    if isinstance(legend, dict):
        return list(legend.values())
    if isinstance(legend, list):
        alphas = []
        for row in legend:
            if isinstance(row, dict):
                alphas.append(row.get("alpha"))
            else:
                alphas.append(row)
        return alphas
    return []


def legend_threshold_needs_repair(alpha: object) -> bool:
    """True when a stored cutoff is a stripped percent or is at least 1."""
    if alpha in (None, ""):
        return False
    text = str(alpha).strip()
    if text.endswith("%"):
        return True
    try:
        return Decimal(text) >= 1
    except (InvalidOperation, ValueError):
        return False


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


def submission_has_legend_threshold_to_repair(extraction: object) -> bool:
    if not isinstance(extraction, dict):
        return False
    for payload in _bundle_extraction(extraction):
        if str(payload.get("check") or "") != "sig_stars":
            continue
        if any(legend_threshold_needs_repair(alpha) for alpha in _legend_alphas(payload.get("legend"))):
            return True
    return False


def submission_needs_sig_stars_recompute(extraction: object) -> bool:
    return submission_has_non_ascii_star_markers(extraction) or submission_has_legend_threshold_to_repair(
        extraction
    )


def _recomputed_outcome(submission: Submission, item: Item) -> dict | None:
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
                    "fingerprint": fingerprint(normalized, item.kind),
                    "normalized": normalized,
                }
            )
    except ExtractionError:
        return None
    if not evaluated:
        return None
    label, evidence, digest, stored = _pack_rows(evaluated)
    return {
        "label": label,
        "evidence": evidence,
        "fingerprint": digest,
        "normalized": stored,
    }


def _matched_submission_ids(session: Session) -> list[str]:
    rows = list(session.scalars(select(Submission).where(Submission.voided_at.is_(None))))
    return [row.id for row in rows if submission_needs_sig_stars_recompute(row.extraction)]


def preview_sig_stars_recompute(session: Session) -> dict:
    """Recompute matching submissions in memory. The session is not flushed."""
    matched = 0
    changed = 0
    skipped = 0
    changes: list[dict] = []
    affected_item_ids: set[str] = set()
    for submission_id in _matched_submission_ids(session):
        matched += 1
        submission = session.get(Submission, submission_id)
        if submission is None:
            skipped += 1
            continue
        item = session.get(Item, submission.item_id)
        if item is None:
            skipped += 1
            continue
        outcome = _recomputed_outcome(submission, item)
        if outcome is None:
            skipped += 1
            continue
        affected_item_ids.add(item.id)
        if outcome["label"] != submission.server_label:
            changed += 1
            changes.append(
                {
                    "submission_id": submission.id,
                    "item_id": item.id,
                    "from": submission.server_label,
                    "to": outcome["label"],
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
        "queued_items": 0,
        "batches": 0,
    }


def _set_batch_timeouts(session: Session) -> None:
    if session.get_bind().dialect.name != "postgresql":
        return
    session.execute(text("SET LOCAL lock_timeout = '3s'"))
    session.execute(text("SET LOCAL statement_timeout = '60s'"))


def _is_retryable(exc: OperationalError) -> bool:
    message = str(exc).lower()
    return "lock timeout" in message or "deadlock" in message


def _queue_papers_for_consensus(session: Session, paper_ids: set[str]) -> None:
    """Add papers to the consensus retry list so the next pass recomputes them."""
    if not paper_ids:
        return
    row = session.get(JobWatermark, _RETRY_WATERMARK)
    existing: list[str] = []
    if row is not None and row.cursor:
        try:
            payload = json.loads(row.cursor)
        except json.JSONDecodeError:
            payload = []
        if isinstance(payload, list):
            existing = [str(paper_id) for paper_id in payload if paper_id]
    merged = list(dict.fromkeys([*existing, *sorted(paper_ids)]))
    cursor = json.dumps(merged, separators=(",", ":"))
    now = utcnow()
    if row is None:
        session.add(JobWatermark(name=_RETRY_WATERMARK, completed_at=now, cursor=cursor))
    else:
        row.cursor = cursor


def _apply_batch(session: Session, submission_ids: list[str]) -> dict:
    changed = 0
    rewritten = 0
    skipped = 0
    changes: list[dict] = []
    queued_item_ids: set[str] = set()
    queued_paper_ids: set[str] = set()
    now = utcnow()
    for submission_id in submission_ids:
        submission = session.get(Submission, submission_id)
        if submission is None or submission.voided_at is not None:
            skipped += 1
            continue
        if not submission_needs_sig_stars_recompute(submission.extraction):
            continue
        item = session.get(Item, submission.item_id)
        if item is None:
            skipped += 1
            continue
        outcome = _recomputed_outcome(submission, item)
        if outcome is None:
            skipped += 1
            continue
        previous = json.dumps(submission.server_evidence, sort_keys=True, default=str)
        nxt = json.dumps(outcome["evidence"], sort_keys=True, default=str)
        stored = json.dumps(submission.extraction, sort_keys=True, default=str)
        repaired = json.dumps(outcome["normalized"], sort_keys=True, default=str)
        label_changed = outcome["label"] != submission.server_label
        if (
            not label_changed
            and previous == nxt
            and outcome["fingerprint"] == submission.fingerprint
            and stored == repaired
        ):
            continue
        if label_changed:
            changed += 1
            changes.append(
                {
                    "submission_id": submission.id,
                    "item_id": item.id,
                    "from": submission.server_label,
                    "to": outcome["label"],
                }
            )
        submission.server_label = outcome["label"]
        submission.server_evidence = outcome["evidence"]
        submission.fingerprint = outcome["fingerprint"]
        submission.extraction = outcome["normalized"]
        submission.touched_at = now
        rewritten += 1
        if not item.is_hidden_test:
            queued_item_ids.add(item.id)
            queued_paper_ids.add(item.paper_id)
    _queue_papers_for_consensus(session, queued_paper_ids)
    return {
        "changed": changed,
        "rewritten": rewritten,
        "skipped": skipped,
        "changes": changes,
        "queued_item_ids": queued_item_ids,
        "queued_paper_ids": queued_paper_ids,
    }


def apply_sig_stars_recompute(
    session: Session,
    *,
    batch_size: int = _DEFAULT_BATCH,
    sleep_seconds: float = 0.2,
    progress=None,
) -> dict:
    """Rewrite stored server labels in committed batches and queue consensus."""
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    preview = preview_sig_stars_recompute(session)
    submission_ids = _matched_submission_ids(session)
    session.rollback()
    changed = 0
    rewritten = 0
    skipped = 0
    changes: list[dict] = []
    queued_item_ids: set[str] = set()
    batches = 0
    for start in range(0, len(submission_ids), batch_size):
        chunk = submission_ids[start : start + batch_size]
        batch_result = None
        for attempt in range(5):
            try:
                _set_batch_timeouts(session)
                batch_result = _apply_batch(session, chunk)
                session.commit()
                break
            except OperationalError as exc:
                session.rollback()
                if attempt == 4 or not _is_retryable(exc):
                    raise
                logger.warning("recompute-sig-stars batch retry after %s", type(exc).__name__)
                time.sleep(5.0 * (attempt + 1))
        if batch_result is None:
            continue
        changed += batch_result["changed"]
        rewritten += batch_result["rewritten"]
        skipped += batch_result["skipped"]
        changes.extend(batch_result["changes"])
        queued_item_ids.update(batch_result["queued_item_ids"])
        batches += 1
        if progress is not None:
            progress(batches, min(start + batch_size, len(submission_ids)), len(submission_ids), changed)
        session.rollback()
        if sleep_seconds > 0 and start + batch_size < len(submission_ids):
            time.sleep(sleep_seconds)
    preview["changed"] = changed
    preview["skipped"] = skipped
    preview["changes"] = changes
    preview["rewritten"] = rewritten
    preview["queued_items"] = len(queued_item_ids)
    preview["batches"] = batches
    return preview
