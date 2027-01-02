"""Structured request-error logs. Tokens and secrets stay out of the line."""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid

from starlette.requests import Request
from starlette.responses import Response

logger = logging.getLogger("publicpapers")

_LOGGED_503 = frozenset({"check_inconclusive", "upstream_unavailable"})


def hash_contributor_id(contributor_id: str | None) -> str | None:
    """Short digest of a contributor id. The raw id is not logged."""
    if not contributor_id:
        return None
    digest = hashlib.sha256(f"contributor:{contributor_id}".encode("utf-8")).hexdigest()
    return digest[:16]


def request_id_for(request: Request) -> str:
    """Prefer an incoming request or trace id, otherwise mint one."""
    incoming = (request.headers.get("x-request-id") or "").strip()
    if incoming:
        return incoming[:128]
    trace = (request.headers.get("x-cloud-trace-context") or "").strip()
    if trace:
        return trace.split("/", 1)[0][:128]
    existing = getattr(request.state, "request_id", None)
    if existing:
        return str(existing)
    minted = uuid.uuid4().hex
    request.state.request_id = minted
    return minted


def error_code_from_response(request: Request, response: Response) -> str:
    stored = getattr(request.state, "error_code", None)
    if stored:
        return str(stored)
    body = getattr(response, "body", None)
    if not body:
        return "http_error"
    try:
        payload = json.loads(body)
    except (TypeError, ValueError, json.JSONDecodeError):
        return "http_error"
    if isinstance(payload, dict):
        code = payload.get("error")
        if isinstance(code, str) and code:
            return code
    return "http_error"


def should_log_response(status: int, code: str) -> bool:
    if status >= 500:
        return True
    return status == 503 and code in _LOGGED_503


def log_application_error(
    request: Request,
    *,
    status: int,
    code: str,
    latency_ms: float,
) -> None:
    """One JSON line: code, route, request id, latency, hashed contributor."""
    contributor = hash_contributor_id(getattr(request.state, "contributor_id", None))
    line = {
        "event": "application_error",
        "status": int(status),
        "error": code,
        "route": request.url.path,
        "request_id": request_id_for(request),
        "latency_ms": round(float(latency_ms), 3),
        "contributor": contributor,
    }
    logger.error("%s", json.dumps(line, separators=(",", ":"), sort_keys=True))


def mark_request_start(request: Request) -> None:
    request.state.request_started = time.perf_counter()
    request.state.request_id = request_id_for(request)


def latency_ms(request: Request) -> float:
    started = getattr(request.state, "request_started", None)
    if started is None:
        return 0.0
    return (time.perf_counter() - float(started)) * 1000.0
