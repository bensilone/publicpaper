"""Append-only contribution ledger.

Rows form a hash chain. A correction is a new row that names the original.
Nothing in this module updates or deletes a contribution.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from publicpapers.models import Contribution, Item, Lead, OpenQuestion, Paper, PendingCredit

GENESIS = "0" * 64
# Transaction-scoped. A second concurrent repair skips.
BACKFILL_LOCK = 7432100143
# Transaction-scoped. Serializes Contribution.seq allocation on Postgres.
SEQ_LOCK = 7432100144
_SEQ_ATTEMPTS = 8
CREDIT_DRAIN_BATCH = 10
CREDIT_DRAIN_LOCK_TIMEOUT = "250ms"
ROLES = (
    "raised_question",
    "proposed_lead",
    "reproduced",
    "failed_to_reproduce",
    "extended",
    "challenged",
    "confirmed_check",
)
PUBLIC_ROLES_WHEN_TARGET_PUBLIC = frozenset(ROLES) - {"failed_to_reproduce"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _new_id() -> str:
    import uuid

    return str(uuid.uuid4())


def _stamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def chain_payload(row: Contribution) -> dict:
    created = row.created_at
    stamp = _stamp(created) if isinstance(created, datetime) else str(created)
    return {
        "id": row.id,
        "contributor_id": row.contributor_id,
        "role": row.role,
        "target_type": row.target_type,
        "target_id": row.target_id,
        "summary": row.summary,
        "corrects_id": row.corrects_id or "",
        "seq": row.seq,
        "created_at": stamp,
        "prev_hash": row.prev_hash,
    }


def row_hash(row: Contribution) -> str:
    blob = json.dumps(chain_payload(row), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def verify_chain(session: Session) -> bool:
    """True when every row matches its hash and the previous row's hash."""
    rows = list(session.scalars(select(Contribution).order_by(Contribution.seq)))
    previous = GENESIS
    for index, row in enumerate(rows, start=1):
        if row.seq != index or row.prev_hash != previous or row.row_hash != row_hash(row):
            return False
        previous = row.row_hash
    return True


def _integrity_blob(exc: IntegrityError) -> str:
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    name = getattr(diag, "constraint_name", None) or ""
    return f"{name} {orig or ''} {exc}".lower()


def _is_seq_conflict(exc: IntegrityError) -> bool:
    blob = _integrity_blob(exc)
    return "contributions_seq_key" in blob or "contributions.seq" in blob


def _is_credit_conflict(exc: IntegrityError) -> bool:
    blob = _integrity_blob(exc)
    if "uq_contributions_credit" in blob:
        return True
    return (
        "contributions.contributor_id" in blob
        and "contributions.role" in blob
        and "contributions.target_id" in blob
    )


class SeqLockBusy(Exception):
    """The consensus or maintenance path could not take the seq lock without waiting."""


def _ledger_lock_mode(session: Session) -> str:
    mode = str(session.info.get("ledger_lock") or "wait")
    if mode in {"none", "try", "wait"}:
        return mode
    return "wait"


def _try_lock_seq_append(session: Session) -> bool:
    bind = session.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return True
    return bool(session.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": SEQ_LOCK}))


def _lock_seq_append(session: Session) -> None:
    """Serialize seq allocation for this transaction on Postgres.

    Web requests set ``ledger_lock=none`` and never take this lock. Unique
    ``contributions.seq`` plus the retry loop keep concurrent inserts honest
    during a rolling deployment, when old instances still write directly.
    The credit drain sets ``ledger_lock=try`` and skips the write when the
    lock is busy. Other callers still wait, bounded by lock_timeout. A caller
    that has not set one gets 3s so boot cannot sit on this lock until Cloud
    Run gives up.
    """
    bind = session.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    mode = _ledger_lock_mode(session)
    if mode == "none":
        return
    if mode == "try":
        if not _try_lock_seq_append(session):
            raise SeqLockBusy()
        return
    current = str(session.scalar(text("SHOW lock_timeout")) or "0")
    if current in {"0", "0ms"}:
        from publicpapers.db import set_lock_timeout

        set_lock_timeout(session, "3s")
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SEQ_LOCK})


