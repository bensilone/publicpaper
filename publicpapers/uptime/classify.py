"""Classify one URL probe and combine the probes of a site.

Blocked (403, 429, captcha or bot-challenge pages) is not an outage.
A 403/429/challenge still means the servers answered, so the site can be
shown as reachable. Down is reserved for timeouts, DNS/TLS/connection
failures, and 5xx after retries.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from urllib.parse import urlparse

SLOW_MS = 5000
URL_UP = "up"
URL_SLOW = "slow"
URL_FAIL = "fail"
URL_BLOCKED = "blocked"
URL_UNKNOWN = "unknown"

SITE_UP = "up"
SITE_DEGRADED = "degraded"
SITE_DOWN = "down"
SITE_BLOCKED = "blocked"
SITE_REACHABLE = "reachable"
SITE_UNKNOWN = "unknown"

RETRYABLE = frozenset(
    {
        "timeout",
        "dns",
        "tls",
        "connection_refused",
        "connection",
        "http_5xx",
    }
)
CATALOG_STATUSES = frozenset({404, 405, 410})
DOWN_ERRORS = frozenset(
    {
        "timeout",
        "dns",
        "tls",
        "connection_refused",
        "connection",
        "http_5xx",
    }
)

_CHALLENGE_MARKERS = (
    "cf-browser-verification",
    "cf-challenge",
    "challenge-platform",
    "cdn-cgi/challenge",
    "just a moment...",
    "attention required! | cloudflare",
    "_cf_chl",
    "cf-mitigated",
    "px-captcha",
    "perimeterx",
    "_pxcaptcha",
    "pardon our interruption",
    "akamai bot manager",
    "errors.edgesuite.net",
    "please complete the captcha",
    "g-recaptcha",
    "hcaptcha.com",
    "why have i been blocked",
)
_LOGIN_HOST_MARKERS = (
    "idp.",
    "login.",
    "signin.",
    "sso.",
    "auth.",
    "accounts.",
    "id.elsevier.com",
    "idp.springer.com",
)
_LOGIN_PATH_MARKERS = (
    "/login",
    "/signin",
    "/sign-in",
    "/sso",
    "/oauth",
    "/authorize",
    "/authorization",
    "/consent",
    "/cas/",
    "/saml",
    "/callback",
)


@dataclass(frozen=True)
class ProbeResult:
    state: str
    status_code: int | None
    response_ms: int | None
    error_type: str | None
    retryable: bool = False
    body: bytes = b""


def looks_like_challenge(status_code: int | None, headers: dict[str, str], body: bytes) -> bool:
    mitigated = (headers.get("cf-mitigated") or headers.get("Cf-Mitigated") or "").lower()
    if mitigated == "challenge":
        return True
    sample = body[:8192].decode("utf-8", errors="ignore").casefold()
    if any(marker in sample for marker in _CHALLENGE_MARKERS):
        return True
    server = (headers.get("server") or headers.get("Server") or "").casefold()
    if status_code in {403, 429, 503} and ("cloudflare" in server or "akamai" in server):
        if "captcha" in sample or "challenge" in sample or "access denied" in sample:
            return True
    return False


def looks_like_login_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").casefold()
    path = (parsed.path or "").casefold()
    query = (parsed.query or "").casefold()
    if any(marker in host for marker in _LOGIN_HOST_MARKERS):
        return True
    if any(marker in path for marker in _LOGIN_PATH_MARKERS):
        return True
    if "oauth" in query or "saml" in query or "openid" in query:
        return True
    return False


def classify_probe(
    *,
    status_code: int | None,
    response_ms: int | None,
    error_type: str | None,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    slow_ms: int = SLOW_MS,
) -> ProbeResult:
    headers = headers or {}
    if error_type:
        if error_type in {"redirect_limit", "redirect_loop", "login_redirect"}:
            return ProbeResult(URL_BLOCKED, status_code, response_ms, error_type, False, body)
        retryable = error_type in RETRYABLE
        return ProbeResult(URL_FAIL, status_code, response_ms, error_type, retryable, body)
    if looks_like_challenge(status_code, headers, body):
        return ProbeResult(URL_BLOCKED, status_code, response_ms, "challenge", False, body)
    if status_code in {403, 429}:
        return ProbeResult(URL_BLOCKED, status_code, response_ms, f"http_{status_code}", False, body)
    if status_code is not None and 500 <= status_code <= 599:
        return ProbeResult(URL_FAIL, status_code, response_ms, "http_5xx", True, body)
    if status_code is not None and 200 <= status_code <= 399:
        if response_ms is not None and response_ms >= slow_ms:
            return ProbeResult(URL_SLOW, status_code, response_ms, None, False, body)
        return ProbeResult(URL_UP, status_code, response_ms, None, False, body)
    if status_code in CATALOG_STATUSES:
        return ProbeResult(URL_UNKNOWN, status_code, response_ms, f"http_{status_code}", False, body)
    if status_code is not None and 400 <= status_code <= 499:
        return ProbeResult(URL_BLOCKED, status_code, response_ms, f"http_{status_code}", False, body)
    return ProbeResult(URL_FAIL, status_code, response_ms, error_type or "connection", True, body)


def api_content_ok(result: ProbeResult) -> bool:
    """True when an API probe returned JSON from the service itself."""
    if result.state not in {URL_UP, URL_SLOW}:
        return False
    sample = (result.body or b"").lstrip()
    if sample[:1] not in {b"{", b"["}:
        return False
    try:
        json.loads((result.body or b"").decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return True


def is_down_probe(result: ProbeResult) -> bool:
    return result.state == URL_FAIL and (result.error_type in DOWN_ERRORS or result.error_type is None)


def combine_site_state(
    home: ProbeResult,
    article: ProbeResult,
    extras: tuple[ProbeResult, ...] | list[ProbeResult] = (),
    api: ProbeResult | None = None,
) -> str:
    """Combine homepage, article, edge probes, and an optional service API.

    Up requires a real homepage or article response, or a site-owned API that
    returned valid JSON. A 200 from robots.txt, favicon.ico, or HEAD alone is
    reachable: those files can come from a CDN while the origin is down.
    Down only when every probe failed with timeout, DNS/TLS/connection, or 5xx.
    """
    edge = tuple(extras)
    probes = (home, article, *edge, *((api,) if api is not None else ()))
    usable = [item for item in probes if item.state != URL_UNKNOWN]
    if not usable:
        return SITE_UNKNOWN
    if all(is_down_probe(item) for item in usable):
        return SITE_DOWN

    page_ups = [item for item in (home, article) if item.state in {URL_UP, URL_SLOW}]
    page_fails = [item for item in (home, article) if is_down_probe(item)]
    page_blocked = [item for item in (home, article) if item.state == URL_BLOCKED]
    api_up = api is not None and api_content_ok(api)

    if page_ups or api_up:
        if page_fails or any(item.state == URL_SLOW for item in page_ups) or (api is not None and api.state == URL_SLOW and api_up):
            return SITE_DEGRADED
        if page_blocked and not api_up:
            return SITE_DEGRADED
        if page_blocked and api_up and not page_ups:
            return SITE_UP
        return SITE_UP
    if page_fails or (api is not None and is_down_probe(api)):
        # A real probe failed, but something else answered, so this is not a full outage.
        if any(item.state in {URL_BLOCKED, URL_UP, URL_SLOW} for item in usable):
            return SITE_DEGRADED
        return SITE_DOWN
    return SITE_REACHABLE


def url_record_state(result: ProbeResult) -> str:
    """Public per-URL state stored with each check row."""
    if result.state == URL_SLOW:
        return SITE_DEGRADED
    if result.state == URL_FAIL:
        return SITE_DOWN
    if result.state == URL_BLOCKED:
        return SITE_BLOCKED
    if result.state == URL_UNKNOWN:
        return SITE_UNKNOWN
    return SITE_UP
