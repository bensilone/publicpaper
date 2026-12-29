"""Confirm submitted values against a public supplementary file.

CSV and XLSX are read as tables. SAV and DTA are scanned for a run of
little-endian floats that round to the printed values. The download is
https-only and refuses private addresses.
"""

from __future__ import annotations

import gzip
import io
import ipaddress
import socket
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from xml.etree import ElementTree

import httpx
import numpy as np

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.numbers import canon_decimal, decimal_places, parse_reported, round_half_up
from publicpapers.grounding import number_spans

_MAX_BYTES = 5_000_000
_MAX_DECOMPRESSED = 20_000_000
_FETCH_DEADLINE = 20.0
_DNS_TIMEOUT = 3.0
_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def fetch_public_url(url: str) -> bytes:
    """Download one public https document. Redirects are checked again.

    Each hop resolves DNS once, rejects any non-public address, and connects
    to that pinned IP. Host and SNI stay on the original hostname so a later
    rebinding lookup cannot move the connection.
    """
    current = url.strip()
    deadline = time.monotonic() + _FETCH_DEADLINE
    with httpx.Client(timeout=_remaining(deadline), follow_redirects=False) as client:
        for _ in range(4):
            pinned_ip = _require_public(current, deadline)
            remaining = _remaining(deadline)
            connect_url, host_header, sni_hostname = _pinned_request(current, pinned_ip)
            try:
                with client.stream(
                    "GET",
                    connect_url,
                    headers={"User-Agent": "PublicPaper/0.1", "Host": host_header},
                    timeout=remaining,
                    extensions={"sni_hostname": sni_hostname},
                ) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location") or ""
                        current = str(httpx.URL(current).join(location))
                        continue
                    if response.status_code != 200:
                        raise ExtractionError(
                            "source_unavailable",
                            "The public file did not return a document. The lease is still open.",
                        )
                    body = _read_capped(response, deadline)
            except ExtractionError:
                raise
            except httpx.HTTPError as exc:
                raise ExtractionError(
                    "source_unavailable",
                    "The public file could not be downloaded. The lease is still open.",
                ) from exc
            return body
    raise ExtractionError(
        "source_unavailable",
        "The public file could not be downloaded. The lease is still open.",
    )


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise ExtractionError(
            "source_unavailable",
            "The public file could not be downloaded. The lease is still open.",
        )
    return left


def _read_capped(response: httpx.Response, deadline: float) -> bytes:
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        if time.monotonic() > deadline:
            raise ExtractionError(
                "source_unavailable",
                "The public file could not be downloaded. The lease is still open.",
            )
        total += len(chunk)
        if total > _MAX_BYTES:
            raise ExtractionError(
                "source_too_large",
                "The public file is larger than 5 MB. The lease is still open.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _require_public(url: str, deadline: float | None = None) -> str:
    """Resolve ``url`` once and return one public IP. Every answer must be public."""
    parsed = httpx.URL(url)
    if parsed.scheme != "https" or not parsed.host or parsed.userinfo:
        raise ExtractionError(
            "bad_file_url",
            "file_url must be an https URL with no username or password.",
        )
    host = parsed.host
    if host.endswith(".") or host.endswith(".local") or host.endswith(".internal"):
        raise ExtractionError("bad_file_url", "file_url must be a public https URL.")
    timeout = _DNS_TIMEOUT
    if deadline is not None:
        timeout = min(timeout, _remaining(deadline))
    try:
        infos = _resolve(host, parsed.port or 443, timeout)
    except (socket.gaierror, FutureTimeout, TimeoutError) as exc:
        raise ExtractionError(
            "source_unavailable",
            "The public file host did not resolve. The lease is still open.",
        ) from exc
    pinned = ""
    if not infos:
        raise ExtractionError(
            "source_unavailable",
            "The public file host did not resolve. The lease is still open.",
        )
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            raise ExtractionError("bad_file_url", "file_url must be a public https URL.")
        if not pinned:
            pinned = str(address)
    return pinned


def _pinned_request(url: str, pinned_ip: str) -> tuple[str, str, str]:
    """URL that connects to ``pinned_ip``, plus Host and SNI for the original name."""
    parsed = httpx.URL(url)
    host = parsed.host or ""
    port = parsed.port
    ip_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    connect = parsed.copy_with(host=ip_host)
    if port and port != 443:
        host_header = f"{host}:{port}"
    else:
        host_header = host
    return str(connect), host_header, host


def _resolve(host: str, port: int, timeout: float):
    """Resolve ``host`` or raise TimeoutError without waiting on a stuck lookup.

    ``ThreadPoolExecutor`` as a context manager calls ``shutdown(wait=True)``,
    which would block until ``getaddrinfo`` returned even after the timeout.
    """
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
        return future.result(timeout=timeout)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def tables_from_payload(payload: bytes) -> list[list[list[str]]]:
    """CSV, TSV, or XLSX tables. An unreadable file is an empty list."""
    body = _gunzip(payload)
    if body[:2] == b"PK":
        return _xlsx_tables(body)
    text = _text(body)
    rows = _split_table(text)
    return [rows] if rows else []


def _xlsx_tables(payload: bytes) -> list[list[list[str]]]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
    except zipfile.BadZipFile:
        return []
    shared: list[str] = []
    if "xl/sharedStrings.xml" in archive.namelist():
        root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
        for item in root.findall("m:si", _NS):
            shared.append("".join(node.text or "" for node in item.iterfind(".//m:t", _NS)))
    tables: list[list[list[str]]] = []
    sheets = [name for name in archive.namelist() if name.startswith("xl/worksheets/sheet")]
    for name in sheets:
        rows = _xlsx_rows(ElementTree.fromstring(archive.read(name)), shared)
        if rows:
            tables.append(rows)
    return tables


def values_in_payload(payload: bytes, column: str, values: list[str]) -> bool:
    """True when ``values`` are a contiguous column, or a float run, in ``payload``."""
    body = _gunzip(payload)
    if body[:2] == b"PK" and _xlsx_has_column(body, column, values):
        return True
    text = _text(body)
    if text and _text_has_sequence(text, column, values):
        return True
    return _float_run(body, values)


def _gunzip(payload: bytes) -> bytes:
    if payload[:2] != b"\x1f\x8b":
        return payload
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(payload)) as handle:
            body = handle.read(_MAX_DECOMPRESSED + 1)
    except gzip.BadGzipFile:
        return payload
    if len(body) > _MAX_DECOMPRESSED:
        return payload[:0]
    return body


