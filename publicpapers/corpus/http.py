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


class RateLimited(Exception):
    """The host asked us to stop. Callers must not sleep on this."""

    def __init__(self, host: str):
        self.host = host
        super().__init__(host)


class DownloadFailed(Exception):
    """A body could not be finished after resumed attempts."""


class RangeIgnored(Exception):
    """The server sent the whole object again instead of the missing bytes."""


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


class _Breaker:
    """Per-host cool-down. Tripping logs once; later calls skip until it expires."""

    def __init__(self):
        self._until: dict[str, float] = {}

    def allow(self, host: str) -> bool:
        return time.monotonic() >= self._until.get(host, 0.0)

    def trip(self, host: str, seconds: float) -> None:
        now = time.monotonic()
        cool = min(max(float(seconds), 1.0), 24 * 3600)
        if now < self._until.get(host, 0.0):
            self._until[host] = max(self._until[host], now + cool)
            return
        self._until[host] = now + cool
        print(
            f"WARNING corpus {host} rate limit; skipping that host for {int(cool)}s",
            flush=True,
        )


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
        self._breaker = _Breaker()

    def set_rate(self, host: str, per_second: float) -> None:
        self._limiters[host] = Limiter(per_second, pace=self.pace)

    def breaker_allow(self, host: str) -> bool:
        return self._breaker.allow(host)

    def close(self) -> None:
        self.client.close()

    @contextmanager
    def open_resumable(self, url: str) -> Iterator["ResumableStream"]:
        """Byte stream that continues with HTTP Range after a dropped body."""
        stream = ResumableStream(self, url)
        try:
            yield stream
        finally:
            stream.close()

    def connect_stream(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        accept_partial: bool = False,
    ) -> "_LiveResponse":
        """Open one response and return it. The caller closes it.

        200 is always accepted. 206 is accepted only when `accept_partial` is set.
        """
        host = _host(url)
        if not self._breaker.allow(host):
            raise RateLimited(host)
        limiter = self._limiter(url)
        last: Exception | None = None
        for attempt in range(3):
            limiter.wait()
            try:
                manager = self.client.stream("GET", url, headers=headers)
                response = manager.__enter__()
            except httpx.HTTPError as exc:
                last = exc
                if attempt == 2:
                    break
                if self.pace:
                    time.sleep(min(2**attempt, 1))
                continue
            ok = response.status_code == 200 or (accept_partial and response.status_code == 206)
            closed = False
            try:
                if response.status_code == 429 or _budget_exhausted(response.headers):
                    self._breaker.trip(host, _cooldown_seconds(response.headers))
                    if response.status_code == 429:
                        response.read()
                        manager.__exit__(None, None, None)
                        closed = True
                        raise RateLimited(host)
                if response.status_code in {500, 502, 503, 504}:
                    response.read()
                    manager.__exit__(None, None, None)
                    closed = True
                    last = UpstreamError(f"status_{response.status_code}")
                    if attempt == 2:
                        break
                    if self.pace:
                        time.sleep(1)
                    continue
                if not ok:
                    response.read()
                    manager.__exit__(None, None, None)
                    closed = True
                    raise UpstreamError(f"status_{response.status_code}")
                reader = _ChunkReader(response.iter_bytes(64 * 1024))
                return _LiveResponse(manager, response, reader)
            except Exception:
                if not closed:
                    manager.__exit__(None, None, None)
                raise
        raise UpstreamError("retries_exhausted") from last

    @contextmanager
    def open_stream(self, url: str, *, params: dict | None = None) -> Iterator["_ChunkReader"]:
        """Stream a response body. The caller reads it; the whole object is not buffered."""
        host = _host(url)
        if not self._breaker.allow(host):
            raise RateLimited(host)
        limiter = self._limiter(url)
        last: Exception | None = None
        for attempt in range(3):
            limiter.wait()
            try:
                manager = self.client.stream("GET", url, params=params)
                response = manager.__enter__()
            except httpx.HTTPError as exc:
                last = exc
                if attempt == 2:
                    break
                if self.pace:
                    time.sleep(min(2**attempt, 1))
                continue
            try:
                if response.status_code == 429 or _budget_exhausted(response.headers):
                    self._breaker.trip(host, _cooldown_seconds(response.headers))
                    if response.status_code == 429:
                        response.read()
                        raise RateLimited(host)
                if response.status_code in {500, 502, 503, 504}:
                    response.read()
                    last = UpstreamError(f"status_{response.status_code}")
                    if attempt == 2:
                        break
                    if self.pace:
                        time.sleep(1)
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
        host = _host(url)
        if not self._breaker.allow(host):
            raise RateLimited(host)
        limiter = self._limiter(url)
        last: Exception | None = None
        for attempt in range(3):
            limiter.wait()
            try:
                response = self.client.get(url, params=params)
            except httpx.HTTPError as exc:
                last = exc
                if attempt == 2:
                    break
                if self.pace:
                    time.sleep(min(2**attempt, 1))
                continue
            if response.status_code == 429 or _budget_exhausted(response.headers):
                self._breaker.trip(host, _cooldown_seconds(response.headers))
                if response.status_code == 429:
                    raise RateLimited(host)
            if response.status_code in {500, 502, 503, 504}:
                last = UpstreamError(f"status_{response.status_code}")
                if attempt == 2:
                    break
                if self.pace:
                    time.sleep(1)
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
        raw = response.content
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            encoding = response.encoding or "utf-8"
            return raw.decode(encoding, errors="replace")

    def _limiter(self, url: str) -> Limiter:
        host = _host(url)
        if host in self._limiters:
            return self._limiters[host]
        for known, limiter in self._limiters.items():
            if host.endswith("." + known):
                return limiter
        return self._default


