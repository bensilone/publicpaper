"""Contributor reports about the site or a paper's data.

A report is a note for a person to read. It does not edit a paper, an item,
a field, or a task. Those changes still go through the usual agreement.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from publicpapers.models import Contributor, SiteReport
from publicpapers.service import ApiError, as_utc, new_id, utcnow

REPORT_KINDS = (
    "wrong_field",
    "wrong_metadata",
    "broken_page",
    "bad_task",
    "bug",
    "other",
)
REPORT_STATUSES = ("open", "resolved", "dismissed")
REVIEW_STATUSES = ("resolved", "dismissed")
# Numeric GitHub user id for the site operator. Logins can be renamed and
# reused; the id cannot. PUBLICPAPERS_ADMIN_GITHUB_ID overrides this.
ADMIN_GITHUB_ID = "81483518"
MESSAGE_MIN = 10
MESSAGE_MAX = 2000
URL_MAX = 2000
ID_MAX = 36
REPORTS_PER_DAY = 20


def admin_github_id(settings=None) -> str:
    if settings is not None:
        override = str(getattr(settings, "admin_github_id", "") or "").strip()
        if override:
            return override
    return ADMIN_GITHUB_ID


def is_admin(contributor: Contributor, settings=None) -> bool:
    github_id = (contributor.github_id or "").strip()
    if not github_id:
        return False
    return github_id == admin_github_id(settings)


def create_report(
    session: Session,
    contributor: Contributor,
    kind: str,
    message: str,
    *,
    paper_id: str | None = None,
    item_id: str | None = None,
    url: str | None = None,
) -> dict:
    stored_kind = _kind(kind)
    stored_message = _message(message)
    _require_daily_cap(session, contributor, utcnow())
    row = SiteReport(
        id=new_id(),
        created_at=utcnow(),
        reporter_id=contributor.id,
        kind=stored_kind,
        paper_id=_optional_id(paper_id, "paper_id"),
        item_id=_optional_id(item_id, "item_id"),
        url=_optional_url(url),
        message=stored_message,
        status="open",
        resolved_at=None,
    )
    session.add(row)
    session.flush()
    return {"id": row.id, "status": row.status}


def list_reports(
    session: Session,
    *,
    status: str | None = None,
    since: str | None = None,
) -> list[dict]:
    stmt = (
        select(SiteReport, Contributor)
        .join(Contributor, Contributor.id == SiteReport.reporter_id)
        .order_by(SiteReport.created_at.desc(), SiteReport.id.desc())
    )
    if status is not None and status != "":
        stmt = stmt.where(SiteReport.status == _status_filter(status))
    parsed_since = _since(since)
    if parsed_since is not None:
        stmt = stmt.where(SiteReport.created_at >= parsed_since)
    rows = session.execute(stmt).all()
    from publicpapers.identity import display_login

    return [_public(report, display_login(person)) for report, person in rows]


def set_report_status(session: Session, report_id: str, status: str) -> dict:
    stored = _review_status(status)
    row = session.get(SiteReport, report_id)
    if row is None:
        raise ApiError(404, "not_found", "No report has that id.")
    if row.status != stored:
        row.status = stored
        row.resolved_at = utcnow()
        session.flush()
    return {
        "id": row.id,
        "status": row.status,
        "resolved_at": as_utc(row.resolved_at).isoformat() if row.resolved_at else None,
    }


def _public(report: SiteReport, login: str) -> dict:
    return {
        "id": report.id,
        "created_at": as_utc(report.created_at).isoformat(),
        "reporter_id": report.reporter_id,
        "reporter_login": login,
        "kind": report.kind,
        "paper_id": report.paper_id,
        "item_id": report.item_id,
        "url": report.url,
        "message": report.message,
        "status": report.status,
        "resolved_at": as_utc(report.resolved_at).isoformat() if report.resolved_at else None,
    }


def _kind(value: str) -> str:
    name = value.strip().lower()
    if name not in REPORT_KINDS:
        names = ", ".join(REPORT_KINDS)
        raise ApiError(422, "bad_kind", f"kind must be one of: {names}.")
    return name


def _message(value: str) -> str:
    text = value.strip()
    if len(text) < MESSAGE_MIN:
        raise ApiError(
            422,
            "message_too_short",
            f"message needs at least {MESSAGE_MIN} characters after trimming.",
        )
    if len(text) > MESSAGE_MAX:
        raise ApiError(
            422,
            "message_too_long",
            f"message can be at most {MESSAGE_MAX} characters.",
        )
    return text


def _optional_id(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) > ID_MAX:
        raise ApiError(422, "bad_id", f"{field} can be at most {ID_MAX} characters.")
    return text


def _optional_url(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) > URL_MAX:
        raise ApiError(422, "bad_url", f"url can be at most {URL_MAX} characters.")
    return text


def _status_filter(value: str) -> str:
    name = value.strip().lower()
    if name not in REPORT_STATUSES:
        names = ", ".join(REPORT_STATUSES)
        raise ApiError(422, "bad_status", f"status must be one of: {names}.")
    return name


def _review_status(value: str) -> str:
    name = value.strip().lower()
    if name not in REVIEW_STATUSES:
        names = ", ".join(REVIEW_STATUSES)
        raise ApiError(422, "bad_status", f"status must be one of: {names}.")
    return name


def _since(value: str | None) -> datetime | None:
    if value is None or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ApiError(422, "bad_since", "since must be an ISO timestamp.") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return as_utc(parsed)


def _require_daily_cap(session: Session, contributor: Contributor, now: datetime) -> None:
    start = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    count = int(
        session.scalar(
            select(func.count())
            .select_from(SiteReport)
            .where(
                SiteReport.reporter_id == contributor.id,
                SiteReport.created_at >= start,
            )
        )
        or 0
    )
    if count >= REPORTS_PER_DAY:
        raise ApiError(
            429,
            "report_limit",
            f"This account has used its {REPORTS_PER_DAY} reports for this UTC day.",
        )