def _next_link(session: Session) -> tuple[int, str]:
    last = session.scalar(select(Contribution).order_by(Contribution.seq.desc()).limit(1))
    if last is None:
        return 1, GENESIS
    return last.seq + 1, last.row_hash


def append_contribution(
    session: Session,
    *,
    contributor_id: str,
    role: str,
    target_type: str,
    target_id: str,
    summary: str,
    corrects_id: str | None = None,
) -> Contribution:
    """Insert one credit. Callers cannot rewrite an earlier row through this function."""
    if role not in ROLES:
        raise ValueError("unknown contribution role")
    _lock_seq_append(session)
    last_error: IntegrityError | None = None
    for _attempt in range(_SEQ_ATTEMPTS):
        seq, prev = _next_link(session)
        row = Contribution(
            id=_new_id(),
            contributor_id=contributor_id,
            role=role,
            target_type=target_type,
            target_id=target_id,
            summary=" ".join(summary.split())[:500],
            corrects_id=corrects_id,
            seq=seq,
            prev_hash=prev,
            row_hash="",
            created_at=_now().replace(microsecond=0),
        )
        row.row_hash = row_hash(row)
        try:
            with session.begin_nested():
                session.add(row)
                session.flush()
            return row
        except IntegrityError as exc:
            last_error = exc
            if row in session:
                session.expunge(row)
            if _is_seq_conflict(exc):
                continue
            raise
    assert last_error is not None
    raise last_error


def append_correction(
    session: Session,
    original_id: str,
    *,
    contributor_id: str,
    role: str,
    target_type: str,
    target_id: str,
    summary: str,
) -> Contribution:
    """Record a correction as a new row. The original stays as it was written."""
    original = session.get(Contribution, original_id)
    if original is None:
        raise ValueError("original contribution is missing")
    return append_contribution(
        session,
        contributor_id=contributor_id,
        role=role,
        target_type=target_type,
        target_id=target_id,
        summary=summary,
        corrects_id=original.id,
    )


def _already(session: Session, contributor_id: str, role: str, target_id: str) -> bool:
    found = session.scalar(
        select(Contribution.id).where(
            Contribution.contributor_id == contributor_id,
            Contribution.role == role,
            Contribution.target_id == target_id,
            Contribution.corrects_id.is_(None),
        )
    )
    return found is not None