def _text(payload: bytes) -> str:
    if payload[:2] == b"PK":
        return ""
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return payload.decode("latin-1", errors="replace")


def _cell_matches(cell: str, printed: str) -> bool:
    try:
        if canon_decimal(cell) == canon_decimal(printed):
            return True
        places = decimal_places(printed)
        return round_half_up(parse_reported(cell), places) == parse_reported(printed)
    except ExtractionError:
        return False


def _text_has_sequence(text: str, column: str, values: list[str]) -> bool:
    rows = _split_table(text)
    if rows and _column_run(rows, column, values):
        return True
    cursor = 0
    for value in values:
        spans = number_spans(value, text)
        span = next((item for item in spans if item[0] >= cursor), None)
        if span is None:
            return False
        cursor = span[1]
    return True


def _split_table(text: str) -> list[list[str]]:
    sample = text[:4000]
    if "\t" in sample:
        delimiter = "\t"
    elif "," in sample:
        delimiter = ","
    else:
        return []
    rows: list[list[str]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        rows.append([cell.strip().strip('"') for cell in line.split(delimiter)])
        if len(rows) > 100_000:
            break
    return rows


def _column_run(rows: list[list[str]], column: str, values: list[str]) -> bool:
    width = max(len(row) for row in rows)
    headers = [cell.casefold() for cell in rows[0]]
    wanted = column.casefold()
    indices = list(range(width))
    if wanted in headers:
        indices = [headers.index(wanted)]
    body = rows[1:] if wanted in headers else rows
    for index in indices:
        cells = [row[index] for row in body if index < len(row)]
        if _contiguous(cells, values):
            return True
    return False


def _contiguous(cells: list[str], values: list[str]) -> bool:
    n = len(values)
    if len(cells) < n:
        return False
    for start in range(len(cells) - n + 1):
        if all(_cell_matches(cells[start + i], values[i]) for i in range(n)):
            return True
    return False


def _xlsx_has_column(payload: bytes, column: str, values: list[str]) -> bool:
    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
    except zipfile.BadZipFile:
        return False
    shared: list[str] = []
    if "xl/sharedStrings.xml" in archive.namelist():
        root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
        for item in root.findall("m:si", _NS):
            shared.append("".join(node.text or "" for node in item.iterfind(".//m:t", _NS)))
    sheets = [name for name in archive.namelist() if name.startswith("xl/worksheets/sheet")]
    for name in sheets:
        rows = _xlsx_rows(ElementTree.fromstring(archive.read(name)), shared)
        if rows and _column_run(rows, column, values):
            return True
    return False


def _xlsx_rows(root: ElementTree.Element, shared: list[str]) -> list[list[str]]:
    rows: list[list[str]] = []
    for row in root.findall("m:sheetData/m:row", _NS):
        cells: dict[int, str] = {}
        for cell in row.findall("m:c", _NS):
            ref = cell.get("r") or "A1"
            letters = "".join(ch for ch in ref if ch.isalpha())
            index = 0
            for ch in letters:
                index = index * 26 + (ord(ch.upper()) - 64)
            value = cell.find("m:v", _NS)
            text = "" if value is None or value.text is None else value.text
            if cell.get("t") == "s" and text.isdigit():
                pos = int(text)
                text = shared[pos] if pos < len(shared) else text
            cells[index - 1] = text
        if not cells:
            continue
        width = max(cells) + 1
        rows.append([cells.get(i, "") for i in range(width)])
    return rows


def _float_run(payload: bytes, values: list[str]) -> bool:
    targets = np.array([float(parse_reported(value)) for value in values], dtype=np.float64)
    places = [decimal_places(value) for value in values]
    for dtype, width in (("<f8", 8), ("<f4", 4)):
        for align in range(width):
            rest = payload[align:]
            count = len(rest) // width
            if count < targets.size:
                continue
            view = np.frombuffer(rest[: count * width], dtype=dtype)
            usable = view[: view.size - targets.size + 1]
            tol = 0.5 * 10 ** (-places[0]) + 1e-5
            hits = np.nonzero(np.abs(usable.astype(np.float64) - targets[0]) <= tol)[0]
            for hit in hits[:4000]:
                window = view[hit : hit + targets.size].astype(np.float64)
                if _rounds(window, values):
                    return True
    return False


def _rounds(window: np.ndarray, values: list[str]) -> bool:
    from decimal import Decimal

    for value, raw in zip(window, values):
        places = decimal_places(raw)
        try:
            rounded = round_half_up(Decimal(float(value)), places)
        except Exception:
            return False
        if rounded != parse_reported(raw):
            return False
    return True
