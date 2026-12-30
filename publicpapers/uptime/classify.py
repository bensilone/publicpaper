"""Classify one URL probe and combine the probes of a site.

Blocked (403, 429, captcha or bot-challenge pages) is not an outage.
A 403/429/challenge still means the servers answered, so the site can be
shown as reachable. Down is reserved for timeouts, DNS/TLS/connection
failures, and 5xx after retries.
"""

from __future__ import annotations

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
            return ProbeResult(URL_BLOCKED, status_code, response_ms, error_type, False)
        retryable = error_type in RETRYABLE
        return ProbeResult(URL_FAIL, status_code, response_ms, error_type, retryable)
    if looks_like_challenge(status_code, headers, body):
        return ProbeResult(URL_BLOCKED, status_code, response_ms, "challenge", False)
    if status_code in {403, 429}:
        return ProbeResult(URL_BLOCKED, status_code, response_ms, f"http_{status_code}", False)
    if status_code is not None and 500 <= status_code <= 599:
        return ProbeResult(URL_FAIL, status_code, response_ms, "http_5xx", True)
    if status_code is not None and 200 <= status_code <= 399:
        if response_ms is not None and response_ms >= slow_ms:
            return ProbeResult(URL_SLOW, status_code, response_ms, None, False)
        return ProbeResult(URL_UP, status_code, response_ms, None, False)
    if status_code in CATALOG_STATUSES:
        return ProbeResult(URL_UNKNOWN, status_code, response_ms, f"http_{status_code}", False)
    if status_code is not None and 400 <= status_code <= 499:
        return ProbeResult(URL_BLOCKED, status_code, response_ms, f"http_{status_code}", False)
    return ProbeResult(URL_FAIL, status_code, response_ms, error_type or "connection", True)


def is_down_probe(result: ProbeResult) -> bool:
    return result.state == URL_FAIL and (result.error_type in DOWN_ERRORS or result.error_type is None)


def combine_site_state(
    home: ProbeResult,
    article: ProbeResult,
    extras: tuple[ProbeResult, ...] | list[ProbeResult] = (),
) -> str:
    """Combine homepage, article, and optional polite extra probes.

    Down only when every probe failed with timeout, DNS/TLS/connection, or 5xx.
    A catalog 404/405/410 does not make the site degraded. A bot wall that
    still answered is reachable, not down.
    """
    probes = (home, article, *tuple(extras))
    usable = [item for item in probes if item.state != URL_UNKNOWN]
    if not usable:
        return SITE_UNKNOWN
    if all(is_down_probe(item) for item in usable):
        return SITE_DOWN
    ups = [item for item in usable if item.state in {URL_UP, URL_SLOW}]
    fails = [item for item in usable if is_down_probe(item)]
    blocked = [item for item in usable if item.state == URL_BLOCKED]
    if ups:
        if fails or any(item.state == URL_SLOW for item in ups):
            return SITE_DEGRADED
        # A blocked article next to an up homepage is still a partial problem,
        # unless the block is only a catalog miss, which is already unknown.
        if blocked and not extras:
            return SITE_DEGRADED
        if blocked and extras and not any(item.state in {URL_UP, URL_SLOW} for item in extras):
            return SITE_DEGRADED
        return SITE_UP
    if fails:
        return SITE_DEGRADED
    if blocked:
        return SITE_REACHABLE
    return SITE_UNKNOWN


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
