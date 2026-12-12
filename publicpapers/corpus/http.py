"""Polite HTTP for corpus sources. Every request sends a contact address."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager

import httpx

from publicpapers.intake.fetch import UpstreamError, user_agent

# Requests per second. Europe PMC and NCBI ask callers to identify themselves
# and stay well under the ceiling. PLOS Search is 10 requests per minute.
# bioRxiv and medRxiv share one request per second. PMC OA on AWS is open
# data; 8/s keeps a single job from looking like a scrape.
HOST_RATES: tuple[tuple[str, float], ...] = (
    ("ftp.ebi.ac.uk", 1.0),
    ("ebi.ac.uk", 4.0),
    ("europepmc.org", 4.0),
    ("eutils.ncbi.nlm.nih.gov", 3.0),
    ("ncbi.nlm.nih.gov", 3.0),
    ("pmc-oa-opendata.s3.amazonaws.com", 8.0),
    ("pmc-oa-opendata.s3.us-east-1.amazonaws.com", 8.0),
    ("api.openalex.org", 8.0),
    ("api.crossref.org", 5.0),
    ("api.biorxiv.org", 1.0),
    ("api.medrxiv.org", 1.0),
    ("api.plos.org", 1.0 / 6.0),
    ("journals.plos.org", 1.0),
    ("www.biorxiv.org", 1.0),
    ("www.medrxiv.org", 1.0),
)


class Limiter:
    def __init__(self, per_second: float, *, pace: bool):
        self.min_interval = 0.0 if per_second <= 0 else 1.0 / per_second
        self.pace = pace
        self.next_at = 0.0

    def wait(self) -> None:
        if not self.pace or self.min_interval <= 0:
            return
        now = time.monotonic()
        if now < self.next_at:
            time.sleep(self.next_at - now)
        self.next_at = time.monotonic() + self.min_interval


class PoliteClient:
    def __init__(self, contact: str, *, client: httpx.Client | None = None, pace: bool = True):
        self.contact = contact
        self.pace = pace
        self.client = client or httpx.Client(
            timeout=120.0,
            follow_redirects=True,
            headers={
                "User-Agent": user_agent(contact),
                "Accept": "application/xml, application/json, text/html, */*",
            },
        )
        self._limiters = {
            host: Limiter(rate, pace=pace) for host, rate in HOST_RATES
        }
        self._default = Limiter(1.0, pace=pace)

    def close(self) -> None:
        self.client.close()

    @contextmanager
    def open_stream(self, url: str, *, params: dict | None = None) -> Iterator["_ChunkReader"]:
        """Stream a response body. The caller reads it; the whole object is not buffered."""
        limiter = self._limiter(url)
        last: Exception | None = None
        for attempt in range(5):
            limiter.wait()
            try:
                manager = self.client.stream("GET", url, params=params)
                response = manager.__enter__()
            except httpx.HTTPError as exc:
                last = exc
                if self.pace:
                    time.sleep(min(2**attempt, 30))
                continue
            try:
                if response.status_code in {429, 500, 502, 503, 504}:
                    response.read()
                    last = UpstreamError(f"status_{response.status_code}")
                    if self.pace:
                        time.sleep(_retry_delay(response, attempt))
                    continue
                if response.status_code != 200:
                    response.read()
                    raise UpstreamError(f"status_{response.status_code}")
                yield _ChunkReader(response.iter_bytes(64 * 1024))
                return
            finally:
                manager.__exit__(None, None, None)
        raise UpstreamError("retries_exhausted") from last

    def get(self, url: str, *, params: dict | None = None) -> httpx.Response:
        limiter = self._limiter(url)
        last: Exception | None = None
        for attempt in range(5):
            limiter.wait()
            try:
                response = self.client.get(url, params=params)
            except httpx.HTTPError as exc:
                last = exc
                if self.pace:
                    time.sleep(min(2**attempt, 30))
                continue
            if response.status_code in {429, 500, 502, 503, 504}:
                last = UpstreamError(f"status_{response.status_code}")
                if self.pace:
                    time.sleep(_retry_delay(response, attempt))
                continue
            return response
        raise UpstreamError("retries_exhausted") from last

    def get_json(self, url: str, *, params: dict | None = None) -> dict:
        response = self.get(url, params=params)
        if response.status_code != 200:
            raise UpstreamError(f"status_{response.status_code}")
        payload = response.json()
        if not isinstance(payload, dict):
            raise UpstreamError("not_json_object")
        return payload

    def get_text(self, url: str) -> str:
        response = self.get(url)
        if response.status_code != 200:
            raise UpstreamError(f"status_{response.status_code}")
        return response.text

    def _limiter(self, url: str) -> Limiter:
        host = (httpx.URL(url).host or "").lower()
        if host in self._limiters:
            return self._limiters[host]
        for known, limiter in self._limiters.items():
            if host.endswith("." + known):
                return limiter
        return self._default


class _ChunkReader:
    """File-like view of an iterator of chunks. Only the unread tail is kept."""

    def __init__(self, chunks):
        self._chunks = iter(chunks)
        self._buf = bytearray()
        self._eof = False

    def read(self, n: int = -1) -> bytes:
        if n == 0:
            return b""
        if n is None or n < 0:
            parts = [bytes(self._buf)]
            self._buf.clear()
            for chunk in self._chunks:
                parts.append(chunk)
            self._eof = True
            return b"".join(parts)
        while not self._eof and len(self._buf) < n:
            try:
                self._buf.extend(next(self._chunks))
            except StopIteration:
                self._eof = True
                break
        take = min(n, len(self._buf))
        out = bytes(self._buf[:take])
        del self._buf[:take]
        return out


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    raw = (response.headers.get("Retry-After") or "").strip()
    if raw.isdigit():
        return min(float(raw), 120.0)
    return float(min(2**attempt, 30))
