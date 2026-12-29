"""DB-backed sliding windows for write-heavy API routes.

Cloud Run may run more than one instance, so the counters live in the
database. A limit of 0 or less turns that bucket off.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

from fastapi import Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from publicpapers.models import RateLimitWindow
from publicpapers.service import ApiError, as_utc, utcnow

_MAX_BUCKET = 160
_MAX_IP = 64


def client_ip(request: Request) -> str:
    """Client address as seen by Cloud Run.

    Cloud Run appends the connecting address to X-Forwarded-For. The last
    hop is the one this process can trust. A client-supplied prefix is ignored.
    """
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        parts = [part.strip() for part in forwarded.split(",") if part.strip()]
        if parts:
            return parts[-1][:_MAX_IP]
    if request.client and request.client.host:
        return request.client.host[:_MAX_IP]
    return "unknown"


def enforce_rate_limit(
    session: Session,
    *,
    bucket: str,
    limit: int,
    window_seconds: int,
) -> None:
    """Count this hit or raise 429 rate_limited with Retry-After seconds.

    The counter is committed before a 429 is raised so a later request
    rollback cannot erase the hit. SQLite tests share one connection, so
    this uses the request session rather than a second Session.
    """
    if limit <= 0 or window_seconds <= 0:
        return
    key = bucket[:_MAX_BUCKET]
    retry_after = _consume(session, key, limit, window_seconds, utcnow())
    session.commit()
    # The commit ends the transaction that carried this request's SET LOCAL
    # timeouts. Put them back so the handler keeps its lock, statement, and
    # idle bounds.
    from publicpapers.db import WEB_IDLE_IN_TRANSACTION, apply_request_timeouts

    apply_request_timeouts(session, idle=WEB_IDLE_IN_TRANSACTION)
    if retry_after is not None:
        raise ApiError(
            429,
            "rate_limited",
            "This account or address sent too many requests. Wait for Retry-After seconds, then retry.",
            extra={"retry_after": retry_after},
        )


def _consume(
    session: Session,
    bucket: str,
    limit: int,
    window_seconds: int,
    now: datetime,
) -> int | None:
    row = _locked_row(session, bucket, now)
    started = as_utc(row.window_started_at)
    elapsed = (now - started).total_seconds()
    window = float(window_seconds)
    if elapsed >= 2 * window:
        row.previous_count = 0
        row.current_count = 0
        row.window_started_at = now
        started = now
        elapsed = 0.0
    elif elapsed >= window:
        row.previous_count = row.current_count
        row.current_count = 0
        row.window_started_at = started + timedelta(seconds=window_seconds)
        started = as_utc(row.window_started_at)
        elapsed = (now - started).total_seconds()
        if elapsed >= window:
            row.previous_count = 0
            row.window_started_at = now
            started = now
            elapsed = 0.0
    overlap = max(0.0, 1.0 - (elapsed / window))
    estimated = row.previous_count * overlap + row.current_count
    if estimated >= limit:
        remaining = window - elapsed
        return max(1, int(math.ceil(remaining)))
    row.current_count += 1
    return None


def _locked_row(session: Session, bucket: str, now: datetime) -> RateLimitWindow:
    row = session.get(RateLimitWindow, bucket, with_for_update=True)
    if row is not None:
        return row
    session.add(
        RateLimitWindow(
            bucket=bucket,
            window_started_at=now,
            current_count=0,
            previous_count=0,
        )
    )
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
    row = session.get(RateLimitWindow, bucket, with_for_update=True)
    if row is None:
        raise ApiError(503, "unavailable", "The database is busy. Retry shortly.")
    return row
