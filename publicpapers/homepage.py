"""Shared public snapshot. Visitors read the last stored public payload.

The live homepage, stats, and leaderboard queries can take several seconds on
the production corpus. GET /, ``/api/stats``, ``/leaderboard``, and
``/api/leaderboard`` read ``homepage_snapshots`` and serve that payload
immediately. When the snapshot is older than the configured cadence, one
background refresh rebuilds it. A failed refresh leaves the last good
snapshot in place. A value of 0 disables the snapshot so those routes read
the database on each request.
"""

from __future__ import annotations

import copy
import json
import logging
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta

from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from publicpapers.db import apply_request_timeouts
from publicpapers.models import HomepageSnapshot
from publicpapers.service import (
    as_utc,
    leaderboard_rows,
    leaderboard_snapshot_rows,
    parse_leaderboard_window,
    public_stats,
    recent_finding_papers,
    stats_are_complete,
    utcnow,
)

logger = logging.getLogger("publicpapers")

SNAPSHOT_NAME = "home"
# /leaderboard and /api/leaderboard use the default ranking limit.
LEADERBOARD_PAGE_LIMIT = 100
LEADERBOARD_WINDOWS = ("all", "7d", "30d")
# Refresh now rebuilds stats plus every public leaderboard window, so the
# lease and statement bound sit above the previous homepage-only values.
REFRESH_LEASE_SECONDS = 180
REFRESH_RETRY_SECONDS = 15
_REFRESH_STATEMENT_TIMEOUT = "90s"

_guard = threading.Lock()
_memory: dict[int, tuple[datetime, dict]] = {}
_fill_locks: dict[int, threading.Lock] = {}
_refreshing: set[int] = set()
_refresh_threads: dict[int, threading.Thread] = {}
_refresh_failed_at: dict[int, float] = {}
# SQLite test engines share one connection. Serialize snapshot reads and
# writes so a background refresh cannot use that connection while a request
# or process shutdown still holds it.
_sqlite_locks: dict[int, threading.RLock] = {}


def reset_homepage_snapshot_cache() -> None:
    """Drop in-process snapshot state. Tests call this between cases."""
    wait_for_homepage_refresh(timeout=5)
    with _guard:
        _memory.clear()
        _fill_locks.clear()
        _refreshing.clear()
        _refresh_threads.clear()
        _refresh_failed_at.clear()
        _sqlite_locks.clear()


def drop_homepage_snapshot_memory() -> None:
    """Forget the in-process copy so the next read loads the stored row."""
    with _guard:
        _memory.clear()


def wait_for_homepage_refresh(*, timeout: float = 5) -> None:
    """Wait for any in-flight background refresh to finish."""
    deadline = time.monotonic() + timeout
    while True:
        with _guard:
            threads = [thread for thread in _refresh_threads.values() if thread.is_alive()]
        if not threads:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        for thread in threads:
            thread.join(timeout=remaining)


def payload_is_complete(payload: dict) -> bool:
    """True when the stored payload can serve stats and every leaderboard window."""
    if not isinstance(payload, dict) or not stats_are_complete(payload.get("stats")):
        return False
    boards = payload.get("leaderboards")
    if not isinstance(boards, dict):
        return False
    if not all(isinstance(boards.get(window), list) for window in LEADERBOARD_WINDOWS):
        return False
    for window in LEADERBOARD_WINDOWS:
        rows = boards.get(window) or []
        if rows and (
            not isinstance(rows[0], dict) or "layer2_reviews" not in rows[0]
        ):
            return False
    if "finding_of_the_week" not in payload or "featured_findings" not in payload:
        return False
    if not isinstance(payload.get("featured_findings"), list):
        return False
    headline = payload.get("inconsistency_headline")
    if not isinstance(headline, dict) or "text" not in headline:
        return False
    if not all(key in headline for key in ("papers", "substantive", "citation_notes", "citations")):
        return False
    return True


def build_homepage_payload(session: Session) -> dict:
    """Live public snapshot. Refresh uses this, not the short caches."""
    from publicpapers.inconsistent import featured_findings, refresh_impact_scores

    stats = public_stats(session, cache_seconds=0)
    refresh_impact_scores(session)
    findings = recent_finding_papers(session, limit=10)
    featured = featured_findings(session)
    windows = dict(parse_leaderboard_window(window) for window in LEADERBOARD_WINDOWS)
    leaderboards = leaderboard_snapshot_rows(
        session, windows, limit=LEADERBOARD_PAGE_LIMIT
    )
    leaders = list(leaderboards["all"][:10])
    return _plain_payload(
        {
            "stats": stats,
            "findings": findings["papers"],
            "leaders": leaders,
            "leaderboards": leaderboards,
            "finding_of_the_week": featured["finding_of_the_week"],
            "featured_findings": featured["featured_findings"],
            "inconsistency_headline": featured["inconsistency_headline"],
        }
    )


