"""Browser security headers for HTML, JSON, and static responses."""

from __future__ import annotations

HSTS = "max-age=31536000; includeSubDomains"
REFERRER_POLICY = "strict-origin-when-cross-origin"
# Fits the current pages: local CSS/JS, GitHub avatars, same-origin fetch.
# Inline scripts were moved to /static so script-src can stay 'self'.
CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' https://github.com https://avatars.githubusercontent.com data:; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)


def apply_security_headers(headers) -> None:
    headers["Strict-Transport-Security"] = HSTS
    headers["X-Content-Type-Options"] = "nosniff"
    headers["X-Frame-Options"] = "DENY"
    headers["Referrer-Policy"] = REFERRER_POLICY
    headers["Content-Security-Policy"] = CSP
