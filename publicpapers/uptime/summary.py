"""Build the public uptime summary from stored checks.

The HTML page and JSON API read a cached snapshot. Raw rows older than 90
days are deleted after each check round.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from publicpapers.models import UptimeCheck, UptimeSnapshot
from publicpapers.service import as_utc, utcnow
from publicpapers.uptime.classify import (
    SITE_BLOCKED,
    SITE_DEGRADED,
    SITE_DOWN,
    SITE_REACHABLE,
    SITE_UNKNOWN,
    SITE_UP,
)
from publicpapers.uptime.sites import GROUPS, SITES, Site

SNAPSHOT_NAME = "uptime"
CACHE_TTL_SECONDS = 30
RAW_RETENTION_DAYS = 90
HISTORY_HOURS = 48
EASTERN = ZoneInfo("America/New_York")
CHECK_REGION = "us-east1"

_guard = threading.Lock()
_memory: dict[str, tuple[float, dict]] = {}


def reset_uptime_cache() -> None:
    with _guard:
        _memory.clear()


def prune_old_checks(session: Session, *, now: datetime | None = None) -> int:
    cutoff = (now or utcnow()) - timedelta(days=RAW_RETENTION_DAYS)
    result = session.execute(delete(UptimeCheck).where(UptimeCheck.checked_at < cutoff))
    return int(result.rowcount or 0)


def uptime_percent(states: list[str]) -> float | None:
    """Share of counted checks that were not down. Blocked and unknown are excluded."""
    counted = [state for state in states if state not in {SITE_BLOCKED, SITE_UNKNOWN, ""}]
    if not counted:
        return None
    good = sum(1 for state in counted if state in {SITE_UP, SITE_DEGRADED, SITE_REACHABLE})
    return round(100.0 * good / len(counted), 2)


def write_snapshot(session: Session, *, now: datetime | None = None) -> dict:
    payload = build_summary(session, now=now)
    captured = now or utcnow()
    row = session.get(UptimeSnapshot, SNAPSHOT_NAME)
    if row is None:
        session.add(UptimeSnapshot(name=SNAPSHOT_NAME, payload=payload, captured_at=captured))
    else:
        row.payload = payload
        row.captured_at = captured
    reset_uptime_cache()
    return payload


def load_summary(session: Session, *, now: datetime | None = None) -> dict:
    import time

    stamp = time.monotonic()
    with _guard:
        cached = _memory.get(SNAPSHOT_NAME)
        if cached and stamp - cached[0] < CACHE_TTL_SECONDS:
            return cached[1]
    row = session.get(UptimeSnapshot, SNAPSHOT_NAME)
    if row is not None and isinstance(row.payload, dict) and row.payload.get("sites") is not None:
        payload = row.payload
        first = (payload.get("sites") or [{}])[0]
        if "down" not in payload or "history_7d" not in first:
            payload = build_summary(session, now=now)
    else:
        payload = build_summary(session, now=now)
    with _guard:
        _memory[SNAPSHOT_NAME] = (stamp, payload)
    return payload


def build_summary(session: Session, *, now: datetime | None = None) -> dict:
    now = as_utc(now or utcnow())
    since = now - timedelta(days=30)
    rows = session.scalars(
        select(UptimeCheck)
        .where(UptimeCheck.checked_at >= since)
        .order_by(UptimeCheck.checked_at.asc())
    ).all()
    by_site: dict[str, list[UptimeCheck]] = {site.id: [] for site in SITES}
    last_checked: datetime | None = None
    for row in rows:
        if row.site_id in by_site:
            by_site[row.site_id].append(row)
        checked = as_utc(row.checked_at)
        if last_checked is None or checked > last_checked:
            last_checked = checked

    sites_out = [_site_summary(site, by_site[site.id], now) for site in SITES]
    down = [item for item in sites_out if item["state"] == SITE_DOWN]
    degraded = [item for item in sites_out if item["state"] == SITE_DEGRADED]
    down.sort(key=lambda item: item["name"])
    degraded.sort(key=lambda item: item["name"])
    attention = down + degraded
    grouped = []
    for group in GROUPS:
        members = [item for item in sites_out if item["group"] == group and item["state"] == SITE_UP]
        if members:
            grouped.append({"name": group, "sites": members})
    quiet = [
        item
        for item in sites_out
        if item["state"] in {SITE_REACHABLE, SITE_BLOCKED, SITE_UNKNOWN}
    ]
    quiet.sort(key=lambda item: (0 if item["state"] == SITE_REACHABLE else 1, item["name"]))

    counts = {
        "up": sum(1 for item in sites_out if item["state"] == SITE_UP),
        "degraded": sum(1 for item in sites_out if item["state"] == SITE_DEGRADED),
        "down": sum(1 for item in sites_out if item["state"] == SITE_DOWN),
        "reachable": sum(1 for item in sites_out if item["state"] == SITE_REACHABLE),
        "blocked": sum(1 for item in sites_out if item["state"] == SITE_BLOCKED),
        "unknown": sum(1 for item in sites_out if item["state"] == SITE_UNKNOWN),
        "sites": len(sites_out),
    }
    return {
        "generated_at": now.isoformat(),
        "last_checked_at": last_checked.isoformat() if last_checked else None,
        "last_checked_et": format_eastern(last_checked) if last_checked else None,
        "timezone": "America/New_York",
        "check_region": CHECK_REGION,
        "note": (
            "Checks run from a single cloud region (us-east1). "
            "Reachable means the checker could not read a real page or service API, "
            "but the site still answered. A robots.txt or favicon response alone is not treated as up, "
            "because those files can come from a CDN while the origin is down. "
            "That is not an outage. Blocked or unknown checks are left out of uptime percentages."
        ),
        "counts": counts,
        "attention": attention,
        "down": down,
        "degraded": degraded,
        "groups": grouped,
        "quiet": quiet,
        "sites": sites_out,
    }


def format_eastern(value: datetime | None) -> str | None:
    if value is None:
        return None
    local = as_utc(value).astimezone(EASTERN)
    zone = local.tzname() or "ET"
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{local.strftime('%b')} {local.day}, {local.year}, {hour}:{local.strftime('%M %p')} {zone}"


def format_duration(seconds: int | None) -> str | None:
    if seconds is None:
        return None
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours and minutes:
        return f"{hours}h {minutes}m"
    if hours:
        return f"{hours}h"
    if minutes:
        return f"{minutes}m"
    return f"{secs}s"


def _site_summary(site: Site, rows: list[UptimeCheck], now: datetime) -> dict:
    rounds = _rounds(rows)
    latest = rounds[-1] if rounds else None
    states_24h = _states_since(rounds, now - timedelta(hours=24))
    states_7d = _states_since(rounds, now - timedelta(days=7))
    states_30d = _states_since(rounds, now - timedelta(days=30))
    history = _history(rounds, now)
    history_7d = _history_hours(rounds, now, 24 * 7)
    history_30d = _history_days(rounds, now, 30)
    outage = _last_outage(rounds, now)
    response_ms = None
    if latest:
        times = [row.response_ms for row in latest["rows"] if row.response_ms is not None]
        if times:
            response_ms = int(sum(times) / len(times))
    state = latest["state"] if latest else SITE_UNKNOWN
    return {
        "id": site.id,
        "name": site.name,
        "publisher": site.publisher,
        "group": site.group,
        "homepage": site.homepage,
        "article": site.article,
        "state": state,
        "uptime_24h": uptime_percent(states_24h),
        "uptime_7d": uptime_percent(states_7d),
        "uptime_30d": uptime_percent(states_30d),
        "history": history,
        "history_7d": history_7d,
        "history_30d": history_30d,
        "response_ms": response_ms,
        "last_outage_started_at": outage["started_at"],
        "last_outage_started_et": outage["started_et"],
        "last_outage_duration_seconds": outage["duration_seconds"],
        "last_outage_duration": outage["duration"],
        "last_outage_ongoing": outage["ongoing"],
        "last_checked_at": latest["checked_at"].isoformat() if latest else None,
    }


def _rounds(rows: list[UptimeCheck]) -> list[dict]:
    grouped: dict[str, list[UptimeCheck]] = {}
    order: list[str] = []
    for row in rows:
        if row.round_id not in grouped:
            grouped[row.round_id] = []
            order.append(row.round_id)
        grouped[row.round_id].append(row)
    rounds = []
    for round_id in order:
        items = grouped[round_id]
        checked = as_utc(items[0].checked_at)
        state = items[0].site_state or SITE_UNKNOWN
        rounds.append({"round_id": round_id, "checked_at": checked, "state": state, "rows": items})
    rounds.sort(key=lambda item: item["checked_at"])
    return rounds


def _states_since(rounds: list[dict], since: datetime) -> list[str]:
    return [item["state"] for item in rounds if item["checked_at"] >= since]


def _history(rounds: list[dict], now: datetime) -> list[dict]:
    return _history_hours(rounds, now, HISTORY_HOURS)


def _history_hours(rounds: list[dict], now: datetime, hours: int) -> list[dict]:
    start = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=hours - 1)
    by_hour: dict[datetime, str] = {}
    for item in rounds:
        hour = item["checked_at"].astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        by_hour[hour] = item["state"]
    cells = []
    for offset in range(hours):
        hour = start + timedelta(hours=offset)
        cells.append({"hour": hour.isoformat(), "state": by_hour.get(hour, SITE_UNKNOWN)})
    return cells


def _history_days(rounds: list[dict], now: datetime, days: int) -> list[dict]:
    start = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    rank = {SITE_DOWN: 4, SITE_DEGRADED: 3, SITE_REACHABLE: 2, SITE_BLOCKED: 1, SITE_UNKNOWN: 0, SITE_UP: 0}
    by_day: dict[datetime, str] = {}
    for item in rounds:
        day = item["checked_at"].astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        current = by_day.get(day)
        if current is None or rank.get(item["state"], 0) > rank.get(current, 0):
            by_day[day] = item["state"]
    cells = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        cells.append({"day": day.isoformat(), "state": by_day.get(day, SITE_UNKNOWN)})
    return cells


def _last_outage(rounds: list[dict], now: datetime) -> dict:
    empty = {
        "started_at": None,
        "started_et": None,
        "duration_seconds": None,
        "duration": None,
        "ongoing": False,
    }
    if not rounds:
        return empty
    last_down_end = None
    last_down_start = None
    ongoing = False
    index = len(rounds) - 1
    while index >= 0 and rounds[index]["state"] != SITE_DOWN:
        index -= 1
    if index < 0:
        return empty
    last_down_end = rounds[index]["checked_at"]
    start_index = index
    while start_index > 0 and rounds[start_index - 1]["state"] == SITE_DOWN:
        start_index -= 1
    last_down_start = rounds[start_index]["checked_at"]
    ongoing = rounds[-1]["state"] == SITE_DOWN
    end = now if ongoing else last_down_end
    duration = int((end - last_down_start).total_seconds())
    if not ongoing:
        # Include the hour the site stayed down until the next successful round.
        if index + 1 < len(rounds):
            duration = int((rounds[index + 1]["checked_at"] - last_down_start).total_seconds())
        else:
            duration = max(duration, 3600)
    return {
        "started_at": last_down_start.isoformat(),
        "started_et": format_eastern(last_down_start),
        "duration_seconds": duration,
        "duration": format_duration(duration),
        "ongoing": ongoing,
    }