def homepage_data(
    session: Session,
    *,
    cache_seconds: int,
    session_factory: sessionmaker[Session] | None = None,
) -> dict:
    """Return the homepage payload, preferring a stored snapshot.

    Once a snapshot exists, a stale copy is returned immediately and a refresh
    runs in the background. The first request on an empty table fills the
    snapshot before returning. Concurrent first requests share that fill.
    """
    if cache_seconds <= 0:
        return build_homepage_payload(session)

    bind_id = _bind_id(session)
    now = utcnow()
    cached = _memory_get(bind_id)
    if cached is not None:
        captured_at, payload = cached
        if not payload_is_complete(payload):
            return _complete_sync(session, bind_id)
        if _snapshot_is_fresh(captured_at, payload, now, cache_seconds):
            return copy.deepcopy(payload)
        with _sqlite_db_guard(session):
            loaded = _load_row(session)
        if loaded is not None and loaded[0] > captured_at:
            captured_at, payload = loaded
            _memory_put(bind_id, captured_at, payload)
            if not payload_is_complete(payload):
                return _complete_sync(session, bind_id)
            if _snapshot_is_fresh(captured_at, payload, now, cache_seconds):
                return copy.deepcopy(payload)
        _schedule_refresh(session_factory, bind_id)
        return copy.deepcopy(payload)

    with _sqlite_db_guard(session):
        loaded = _load_row(session)
        if loaded is not None:
            captured_at, payload = loaded
            _memory_put(bind_id, captured_at, payload)
            stale = not _snapshot_is_fresh(captured_at, payload, now, cache_seconds)
        else:
            stale = False
    if loaded is not None:
        if not payload_is_complete(payload):
            return _complete_sync(session, bind_id)
        if stale:
            _schedule_refresh(session_factory, bind_id)
        return copy.deepcopy(payload)

    return _fill_sync(session, bind_id)


def snapshot_stats(
    session: Session,
    *,
    cache_seconds: int,
    session_factory: sessionmaker[Session] | None = None,
) -> dict:
    """Public counts from the shared snapshot, or a live read when it is off."""
    if cache_seconds <= 0:
        return public_stats(session, cache_seconds=0)
    payload = homepage_data(
        session,
        cache_seconds=cache_seconds,
        session_factory=session_factory,
    )
    stats = payload.get("stats")
    if stats_are_complete(stats):
        return copy.deepcopy(stats)
    payload = _complete_sync(session, _bind_id(session))
    stats = payload.get("stats")
    if stats_are_complete(stats):
        return copy.deepcopy(stats)
    return public_stats(session, cache_seconds=0)


def snapshot_leaderboard(
    session: Session,
    window: str = "all",
    *,
    cache_seconds: int,
    session_factory: sessionmaker[Session] | None = None,
) -> list[dict]:
    """Leaderboard rows for one public window from the shared snapshot."""
    name = (window or "all").strip().lower() or "all"
    if name not in LEADERBOARD_WINDOWS:
        name = "all"
    if cache_seconds <= 0:
        parsed, since = parse_leaderboard_window(name)
        return leaderboard_rows(
            session,
            limit=LEADERBOARD_PAGE_LIMIT,
            since=since,
            window=parsed,
            cache_seconds=0,
        )
    payload = homepage_data(
        session,
        cache_seconds=cache_seconds,
        session_factory=session_factory,
    )
    rows = _leaderboard_from_payload(payload, name)
    if rows is not None:
        return rows
    payload = _complete_sync(session, _bind_id(session))
    rows = _leaderboard_from_payload(payload, name)
    if rows is not None:
        return rows
    parsed, since = parse_leaderboard_window(name)
    return leaderboard_rows(
        session,
        limit=LEADERBOARD_PAGE_LIMIT,
        since=since,
        window=parsed,
        cache_seconds=0,
    )


