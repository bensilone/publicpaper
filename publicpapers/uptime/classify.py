"""Classify one URL probe and combine the two URLs of a site.

Blocked (403, 429, captcha or bot-challenge pages) is unknown. It is not an
outage and it is left out of uptime percentages.
"""

from __future__ import annotations

from dataclasses import dataclass

SLOW_MS = 5000
URL_UP = "up"
URL_SLOW = "slow"
URL_FAIL = "fail"
URL_BLOCKED = "blocked"

SITE_UP = "up"
SITE_DEGRADED = "degraded"
SITE_DOWN = "down"
SITE_BLOCKED = "blocked"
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
        retryable = error_type in RETRYABLE
        state = URL_FAIL
        return ProbeResult(state, status_code, response_ms, error_type, retryable)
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
    if status_code is not None and 400 <= status_code <= 499:
        return ProbeResult(URL_FAIL, status_code, response_ms, "http_4xx", False)
    return ProbeResult(URL_FAIL, status_code, response_ms, error_type or "connection", True)


def combine_site_state(home: ProbeResult, article: ProbeResult) -> str:
    """Homepage plus one article URL.

    Down only when both fail after retries. One failure, a slow response, or
    a 5xx on the article alone is degraded. Both blocked is blocked.
    """
    states = (home.state, article.state)
    if states == (URL_BLOCKED, URL_BLOCKED):
        return SITE_BLOCKED
    fails = [item for item in (home, article) if item.state == URL_FAIL]
    if len(fails) == 2:
        return SITE_DOWN
    if fails:
        return SITE_DEGRADED
    if URL_SLOW in states:
        return SITE_DEGRADED
    if URL_BLOCKED in states:
        return SITE_DEGRADED
    if article.error_type == "http_5xx":
        return SITE_DEGRADED
    return SITE_UP


def url_record_state(result: ProbeResult) -> str:
    """Public per-URL state stored with each check row."""
    if result.state == URL_SLOW:
        return SITE_DEGRADED
    if result.state == URL_FAIL:
        return SITE_DOWN
    if result.state == URL_BLOCKED:
        return SITE_BLOCKED
    return SITE_UP
