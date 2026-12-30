"""Visitor suggestions for sites to add to the uptime catalog.

A suggestion is stored for a person to review. It is never copied into the
monitored list automatically. The raw client IP is not stored.
"""

from __future__ import annotations

import hashlib
import ipaddress
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from publicpapers.models import UptimeSuggestion
from publicpapers.service import ApiError, new_id, utcnow

MAX_URL = 2048
MAX_NAME = 120
MAX_NOTE = 500
STATUS_PENDING = "pending"
STATUS_ADDED = "added"
STATUS_REJECTED = "rejected"
STATUSES = frozenset({STATUS_PENDING, STATUS_ADDED, STATUS_REJECTED})
_BLOCKED_HOSTS = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
    }
)
_BLOCKED_SUFFIXES = (".local", ".internal", ".localhost", ".lan", ".home")


def hash_client_ip(ip: str, secret: str) -> str:
    material = f"{secret}:uptime-suggest:{(ip or 'unknown').strip()}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def validate_suggestion_url(raw: str) -> str:
    url = (raw or "").strip()
    if not url:
        raise ApiError(400, "bad_url", "Enter a site URL.")
    if len(url) > MAX_URL:
        raise ApiError(400, "bad_url", "That URL is too long.")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ApiError(400, "bad_url", "Use an http or https URL.")
    if parsed.username or parsed.password:
        raise ApiError(400, "bad_url", "Use a URL without a username or password.")
    host = (parsed.hostname or "").strip().rstrip(".").casefold()
    if not host:
        raise ApiError(400, "bad_url", "That URL needs a public host name.")
    if host in _BLOCKED_HOSTS or host.endswith(_BLOCKED_SUFFIXES):
        raise ApiError(400, "bad_url", "Use a public website URL.")
    if "." not in host and ":" not in host:
        raise ApiError(400, "bad_url", "Use a public website URL.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise ApiError(400, "bad_url", "Use a public website URL.")
    return url


def _clip(value: str | None, limit: int) -> str | None:
    text = (value or "").strip()
    if not text:
        return None
    if len(text) > limit:
        raise ApiError(400, "bad_suggestion", f"Use at most {limit} characters.")
    return text


def create_suggestion(
    session: Session,
    *,
    url: str,
    name: str | None = None,
    note: str | None = None,
    ip: str,
    secret: str,
    honeypot: str | None = None,
) -> dict:
    """Store a pending suggestion, or pretend to when the honeypot is filled."""
    if (honeypot or "").strip():
        return {"ok": True, "stored": False}
    clean_url = validate_suggestion_url(url)
    clean_name = _clip(name, MAX_NAME)
    clean_note = _clip(note, MAX_NOTE)
    row = UptimeSuggestion(
        id=new_id(),
        url=clean_url,
        name=clean_name,
        note=clean_note,
        ip_hash=hash_client_ip(ip, secret),
        status=STATUS_PENDING,
        created_at=utcnow(),
    )
    session.add(row)
    session.commit()
    return {"ok": True, "stored": True, "id": row.id}


def list_suggestions(session: Session, *, status: str | None = STATUS_PENDING) -> list[dict]:
    query = select(UptimeSuggestion).order_by(UptimeSuggestion.created_at.asc())
    if status:
        if status not in STATUSES:
            raise ApiError(400, "bad_status", "status is pending, added, or rejected.")
        query = query.where(UptimeSuggestion.status == status)
    rows = session.scalars(query).all()
    return [_public_row(row) for row in rows]


def _public_row(row: UptimeSuggestion) -> dict:
    return {
        "id": row.id,
        "url": row.url,
        "name": row.name,
        "note": row.note,
        "status": row.status,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "ip_hash": row.ip_hash,
    }