def warm_homepage_snapshot(
    session_factory: sessionmaker[Session],
    cache_seconds: int,
) -> None:
    """Fill or refresh the snapshot without blocking process startup."""
    if cache_seconds <= 0:
        return
    session = session_factory()
    try:
        bind_id = _bind_id(session)
        with _sqlite_db_guard(session):
            loaded = _load_row(session)
        if loaded is None:
            _schedule_refresh(session_factory, bind_id, fill_if_missing=True)
            return
        captured_at, payload = loaded
        _memory_put(bind_id, captured_at, payload)
        if not payload_is_complete(payload) or not _snapshot_is_fresh(
            captured_at, payload, utcnow(), cache_seconds
        ):
            _schedule_refresh(session_factory, bind_id, fill_if_missing=not payload_is_complete(payload))
    except Exception:
        logger.warning("homepage snapshot warm skipped", exc_info=True)
        session.rollback()
    finally:
        session.close()


def _plain_payload(payload: dict) -> dict:
    return json.loads(json.dumps(payload, default=str))


def _bind_id(session: Session) -> int:
    bind = session.get_bind()
    return id(bind) if bind is not None else 0


@contextmanager
def _sqlite_db_guard(session: Session):
    bind = session.get_bind()
    if bind is None or bind.dialect.name != "sqlite":
        yield
        return
    bind_id = id(bind)
    with _guard:
        lock = _sqlite_locks.get(bind_id)
        if lock is None:
            lock = threading.RLock()
            _sqlite_locks[bind_id] = lock
    with lock:
        yield


def _age_seconds(captured_at: datetime, now: datetime) -> float:
    return (now - as_utc(captured_at)).total_seconds()


def _snapshot_is_fresh(
    captured_at: datetime,
    payload: dict,
    now: datetime,
    cache_seconds: int,
) -> bool:
    return payload_is_complete(payload) and _age_seconds(captured_at, now) < cache_seconds


def _leaderboard_from_payload(payload: dict, window: str) -> list[dict] | None:
    boards = payload.get("leaderboards") if isinstance(payload, dict) else None
    if not isinstance(boards, dict):
        return None
    rows = boards.get(window)
    if not isinstance(rows, list):
        return None
    return [dict(row) for row in rows if isinstance(row, dict)]


def _memory_get(bind_id: int) -> tuple[datetime, dict] | None:
    with _guard:
        cached = _memory.get(bind_id)
        if cached is None:
            return None
        return cached[0], cached[1]


def _memory_put(bind_id: int, captured_at: datetime, payload: dict) -> None:
    with _guard:
        _memory[bind_id] = (as_utc(captured_at), copy.deepcopy(payload))


def _fill_lock(bind_id: int) -> threading.Lock:
    with _guard:
        lock = _fill_locks.get(bind_id)
        if lock is None:
            lock = threading.Lock()
            _fill_locks[bind_id] = lock
        return lock


def _load_row(session: Session) -> tuple[datetime, dict] | None:
    try:
        row = session.get(HomepageSnapshot, SNAPSHOT_NAME)
    except SQLAlchemyError:
        session.rollback()
        logger.warning("homepage snapshot read failed", exc_info=True)
        return None
    if row is None or not isinstance(row.payload, dict):
        return None
    return as_utc(row.captured_at), _plain_payload(row.payload)


def _store_snapshot(session: Session, payload: dict, captured_at: datetime) -> None:
    clean = _plain_payload(payload)
    row = session.get(HomepageSnapshot, SNAPSHOT_NAME)
    if row is None:
        session.add(
            HomepageSnapshot(
                name=SNAPSHOT_NAME,
                payload=clean,
                captured_at=captured_at,
                refresh_started_at=None,
            )
        )
    else:
        row.payload = clean
        row.captured_at = captured_at
        row.refresh_started_at = None
    session.flush()


def _fill_sync(session: Session, bind_id: int) -> dict:
    with _fill_lock(bind_id):
        cached = _memory_get(bind_id)
        if cached is not None:
            return copy.deepcopy(cached[1])
        with _sqlite_db_guard(session):
            loaded = _load_row(session)
            if loaded is not None:
                _memory_put(bind_id, loaded[0], loaded[1])
                return copy.deepcopy(loaded[1])
            payload = build_homepage_payload(session)
            captured_at = utcnow()
            try:
                _store_snapshot(session, payload, captured_at)
                session.commit()
            except IntegrityError:
                session.rollback()
                loaded = _load_row(session)
                if loaded is not None:
                    _memory_put(bind_id, loaded[0], loaded[1])
                    return copy.deepcopy(loaded[1])
            except SQLAlchemyError:
                session.rollback()
                logger.warning("homepage snapshot store failed", exc_info=True)
            _memory_put(bind_id, captured_at, payload)
            return copy.deepcopy(payload)