class _LiveResponse:
    def __init__(self, manager, response: httpx.Response, reader: "_ChunkReader"):
        self.status = response.status_code
        self.headers = response.headers
        self.reader = reader
        self._manager = manager
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._manager.__exit__(None, None, None)


class ResumableStream:
    """A file-like body. A dropped connection resumes with Range: bytes=N-.

    The decompressor above this object keeps its own state, so the resumed
    bytes must continue at the first byte it has not already consumed.
    """

    def __init__(self, client: PoliteClient, url: str, *, same_offset_limit: int = 5, max_resumes: int = 20):
        self.client = client
        self.url = url
        self.same_offset_limit = same_offset_limit
        self.max_resumes = max_resumes
        self.offset = 0
        self.total: int | None = None
        self._live: _LiveResponse | None = None
        self._resumes = 0
        self._failures_here = 0
        self._failure_offset = -1
        self._open(first=True)

    def read(self, n: int = -1) -> bytes:
        if n == 0:
            return b""
        while True:
            try:
                data = self._live.reader.read(n) if self._live is not None else b""
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                self._recover(exc)
                continue
            if data:
                self.offset += len(data)
                self._failures_here = 0
                return data
            if self.total is None or self.offset >= self.total:
                return b""
            self._recover(DownloadFailed(f"truncated at {self.offset}"))

    def close(self) -> None:
        if self._live is not None:
            self._live.close()
            self._live = None

    def _recover(self, exc: Exception) -> None:
        if self.offset != self._failure_offset:
            self._failures_here = 0
            self._failure_offset = self.offset
        self._failures_here += 1
        self._resumes += 1
        self.close()
        if self._failures_here >= self.same_offset_limit or self._resumes > self.max_resumes:
            raise DownloadFailed(f"{_host(self.url)} at byte {self.offset}") from exc
        print(
            f"corpus download interrupted at byte {self.offset}; resuming { _host(self.url)}",
            flush=True,
        )
        if self.client.pace:
            time.sleep(min(2**self._failures_here, 30))
        self._open(first=False)

    def _open(self, *, first: bool) -> None:
        headers = {"Accept-Encoding": "identity"}
        if not first:
            headers["Range"] = f"bytes={self.offset}-"
        live = self.client.connect_stream(
            self.url,
            headers=headers,
            accept_partial=not first,
        )
        try:
            if live.status == 206:
                start, _end, total = _parse_content_range(live.headers.get("Content-Range"))
                if start != self.offset:
                    raise RangeIgnored(self.url)
                if total is not None:
                    self.total = total
            elif live.status == 200 and not first:
                raise RangeIgnored(self.url)
            elif live.status == 200 and first:
                length = live.headers.get("Content-Length")
                if length and length.isdigit():
                    self.total = int(length)
            else:
                raise UpstreamError(f"status_{live.status}")
        except Exception:
            live.close()
            raise
        self._live = live


def _parse_content_range(value: str | None) -> tuple[int, int, int | None]:
    if not value:
        raise RangeIgnored("missing Content-Range")
    text = value.strip()
    # bytes START-END/TOTAL or bytes START-END/*
    prefix, _, spec = text.partition(" ")
    if prefix.lower() != "bytes" or "-" not in spec or "/" not in spec:
        raise RangeIgnored(value)
    start_text, _, rest = spec.partition("-")
    end_text, _, total_text = rest.partition("/")
    try:
        start = int(start_text)
        end = int(end_text)
    except ValueError as exc:
        raise RangeIgnored(value) from exc
    total = None if total_text == "*" else int(total_text)
    return start, end, total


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


def _host(url: str) -> str:
    return (httpx.URL(url).host or "").lower()


# OpenAlex sends x-ratelimit-onetime-remaining and x-ratelimit-prepaid-remaining-usd
# as 0 on every successful keyed response. Only the primary remaining counters
# mean the budget is actually spent.
_REMAINING_HEADERS = frozenset(
    {
        "x-ratelimit-remaining",
        "ratelimit-remaining",
        "x-rate-limit-remaining",
        "x-ratelimit-remaining-usd",
    }
)


def credit_remaining(headers: httpx.Headers) -> float | None:
    """Daily request credits still unused, from the count header only.

    The dollar remaining headers are a balance, not a request count. They are
    not a reason to stop a job early.
    """
    for key in ("x-ratelimit-remaining", "ratelimit-remaining", "x-rate-limit-remaining"):
        raw = headers.get(key)
        if raw is None:
            continue
        try:
            return float(raw)
        except ValueError:
            continue
    return None


def _budget_exhausted(headers: httpx.Headers) -> bool:
    """True when a primary remaining-credit header is present and already at zero.

    A 200 is still returned to the caller. The breaker only blocks later calls.
    """
    for key, value in headers.items():
        if key.lower() not in _REMAINING_HEADERS:
            continue
        try:
            if float(value) <= 0:
                return True
        except ValueError:
            continue
    return False


def _cooldown_seconds(headers: httpx.Headers) -> float:
    """Seconds to stay away. Honors Retry-After and a reset header, capped at a day."""
    delays: list[float] = []
    retry = _delay_value(headers.get("Retry-After"))
    if retry is not None:
        delays.append(retry)
    for key, value in headers.items():
        name = key.lower()
        if "reset" not in name:
            continue
        if not any(token in name for token in ("rate", "credit", "budget", "quota")):
            continue
        parsed = _delay_value(value)
        if parsed is not None:
            delays.append(parsed)
    if not delays:
        return 60.0
    return min(max(delays), 24 * 3600)


def _delay_value(raw: str | None) -> float | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    if number > 1_000_000_000:
        return max(0.0, number - time.time())
    return max(0.0, number)
