"""SSRF-safe HTTPS probe for the fixed uptime catalog.

Each hop resolves DNS once, rejects any non-public address, and connects to
that pinned IP. Host and SNI stay on the original hostname.
"""

from __future__ import annotations

import socket
import ssl
import time
from concurrent.futures import TimeoutError as FutureTimeout
from urllib.parse import urlparse

import httpx

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.rng.sources import _pinned_request, _require_public
from publicpapers.uptime.classify import ProbeResult, classify_probe, looks_like_login_url

USER_AGENT = (
    "PublicPaper-Uptime/0.1 (+https://publicpaper.org/about; "
    "mailto:contact@publicpaper.org)"
)
TIMEOUT_SECONDS = 12.0
MAX_BODY = 65_536
MAX_REDIRECTS = 12


def probe_url(
    url: str,
    *,
    timeout: float = TIMEOUT_SECONDS,
    user_agent: str = USER_AGENT,
    method: str = "GET",
) -> ProbeResult:
    started = time.perf_counter()
    current = url.strip()
    deadline = time.monotonic() + timeout
    seen: set[str] = set()
    saw_login = looks_like_login_url(current)
    verb = method.upper() if method.upper() in {"GET", "HEAD"} else "GET"
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            for _ in range(MAX_REDIRECTS + 1):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return _fail("timeout", started)
                marker = _redirect_key(current)
                if marker in seen:
                    return _blocked("redirect_loop", started)
                seen.add(marker)
                if looks_like_login_url(current):
                    saw_login = True
                pinned_ip = _require_public(current, deadline)
                connect_url, host_header, sni_hostname = _pinned_request(current, pinned_ip)
                with client.stream(
                    verb,
                    connect_url,
                    headers={
                        "User-Agent": user_agent,
                        "Accept": "text/html,application/json,application/xhtml+xml,*/*;q=0.8",
                        "Host": host_header,
                    },
                    timeout=remaining,
                    extensions={"sni_hostname": sni_hostname},
                ) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location") or ""
                        current = str(httpx.URL(current).join(location))
                        continue
                    body = b"" if verb == "HEAD" else _read_capped(response, deadline)
                    elapsed_ms = int((time.perf_counter() - started) * 1000)
                    headers = {key.lower(): value for key, value in response.headers.items()}
                    result = classify_probe(
                        status_code=response.status_code,
                        response_ms=elapsed_ms,
                        error_type=None,
                        headers=headers,
                        body=body,
                    )
                    if saw_login and result.state not in {"up", "slow"}:
                        return ProbeResult("blocked", result.status_code, result.response_ms, "login_redirect", False)
                    return result
            return _blocked("redirect_limit", started)
    except ExtractionError as exc:
        return _from_extraction(exc, started)
    except httpx.TimeoutException:
        return _fail("timeout", started)
    except ssl.SSLError:
        return _fail("tls", started)
    except httpx.ConnectError as exc:
        return _fail(_connect_error_type(exc), started)
    except httpx.HTTPError:
        return _fail("connection", started)
    except (socket.gaierror, FutureTimeout, TimeoutError):
        return _fail("dns", started)
    except OSError as exc:
        return _fail(_os_error_type(exc), started)
    return _fail("connection", started)


def _redirect_key(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"


def _read_capped(response: httpx.Response, deadline: float) -> bytes:
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        if time.monotonic() > deadline:
            break
        total += len(chunk)
        chunks.append(chunk)
        if total >= MAX_BODY:
            break
    return b"".join(chunks)[:MAX_BODY]


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _fail(error_type: str, started: float) -> ProbeResult:
    return classify_probe(
        status_code=None,
        response_ms=_elapsed_ms(started),
        error_type=error_type,
    )


def _blocked(error_type: str, started: float) -> ProbeResult:
    return classify_probe(
        status_code=None,
        response_ms=_elapsed_ms(started),
        error_type=error_type,
    )


def _from_extraction(exc: ExtractionError, started: float) -> ProbeResult:
    message = (exc.message if hasattr(exc, "message") else str(exc)).casefold()
    code = getattr(exc, "code", "") or ""
    if "did not resolve" in message:
        return _fail("dns", started)
    if "could not be downloaded" in message:
        return _fail("timeout", started)
    if code == "source_unavailable":
        return _fail("dns", started)
    if "public" in message or code == "bad_file_url":
        return _fail("connection", started)
    return _fail("connection", started)


def _connect_error_type(exc: BaseException) -> str:
    text = str(exc).casefold()
    cause = exc.__cause__ or exc.__context__
    if isinstance(cause, ssl.SSLError) or "ssl" in text or "tls" in text or "certificate" in text:
        return "tls"
    if "refused" in text:
        return "connection_refused"
    if "name or service not known" in text or "nodename nor servname" in text or "getaddrinfo" in text:
        return "dns"
    if "timed out" in text:
        return "timeout"
    return "connection"


def _os_error_type(exc: OSError) -> str:
    text = str(exc).casefold()
    if "refused" in text:
        return "connection_refused"
    if "timed out" in text:
        return "timeout"
    return "connection"