def _complete_sync(session: Session, bind_id: int) -> dict:
    """Rebuild a stored snapshot that cannot yet serve leaderboard windows.

    Homepage and ``/api/stats`` can keep serving an older payload that still
    has ``stats``. ``/leaderboard`` needs the full window lists, so the first
    such request after an upgrade fills them before returning.
    """
    with _fill_lock(bind_id):
        cached = _memory_get(bind_id)
        if cached is not None and payload_is_complete(cached[1]):
            return copy.deepcopy(cached[1])
        with _sqlite_db_guard(session):
            loaded = _load_row(session)
            if loaded is not None and payload_is_complete(loaded[1]):
                _memory_put(bind_id, loaded[0], loaded[1])
                return copy.deepcopy(loaded[1])
            payload = build_homepage_payload(session)
            captured_at = utcnow()
            try:
                _store_snapshot(session, payload, captured_at)
                session.commit()
            except IntegrityError:
                session.rollback()
                loaded = _load_row(session)
                if loaded is not None:
                    _memory_put(bind_id, loaded[0], loaded[1])
                    return copy.deepcopy(loaded[1])
            except SQLAlchemyError:
                session.rollback()
                logger.warning("homepage snapshot store failed", exc_info=True)
                if loaded is not None:
                    return copy.deepcopy(loaded[1])
            _memory_put(bind_id, captured_at, payload)
            return copy.deepcopy(payload)


def _schedule_refresh(
    session_factory: sessionmaker[Session] | None,
    bind_id: int,
    *,
    fill_if_missing: bool = False,
) -> None:
    if session_factory is None:
        return
    now = time.monotonic()
    with _guard:
        if bind_id in _refreshing:
            return
        failed_at = _refresh_failed_at.get(bind_id)
        if failed_at is not None and now - failed_at < REFRESH_RETRY_SECONDS:
            return
        _refreshing.add(bind_id)
        thread = threading.Thread(
            target=_refresh_worker,
            args=(session_factory, bind_id, fill_if_missing),
            name="homepage-snapshot-refresh",
            daemon=True,
        )
        _refresh_threads[bind_id] = thread
    thread.start()


def _refresh_worker(
    session_factory: sessionmaker[Session],
    bind_id: int,
    fill_if_missing: bool,
) -> None:
    # The request that noticed a stale snapshot still holds its session.
    # SQLite uses one shared connection, so wait until that request finishes.
    time.sleep(0.02)
    session = session_factory()
    try:
        with _sqlite_db_guard(session):
            apply_request_timeouts(session, statement=_REFRESH_STATEMENT_TIMEOUT)
            loaded = _load_row(session)
            if loaded is None and not fill_if_missing:
                return
            if loaded is not None and not _claim_refresh(session):
                refreshed = _load_row(session)
                if refreshed is not None:
                    _memory_put(bind_id, refreshed[0], refreshed[1])
                return
            apply_request_timeouts(session, statement=_REFRESH_STATEMENT_TIMEOUT)
            payload = build_homepage_payload(session)
            captured_at = utcnow()
            try:
                _store_snapshot(session, payload, captured_at)
                session.commit()
            except IntegrityError:
                session.rollback()
                refreshed = _load_row(session)
                if refreshed is not None:
                    _memory_put(bind_id, refreshed[0], refreshed[1])
                return
            _memory_put(bind_id, captured_at, payload)
            with _guard:
                _refresh_failed_at.pop(bind_id, None)
    except Exception:
        session.rollback()
        logger.warning("homepage snapshot refresh failed", exc_info=True)
        try:
            with _sqlite_db_guard(session):
                _clear_refresh_claim(session)
                session.commit()
        except Exception:
            session.rollback()
        with _guard:
            _refresh_failed_at[bind_id] = time.monotonic()
    finally:
        session.close()
        with _guard:
            _refreshing.discard(bind_id)
            current = _refresh_threads.get(bind_id)
            if current is threading.current_thread():
                _refresh_threads.pop(bind_id, None)


def _claim_refresh(session: Session) -> bool:
    now = utcnow()
    expired = now - timedelta(seconds=REFRESH_LEASE_SECONDS)
    result = session.execute(
        update(HomepageSnapshot)
        .where(
            HomepageSnapshot.name == SNAPSHOT_NAME,
            or_(
                HomepageSnapshot.refresh_started_at.is_(None),
                HomepageSnapshot.refresh_started_at < expired,
            ),
        )
        .values(refresh_started_at=now)
    )
    session.commit()
    return int(result.rowcount or 0) == 1


def _clear_refresh_claim(session: Session) -> None:
    session.execute(
        update(HomepageSnapshot)
        .where(HomepageSnapshot.name == SNAPSHOT_NAME)
        .values(refresh_started_at=None)
    )
