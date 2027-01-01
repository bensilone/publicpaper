"""Read-only replay of operator voids and self-reported withdrawal requests.

Walks admin-voided submissions and recent reports in keyset batches,
recomputes each affected item in memory, and reports how many confirmations
or flags would change. Nothing is written.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.orm import Session, load_only

from publicpapers.config import Settings
from publicpapers.labels import FLAG_LABELS
from publicpapers.models import Contributor, Item, Paper, SiteReport, Submission
from publicpapers.service import (
    _decision_for_submissions,
    utcnow,
    zeroed_contributor_ids,
)

_DEFAULT_BATCH = 50
_EXAMPLE_LIMIT = 15
_RECENT_DAYS = 30
_UUID = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.I,
)
_REQUEST = re.compile(
    r"\b("
    r"void|withdraw|withdrawal|disregard|mistaken|my error|own error|"
    r"wrong extraction|please void|please withdraw"
    r")\b",
    re.I,
)


def _read_only(session: Session) -> None:
    if session.get_bind().dialect.name != "postgresql":
        return
    session.execute(text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"))


class _SubmissionView:
    """Submission fields for an in-memory decision. The stored row is not changed."""

    def __init__(self, row: Submission, *, voided_at):
        self._row = row
        self.voided_at = voided_at

    def __getattr__(self, name: str):
        return getattr(self._row, name)


def _status(decision) -> tuple[bool, str | None, bool]:
    if decision is None:
        return False, None, False
    label = decision.label
    return True, label, label in FLAG_LABELS


def _item_decision(
    session: Session,
    storage,
    item: Item,
    settings: Settings,
    now: datetime,
    submissions: list,
):
    paper = session.get(Paper, item.paper_id)
    if paper is None or not paper.public or item.is_hidden_test:
        return None
    zeroed = zeroed_contributor_ids(session, storage, paper, settings, now)
    contributors = {
        row.id: row
        for row in session.scalars(
            select(Contributor).where(
                Contributor.id.in_({row.contributor_id for row in submissions} or {""})
            )
        )
    }
    from publicpapers.quality import qualities_for

    qualities = qualities_for(session, contributors)
    return _decision_for_submissions(
        submissions, contributors, zeroed, settings, now, item, qualities=qualities
    )


def _load_item_submissions(session: Session, item_id: str) -> list[Submission]:
    return list(
        session.scalars(
            select(Submission)
            .where(Submission.item_id == item_id)
            .order_by(Submission.id)
        )
    )


def _compare_item(
    session: Session,
    storage,
    settings: Settings,
    item: Item,
    *,
    now: datetime,
    counterfactual: list,
) -> dict | None:
    current_rows = _load_item_submissions(session, item.id)
    current = _item_decision(session, storage, item, settings, now, current_rows)
    other = _item_decision(session, storage, item, settings, now, counterfactual)
    current_confirmed, current_label, current_flag = _status(current)
    other_confirmed, other_label, other_flag = _status(other)
    stored_confirmed = item.confirmed_at is not None and bool(item.confirmed_label)
    stored_label = item.confirmed_label
    stored_flag = stored_label in FLAG_LABELS if stored_label else False
    changed = (
        current_confirmed != other_confirmed
        or current_label != other_label
        or current_flag != other_flag
    )
    if not changed:
        return None
    return {
        "item_id": item.id,
        "stored_confirmed": stored_confirmed,
        "stored_label": stored_label,
        "stored_flag": stored_flag,
        "current_confirmed": current_confirmed,
        "current_label": current_label,
        "current_flag": current_flag,
        "counterfactual_confirmed": other_confirmed,
        "counterfactual_label": other_label,
        "counterfactual_flag": other_flag,
        "confirmation_changed": current_confirmed != other_confirmed,
        "flag_changed": current_flag != other_flag,
    }


def _admin_void_item_batch(session: Session, *, after_id: str, batch_size: int) -> list[str]:
    rows = list(
        session.scalars(
            select(Submission.item_id)
            .where(
                Submission.item_id > after_id,
                Submission.void_reason.startswith("admin:"),
            )
            .distinct()
            .order_by(Submission.item_id)
            .limit(batch_size)
        )
    )
    return rows


def replay_operator_voids(
    session: Session,
    storage,
    settings: Settings,
    *,
    batch_size: int,
    now: datetime,
    examples: list[dict],
) -> dict[str, int]:
    """Estimate confirmation if admin-voided submissions were still live."""
    counts = {
        "items": 0,
        "confirmations_changed": 0,
        "flags_changed": 0,
        "skipped_hidden": 0,
    }
    last_id = ""
    while True:
        item_ids = _admin_void_item_batch(session, after_id=last_id, batch_size=batch_size)
        if not item_ids:
            break
        last_id = item_ids[-1]
        for item_id in item_ids:
            item = session.get(Item, item_id)
            if item is None or item.is_hidden_test:
                counts["skipped_hidden"] += 1
                continue
            rows = _load_item_submissions(session, item.id)
            restored = []
            saw_admin = False
            for row in rows:
                if (row.void_reason or "").startswith("admin:"):
                    restored.append(_SubmissionView(row, voided_at=None))
                    saw_admin = True
                else:
                    restored.append(row)
            if not saw_admin:
                continue
            counts["items"] += 1
            change = _compare_item(
                session,
                storage,
                settings,
                item,
                now=now,
                counterfactual=restored,
            )
            if change is None:
                continue
            if change["confirmation_changed"]:
                counts["confirmations_changed"] += 1
            if change["flag_changed"]:
                counts["flags_changed"] += 1
            if len(examples) < _EXAMPLE_LIMIT:
                examples.append({"source": "operator_void", **change})
        session.expire_all()
        if len(item_ids) < batch_size:
            break
    return counts


def _report_batch(session: Session, *, after_id: str, batch_size: int, since: datetime) -> list[SiteReport]:
    return list(
        session.scalars(
            select(SiteReport)
            .options(
                load_only(
                    SiteReport.id,
                    SiteReport.reporter_id,
                    SiteReport.item_id,
                    SiteReport.message,
                    SiteReport.created_at,
                )
            )
            .where(SiteReport.id > after_id, SiteReport.created_at >= since)
            .order_by(SiteReport.id)
            .limit(batch_size)
        )
    )


def _requested_submission_ids(session: Session, report: SiteReport) -> list[str]:
    message = report.message or ""
    if _REQUEST.search(message) is None:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in _UUID.findall(message):
        token = match.lower()
        row = session.get(Submission, token)
        if row is None or row.contributor_id != report.reporter_id:
            continue
        if row.id not in seen:
            seen.add(row.id)
            found.append(row.id)
    if report.item_id:
        own = session.scalar(
            select(Submission.id).where(
                Submission.item_id == report.item_id,
                Submission.contributor_id == report.reporter_id,
                Submission.voided_at.is_(None),
            )
        )
        if own and own not in seen:
            found.append(own)
    return found


def replay_reported_withdrawals(
    session: Session,
    storage,
    settings: Settings,
    *,
    batch_size: int,
    now: datetime,
    since: datetime,
    examples: list[dict],
) -> dict[str, int]:
    """Estimate confirmation if identifiable reported submissions were withdrawn."""
    counts = {
        "reports_scanned": 0,
        "submissions": 0,
        "items": 0,
        "confirmations_changed": 0,
        "flags_changed": 0,
        "skipped_hidden": 0,
        "already_voided": 0,
    }
    seen_items: set[str] = set()
    pending_void: dict[str, set[str]] = {}
    last_id = ""
    while True:
        reports = _report_batch(session, after_id=last_id, batch_size=batch_size, since=since)
        if not reports:
            break
        last_id = reports[-1].id
        counts["reports_scanned"] += len(reports)
        for report in reports:
            for submission_id in _requested_submission_ids(session, report):
                submission = session.get(Submission, submission_id)
                if submission is None:
                    continue
                if submission.voided_at is not None:
                    counts["already_voided"] += 1
                    continue
                item = session.get(Item, submission.item_id)
                if item is None or item.is_hidden_test:
                    counts["skipped_hidden"] += 1
                    continue
                counts["submissions"] += 1
                pending_void.setdefault(item.id, set()).add(submission.id)
        session.expire_all()
        if len(reports) < batch_size:
            break
    for item_id, submission_ids in pending_void.items():
        if item_id in seen_items:
            continue
        seen_items.add(item_id)
        item = session.get(Item, item_id)
        if item is None or item.is_hidden_test:
            continue
        rows = _load_item_submissions(session, item.id)
        withdrawn = []
        for row in rows:
            if row.id in submission_ids:
                withdrawn.append(_SubmissionView(row, voided_at=now))
            else:
                withdrawn.append(row)
        counts["items"] += 1
        change = _compare_item(
            session,
            storage,
            settings,
            item,
            now=now,
            counterfactual=withdrawn,
        )
        if change is None:
            continue
        if change["confirmation_changed"]:
            counts["confirmations_changed"] += 1
        if change["flag_changed"]:
            counts["flags_changed"] += 1
        if len(examples) < _EXAMPLE_LIMIT:
            examples.append({"source": "reported_withdraw", **change})
        session.expire_all()
    return counts


def replay_withdrawals(
    session: Session,
    storage,
    settings: Settings,
    *,
    batch_size: int = _DEFAULT_BATCH,
    recent_days: int = _RECENT_DAYS,
) -> dict:
    """Read-only impact estimate. The session is not flushed or committed."""
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    _read_only(session)
    now = utcnow()
    since = now - timedelta(days=max(1, int(recent_days)))
    examples: list[dict] = []
    operator = replay_operator_voids(
        session,
        storage,
        settings,
        batch_size=batch_size,
        now=now,
        examples=examples,
    )
    reported = replay_reported_withdrawals(
        session,
        storage,
        settings,
        batch_size=batch_size,
        now=now,
        since=since,
        examples=examples,
    )
    return {
        "recent_days": recent_days,
        "operator_voids": operator,
        "reported_withdrawals": reported,
        "examples": examples,
    }


def format_withdraw_replay(result: dict) -> str:
    operator = result["operator_voids"]
    reported = result["reported_withdrawals"]
    lines = [
        "withdraw replay (read-only)",
        (
            "operator_voids "
            f"items={operator['items']} "
            f"confirmations_changed={operator['confirmations_changed']} "
            f"flags_changed={operator['flags_changed']} "
            f"skipped_hidden={operator['skipped_hidden']}"
        ),
        (
            "reported_withdrawals "
            f"days={result['recent_days']} "
            f"reports_scanned={reported['reports_scanned']} "
            f"submissions={reported['submissions']} "
            f"items={reported['items']} "
            f"confirmations_changed={reported['confirmations_changed']} "
            f"flags_changed={reported['flags_changed']} "
            f"already_voided={reported['already_voided']} "
            f"skipped_hidden={reported['skipped_hidden']}"
        ),
        "examples:",
    ]
    if not result["examples"]:
        lines.append("  none")
    for row in result["examples"]:
        lines.append(
            "  {source} item={item_id} current={current_label} "
            "counterfactual={counterfactual_label} "
            "confirmation_changed={confirmation_changed} flag_changed={flag_changed}".format(
                **row
            )
        )
    return "\n".join(lines) + "\n"
