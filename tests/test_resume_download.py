"""A dropped Europe PMC body is resumed, and a dead archive does not stop the run."""

from __future__ import annotations

import gzip
import io
from contextlib import contextmanager

import httpx

from publicpapers.corpus.http import DownloadFailed, ResumableStream
from publicpapers.corpus.parse import iter_archive_members
from publicpapers.corpus.sources import EuropePmcBackfill


def _article(title: str) -> bytes:
    return (
        f"<article><front><article-title>{title}</article-title></front></article>"
    ).encode()


def _gzip_pair() -> tuple[bytes, int]:
    first = gzip.compress(b"<articles>" + _article("One title here"))
    second = gzip.compress(_article("Two title here") + b"</articles>")
    return first + second, len(first)


class _Handle:
    def __init__(self, status: int, headers: dict[str, str], reader):
        self.status = status
        self.headers = headers
        self.reader = reader
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _CutReader:
    """Returns `data` up to `cut`, then raises, matching a peer that hangs up."""

    def __init__(self, data: bytes, cut: int, error: Exception):
        self.data = data
        self.cut = cut
        self.pos = 0
        self.error = error

    def read(self, n: int = -1) -> bytes:
        if self.pos >= self.cut:
            raise self.error
        if n is None or n < 0:
            n = self.cut - self.pos
        n = min(n, self.cut - self.pos)
        chunk = self.data[self.pos : self.pos + n]
        self.pos += len(chunk)
        return chunk


class _RangeClient:
    pace = False

    def __init__(self, blob: bytes, cut: int, *, ignore_range: bool = False):
        self.blob = blob
        self.cut = cut
        self.ignore_range = ignore_range
        self.ranges: list[int] = []

    def connect_stream(self, url: str, *, headers: dict[str, str] | None = None, accept_partial: bool = False):
        del url, accept_partial
        headers = headers or {}
        if "Range" in headers:
            start = int(headers["Range"].split("=", 1)[1].split("-", 1)[0])
            self.ranges.append(start)
            if self.ignore_range:
                return _Handle(200, {"Content-Length": str(len(self.blob))}, io.BytesIO(self.blob))
            rest = self.blob[start:]
            return _Handle(
                206,
                {
                    "Content-Range": f"bytes {start}-{len(self.blob) - 1}/{len(self.blob)}",
                    "Content-Length": str(len(rest)),
                },
                io.BytesIO(rest),
            )
        return _Handle(
            200,
            {"Content-Length": str(len(self.blob))},
            _CutReader(self.blob, self.cut, httpx.RemoteProtocolError("peer closed")),
        )


def test_range_resume_finishes_a_split_gzip():
    blob, cut = _gzip_pair()
    client = _RangeClient(blob, cut)
    articles = list(iter_archive_members(ResumableStream(client, "https://ftp.ebi.ac.uk/oa/PMC1_PMC2.xml.gz"), "PMC1_PMC2.xml.gz"))
    assert len(articles) == 2
    assert b"One title here" in articles[0]
    assert b"Two title here" in articles[1]
    assert client.ranges == [cut]


def test_ignored_range_restarts_without_duplicating_articles():
    blob, cut = _gzip_pair()
    opens = {"n": 0}

    class Http(_RangeClient):
        @contextmanager
        def open_resumable(self, url: str):
            del url
            opens["n"] += 1
            if opens["n"] == 1:
                yield ResumableStream(self, "https://ftp.ebi.ac.uk/oa/PMC1_PMC2.xml.gz")
            else:
                yield io.BytesIO(self.blob)

    http = Http(blob, cut, ignore_range=True)
    source = EuropePmcBackfill(http, batch_size=1, require_checkable=False)
    steps = list(source._archive("PMC1_PMC2.xml.gz", 0, None))
    titles = [draft.title for _cursor, batch in steps for draft in batch]
    assert titles == ["One title here", "Two title here"]
    assert steps[-1][0] == "PMC1_PMC2.xml.gz#done"
    assert opens["n"] == 2


def test_repeated_failure_skips_the_archive_and_continues():
    blob, _cut = _gzip_pair()

    class Http:
        pace = False

        def get_text(self, url: str) -> str:
            del url
            return '<a href="PMC100_PMC200.xml.gz">old</a><a href="PMC300_PMC400.xml.gz">new</a>'

        @contextmanager
        def open_resumable(self, url: str):
            if "PMC300_PMC400" in url:
                raise DownloadFailed(url)
            yield io.BytesIO(blob)

    source = EuropePmcBackfill(Http(), batch_size=25, require_checkable=False)
    steps = list(source.batches("", None))
    cursors = [cursor for cursor, _batch in steps]
    assert "PMC300_PMC400.xml.gz#done" in cursors
    assert cursors[-1] == "PMC100_PMC200.xml.gz#done"
    titles = [draft.title for _cursor, batch in steps for draft in batch]
    assert titles == ["One title here", "Two title here"]