def _backfill_lock(session: Session) -> bool:
    """True when this boot may write. Postgres skips when another boot holds the lock."""
    bind = session.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return True
    return bool(session.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": BACKFILL_LOCK}))


def _insert_credit(session: Session, **kwargs) -> bool:
    """Insert one automatic credit. A duplicate is ignored, not an error.

    A seq collision is retried inside append_contribution. Only an idempotent
    duplicate credit key returns False.
    """
    if _already(session, kwargs["contributor_id"], kwargs["role"], kwargs["target_id"]):
        return False
    try:
        with session.begin_nested():
            append_contribution(session, **kwargs)
    except IntegrityError as exc:
        if _is_credit_conflict(exc) or _already(
            session, kwargs["contributor_id"], kwargs["role"], kwargs["target_id"]
        ):
            return False
        raise
    return True


def _confirmed_credit_candidates(items: list[Item]) -> tuple[list[tuple[str, Item]], list[str]]:
    pending: list[tuple[str, Item]] = []
    item_ids: list[str] = []
    for item in items:
        if item is None or item.confirmed_at is None or item.is_hidden_test or not item.confirmed_label:
            continue
        item_ids.append(item.id)
        for contributor_id in item.confirmed_contributor_ids or []:
            if isinstance(contributor_id, str):
                pending.append((contributor_id, item))
    return pending, item_ids


def _existing_confirmed_credits(session: Session, item_ids: list[str]) -> set[tuple[str, str]]:
    if not item_ids:
        return set()
    return {
        (row.contributor_id, row.target_id)
        for row in session.scalars(
            select(Contribution).where(
                Contribution.role == "confirmed_check",
                Contribution.target_type == "check",
                Contribution.target_id.in_(item_ids),
                Contribution.corrects_id.is_(None),
            )
        )
    }


def queue_confirmed_credits(session: Session, items: list[Item]) -> int:
    """Snapshot missing confirmed-check credits. Does not touch the ledger.

    Contributor ids are stored at decision time so a later demotion cannot
    erase an earned credit. Rows already present in ``contributions`` or
    ``pending_credits`` are skipped.
    """
    pending, item_ids = _confirmed_credit_candidates(items)
    if not pending:
        return 0
    existing = _existing_confirmed_credits(session, item_ids)
    queued = {
        (row.contributor_id, row.item_id)
        for row in session.scalars(
            select(PendingCredit).where(
                PendingCredit.role == "confirmed_check",
                PendingCredit.target_type == "check",
                PendingCredit.item_id.in_(item_ids),
            )
        )
    }
    added = 0
    now = _now().replace(microsecond=0)
    for contributor_id, item in pending:
        key = (contributor_id, item.id)
        if key in existing or key in queued:
            continue
        session.add(
            PendingCredit(
                id=_new_id(),
                contributor_id=contributor_id,
                item_id=item.id,
                role="confirmed_check",
                target_type="check",
                summary=f"Confirmed check {item.kind}",
                created_at=now,
            )
        )
        queued.add(key)
        added += 1
    if added:
        session.flush()
    session.info["queued_credits"] = int(session.info.get("queued_credits") or 0) + added
    return added


def _prepare_credit_drain(session: Session) -> bool:
    """Take the ledger try-lock as the first ledger operation. False when busy."""
    from publicpapers.db import set_lock_timeout, set_statement_timeout

    bind = session.get_bind()
    session.info["ledger_lock"] = "try"
    if bind is None or bind.dialect.name != "postgresql":
        return True
    set_lock_timeout(session, CREDIT_DRAIN_LOCK_TIMEOUT)
    set_statement_timeout(session, "10s")
    if not _try_lock_seq_append(session):
        return False
    return True


def drain_pending_credits(
    session: Session,
    *,
    limit: int = CREDIT_DRAIN_BATCH,
    item_ids: list[str] | None = None,
) -> tuple[int, bool]:
    """Append up to ``limit`` queued credits and delete those pending rows.

    Reads the saved snapshot only. Does not lock papers or items. Returns
    ``(written, busy)``. ``busy`` is True when the ledger lock was not taken
    or a ledger conflict rolled the drain back. The caller owns commit and
    rollback.
    """
    if not _prepare_credit_drain(session):
        return 0, True
    query = select(PendingCredit).order_by(
        PendingCredit.created_at,
        PendingCredit.contributor_id,
        PendingCredit.item_id,
        PendingCredit.id,
    )
    if item_ids is not None:
        if not item_ids:
            return 0, False
        query = query.where(PendingCredit.item_id.in_(item_ids))
    rows = list(session.scalars(query.limit(max(1, int(limit)))))
    if not rows:
        return 0, False
    written = 0
    processed = 0
    for row in rows:
        already = session.scalar(
            select(Contribution.id).where(
                Contribution.contributor_id == row.contributor_id,
                Contribution.role == row.role,
                Contribution.target_type == row.target_type,
                Contribution.target_id == row.item_id,
                Contribution.corrects_id.is_(None),
            )
        )
        if already is None:
            try:
                inserted = _insert_credit(
                    session,
                    contributor_id=row.contributor_id,
                    role=row.role,
                    target_type=row.target_type,
                    target_id=row.item_id,
                    summary=row.summary,
                )
            except SeqLockBusy:
                return written, True
            if inserted:
                written += 1
        session.delete(row)
        processed += 1
    session.flush()
    session.info["drain_processed"] = processed
    return written, False


def drain_pending_credits_committed(
    session: Session,
    *,
    limit: int = CREDIT_DRAIN_BATCH,
    item_ids: list[str] | None = None,
    max_batches: int | None = None,
) -> tuple[int, bool]:
    """Drain queued credits in separate committed transactions of ``limit`` rows."""
    from publicpapers.db import is_retryable_tx_error
    from publicpapers.service import discard_deferred_storage, flush_deferred_storage

    written = 0
    batches = 0
    busy = False
    pending = session.scalar(select(PendingCredit.id).limit(1))
    session.commit()
    if pending is None:
        return 0, False
    while True:
        if max_batches is not None and batches >= max_batches:
            break
        try:
            added, busy = drain_pending_credits(session, limit=limit, item_ids=item_ids)
            processed = int(session.info.pop("drain_processed", 0) or 0)
            session.commit()
            flush_deferred_storage(session)
            session.info["defer_storage"] = []
            session.info["ledger_lock"] = "try"
        except Exception as exc:
            session.rollback()
            discard_deferred_storage(session)
            session.info["ledger_lock"] = "try"
            if is_retryable_tx_error(exc) or isinstance(exc, SeqLockBusy):
                return written, True
            raise
        written += added
        batches += 1
        if busy or processed == 0:
            break
    return written, busy


def credit_confirmed_item(session: Session, item: Item) -> int:
    """Write confirmed-check credits for one item. Safe to call more than once."""
    return credit_confirmed_items(session, [item] if item is not None else [])


def credit_confirmed_items(session: Session, items: list[Item]) -> int:
    """Write confirmed-check credits for many items with one existence lookup.

    Recompute used to call ``_already`` once per confirming account on every
    confirmed item. A full demotion pass then issued tens of thousands of
    point queries. Existing credits are loaded for the batch, and only
    missing rows are inserted.
    """
    pending, item_ids = _confirmed_credit_candidates(items)
    if not pending:
        return 0
    existing = _existing_confirmed_credits(session, item_ids)
    added = 0
    for contributor_id, item in pending:
        if (contributor_id, item.id) in existing:
            continue
        try:
            inserted = _insert_credit(
                session,
                contributor_id=contributor_id,
                role="confirmed_check",
                target_type="check",
                target_id=item.id,
                summary=f"Confirmed check {item.kind}",
            )
        except SeqLockBusy:
            break
        if inserted:
            added += 1
            existing.add((contributor_id, item.id))
    return added


def backfill_confirmed_checks(
    session: Session,
    *,
    since=None,
    limit: int | None = None,
    after_id: str | None = None,
) -> int:
    """Credit contributors on checks that already reached consensus. A second run adds nothing.

    On Postgres a second concurrent caller does not wait and does not write.
    ``since``, ``limit``, and ``after_id`` bound a maintenance batch.
    """
    if not _backfill_lock(session):
        return 0
    session.info["ledger_lock"] = "try"
    if not _try_lock_seq_append(session):
        return 0
    query = select(Item).where(
        Item.confirmed_at.is_not(None),
        Item.is_hidden_test.is_(False),
        Item.confirmed_label.is_not(None),
    )
    if since is not None:
        query = query.where(Item.confirmed_at >= since)
    if after_id:
        query = query.where(Item.id > after_id)
    query = query.order_by(Item.id)
    if limit is not None:
        query = query.limit(limit)
    items = list(session.scalars(query))
    if not items:
        return 0
    item_ids = [item.id for item in items]
    existing = {
        (row.contributor_id, row.target_id)
        for row in session.scalars(
            select(Contribution).where(
                Contribution.role == "confirmed_check",
                Contribution.target_type == "check",
                Contribution.target_id.in_(item_ids),
                Contribution.corrects_id.is_(None),
            )
        )
    }
    added = 0
    for item in items:
        for contributor_id in item.confirmed_contributor_ids or []:
            if not isinstance(contributor_id, str):
                continue
            if (contributor_id, item.id) in existing:
                continue
            try:
                inserted = _insert_credit(
                    session,
                    contributor_id=contributor_id,
                    role="confirmed_check",
                    target_type="check",
                    target_id=item.id,
                    summary=f"Confirmed check {item.kind}",
                )
            except SeqLockBusy:
                return added
            if inserted:
                added += 1
                existing.add((contributor_id, item.id))
    return added


def _question_public(session: Session, question_id: str) -> bool:
    question = session.get(OpenQuestion, question_id)
    return question is not None and question.status == "accepted"


def _lead_public(session: Session, lead_id: str) -> bool:
    lead = session.get(Lead, lead_id)
    return lead is not None and lead.status == "public"


def _check_public(session: Session, item_id: str) -> bool:
    item = session.get(Item, item_id)
    if item is None or item.confirmed_at is None or item.is_hidden_test:
        return False
    paper = session.get(Paper, item.paper_id)
    return paper is not None and paper.public and paper.confirmed_at is not None


def contribution_is_public(session: Session, row: Contribution) -> bool:
    """Private leads, and failed reproductions, stay out of profiles and counts."""
    if row.role == "failed_to_reproduce":
        return False
    if row.role not in PUBLIC_ROLES_WHEN_TARGET_PUBLIC:
        return False
    if row.target_type == "check":
        return _check_public(session, row.target_id)
    if row.target_type == "open_question":
        return _question_public(session, row.target_id)
    if row.target_type in {"lead", "finding"}:
        return _lead_public(session, row.target_id)
    return False


def discovery_contribution_count(session: Session, contributor_id: str) -> int:
    """How many discovery-side submissions this account has made.

    The number is not private content. /api/me and the public profile use it.
    """
    from sqlalchemy import func

    from publicpapers.discovery import DISCOVERY_KINDS
    from publicpapers.models import Submission

    return int(
        session.scalar(
            select(func.count())
            .select_from(Submission)
            .join(Item, Item.id == Submission.item_id)
            .where(
                Submission.contributor_id == contributor_id,
                Item.kind.in_(DISCOVERY_KINDS),
            )
        )
        or 0
    )


def public_profile(session: Session, contributor_id: str) -> dict:
    rows = list(
        session.scalars(
            select(Contribution)
            .where(Contribution.contributor_id == contributor_id)
            .order_by(Contribution.seq)
        )
    )
    public = [row for row in rows if contribution_is_public(session, row)]
    counts = {role: 0 for role in ROLES}
    findings = []
    checks = []
    seen_findings: set[str] = set()
    seen_checks: set[str] = set()
    lead_ids = [row.target_id for row in public if row.target_type in {"lead", "finding"}]
    check_ids = [row.target_id for row in public if row.target_type == "check"]
    leads = {
        row.id: row
        for row in session.scalars(select(Lead).where(Lead.id.in_(lead_ids or ["none"])))
    }
    items = {
        row.id: row
        for row in session.scalars(select(Item).where(Item.id.in_(check_ids or ["none"])))
    }
    paper_ids = {item.paper_id for item in items.values()}
    papers = {
        row.id: row
        for row in session.scalars(select(Paper).where(Paper.id.in_(paper_ids or ["none"])))
    }
    for row in public:
        counts[row.role] = counts.get(row.role, 0) + 1
        if row.target_type in {"lead", "finding"} and row.target_id not in seen_findings:
            lead = leads.get(row.target_id)
            if lead is not None and lead.status == "public":
                seen_findings.add(row.target_id)
                findings.append(
                    {
                        "id": lead.id,
                        "claim": lead.claim,
                        "role": row.role,
                    }
                )
        if row.target_type == "check" and row.target_id not in seen_checks:
            item = items.get(row.target_id)
            paper = papers.get(item.paper_id) if item is not None else None
            if item is not None and paper is not None and paper.doi:
                seen_checks.add(row.target_id)
                checks.append(
                    {
                        "item_id": item.id,
                        "doi": paper.doi,
                        "kind": item.kind,
                        "label": item.confirmed_label,
                    }
                )
    return {
        "counts": counts,
        "findings": findings,
        "checks": checks,
        "discovery_contributions": discovery_contribution_count(session, contributor_id),
    }
