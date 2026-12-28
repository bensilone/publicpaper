"""Open-access sources, in priority order.

Europe PMC's OA FTP subset is the bulk path. PMC OA on AWS fills gaps and
records supplementary-file links. bioRxiv and medRxiv use their public APIs,
not the requester-pays S3 dumps. PLOS is paged through the Solr API that
covers the allofplos corpus, at PLOS's published rate limit.
"""

from __future__ import annotations

import json
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from datetime import date, timedelta

import httpx

from publicpapers.corpus.http import DownloadFailed, PoliteClient, RangeIgnored, RateLimited
from publicpapers.corpus.parse import (
    archives_from,
    draft_from_biorxiv,
    draft_from_europepmc_result,
    draft_from_plos,
    draft_from_pmc_metadata,
    draft_from_xml,
    europepmc_article_url,
    europepmc_xml_url,
    iter_archive_members,
    parse_list_objects,
    parse_oa_listing,
    pmc_oa_https_url,
)
from publicpapers.corpus.pipeline import Known
from publicpapers.corpus.records import CorpusDraft
from publicpapers.intake.fetch import UpstreamError

OA_LISTING = "https://ftp.ebi.ac.uk/pub/databases/pmc/oa/"
OA_ARCHIVE = "https://ftp.ebi.ac.uk/pub/databases/pmc/oa/"
EPMC_SEARCH = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
PMC_S3 = "https://pmc-oa-opendata.s3.amazonaws.com/"
ESEARCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
BIORXIV_API = "https://api.biorxiv.org/details"
PLOS_SEARCH = "https://api.plos.org/search"

DEFAULT_SOURCES = ("europepmc", "pmc_oa", "biorxiv", "medrxiv", "plos")
_MAX_XML = 20_000_000
# A batch of index rows, not a batch of full texts. 8 MiB of JATS is enough
# to commit often and stay far under a 1 GiB process.
_BATCH_BYTES = 8 * 1024 * 1024
# A real OA gzip is megabytes. Below this, an empty or error body can be skipped.
# At or above it, zero articles means the splitter missed the format: do not
# mark the archive done.
_NONTRIVIAL_ARCHIVE_BYTES = 64 * 1024
# A dropped Europe PMC body is resumed in place. These are full restarts,
# used when Range is ignored or the resumed body still will not finish.
_ARCHIVE_ATTEMPTS = 3


class ArchiveParseMiss(Exception):
    """A non-trivial archive produced no articles. The checkpoint must not advance."""


class DraftBatch:
    """Index rows held until the next commit. Full text is capped by byte size."""

    def __init__(self, limit: int, max_bytes: int = _BATCH_BYTES):
        self.limit = limit
        self.max_bytes = max_bytes
        self.drafts: list[CorpusDraft] = []
        self.nbytes = 0

    def add(self, draft: CorpusDraft) -> None:
        self.drafts.append(draft)
        self.nbytes += len(draft.xml or b"")

    def ready(self) -> bool:
        return len(self.drafts) >= self.limit or self.nbytes >= self.max_bytes

    def take(self) -> list[CorpusDraft]:
        out = self.drafts
        self.drafts = []
        self.nbytes = 0
        return out


class CountingReader:
    """Counts bytes pulled from a stream. Only the caller's buffer is retained."""

    def __init__(self, raw):
        self.raw = raw
        self.n = 0

    def read(self, n: int = -1) -> bytes:
        data = self.raw.read(n)
        self.n += len(data or b"")
        return data


def archive_may_finish(yielded: int, bytes_read: int) -> bool:
    """False when a sizable download produced no articles."""
    if yielded > 0:
        return True
    return bytes_read < _NONTRIVIAL_ARCHIVE_BYTES


def iter_limited_batches(members, *, start_index: int, batch_size: int, build):
    """Walk archive members. Yield (articles_consumed, drafts) every batch.

    `start_index` is how many members a previous run already consumed. A full
    restart of a gzip has to read those members again and drop them. The cursor
    is the count consumed, which is where the next run resumes.
    """
    batch = DraftBatch(batch_size)
    seen = 0
    for xml in members:
        if seen < start_index:
            seen += 1
            del xml
            continue
        seen += 1
        draft = build(xml)
        del xml
        if draft is not None:
            batch.add(draft)
        if batch.ready() or seen % batch_size == 0:
            yield seen, batch.take()
    yield seen, batch.take()


def build_sources(
    http: PoliteClient,
    names: list[str],
    *,
    mode: str,
    batch_size: int,
    require_checkable: bool,
) -> list:
    chosen = names or list(DEFAULT_SOURCES)
    built = []
    for name in chosen:
        if name not in DEFAULT_SOURCES:
            raise ValueError(f"unknown source {name}")
        if mode == "sync":
            built.append(_sync_source(name, http, batch_size, require_checkable))
        else:
            built.append(_backfill_source(name, http, batch_size, require_checkable))
    return built


def _backfill_source(name: str, http: PoliteClient, batch_size: int, require_checkable: bool):
    if name == "europepmc":
        return EuropePmcBackfill(http, batch_size=batch_size, require_checkable=require_checkable)
    if name == "pmc_oa":
        return PmcOaBackfill(http, batch_size=batch_size, require_checkable=require_checkable)
    if name in {"biorxiv", "medrxiv"}:
        return PreprintBackfill(http, server=name, batch_size=batch_size, require_checkable=require_checkable)
    return PlosBackfill(http, batch_size=batch_size, require_checkable=require_checkable)


def _sync_source(name: str, http: PoliteClient, batch_size: int, require_checkable: bool):
    if name == "europepmc":
        return EuropePmcSync(http, batch_size=batch_size, require_checkable=require_checkable)
    if name == "pmc_oa":
        return PmcOaSync(http, batch_size=batch_size, require_checkable=require_checkable)
    if name in {"biorxiv", "medrxiv"}:
        return PreprintSync(http, server=name, batch_size=batch_size, require_checkable=require_checkable)
    return PlosSync(http, batch_size=batch_size, require_checkable=require_checkable)


class EuropePmcBackfill:
    name = "europepmc"

    def __init__(self, http: PoliteClient, *, batch_size: int, require_checkable: bool):
        self.http = http
        self.batch_size = batch_size
        self.require_checkable = require_checkable

    def batches(self, cursor: str, known: Known | None = None) -> Iterator[tuple[str, list[CorpusDraft]]]:
        names = parse_oa_listing(self.http.get_text(OA_LISTING))
        pending, start_index = archives_from(names, cursor)
        first = True
        for name in pending:
            index = start_index if first else 0
            first = False
            yield from self._archive(name, index, known)

    def _archive(self, name: str, start_index: int, known: Known | None):
        """Download one gzip. A dropped body is resumed; repeated failure skips it."""
        index = start_index
        url = OA_ARCHIVE + name
        for attempt in range(1, _ARCHIVE_ATTEMPTS + 1):
            try:
                with self.http.open_resumable(url) as raw:
                    for cursor, batch in self._walk(name, raw, index, known):
                        if not cursor.endswith("#done"):
                            index = int(cursor.rsplit("#", 1)[-1])
                        yield cursor, batch
                        if cursor.endswith("#done"):
                            return
                return
            except ArchiveParseMiss:
                raise
            except RateLimited:
                raise
            except (DownloadFailed, RangeIgnored, UpstreamError, httpx.TransportError, httpx.TimeoutException) as exc:
                if isinstance(exc, UpstreamError) and str(exc).startswith("status_4"):
                    print(f"corpus europepmc skipped archive {name} {exc}", flush=True)
                    yield f"{name}#done", []
                    return
                print(
                    f"WARNING corpus europepmc {name} download attempt "
                    f"{attempt}/{_ARCHIVE_ATTEMPTS} failed at article {index}: "
                    f"{exc.__class__.__name__}",
                    flush=True,
                )
                if attempt == _ARCHIVE_ATTEMPTS:
                    print(
                        f"WARNING corpus europepmc giving up on {name} after "
                        f"{_ARCHIVE_ATTEMPTS} attempts; moving to the next archive",
                        flush=True,
                    )
                    yield f"{name}#done", []
                    return
                if getattr(self.http, "pace", True):
                    time.sleep(min(2**attempt, 30))

    def _walk(self, name: str, raw, start_index: int, known: Known | None):
        counted = CountingReader(raw)
        yielded = 0
        previous: tuple[int, list[CorpusDraft]] | None = None
        parse_error: ET.ParseError | None = None

        def members():
            nonlocal yielded
            for xml in iter_archive_members(counted, name):
                yielded += 1
                yield xml

        try:
            steps = iter_limited_batches(
                members(),
                start_index=start_index,
                batch_size=self.batch_size,
                build=lambda xml: self._draft(xml, known),
            )
            for seen, batch in steps:
                if previous is not None:
                    yield f"{name}#{previous[0]}", previous[1]
                previous = (seen, batch)
        except ET.ParseError as exc:
            parse_error = exc
            print(f"corpus europepmc unreadable archive {name}", flush=True)
        print(
            f"corpus europepmc {name} yielded {yielded} articles from {counted.n} bytes",
            flush=True,
        )
        if not archive_may_finish(yielded, counted.n):
            print(
                f"WARNING corpus europepmc {name} read {counted.n} bytes and yielded "
                "0 articles; checkpoint left in place",
                flush=True,
            )
            raise ArchiveParseMiss(name) from parse_error
        if parse_error is not None and yielded > 0:
            raise parse_error
        if previous is None:
            yield f"{name}#done", []
        else:
            yield f"{name}#done", previous[1]

    def _draft(self, xml: bytes, known: Known | None) -> CorpusDraft | None:
        if len(xml) > _MAX_XML:
            return None
        draft = draft_from_xml(
            xml,
            source=self.name,
            source_url="",
            xml_url=None,
            source_open=True,
            default_field="medicine",
            require_checkable=self.require_checkable,
        )
        if draft is None:
            return None
        if draft.pmcid:
            draft.source_url = europepmc_article_url(draft.pmcid)
            draft.xml_url = europepmc_xml_url(draft.pmcid)
        elif draft.doi:
            draft.source_url = f"https://doi.org/{draft.doi}"
        if known and known(doi=draft.doi, pmcid=draft.pmcid, pmid=draft.pmid):
            return None
        return draft


class EuropePmcSync:
    name = "europepmc"

    def __init__(self, http: PoliteClient, *, batch_size: int, require_checkable: bool):
        self.http = http
        self.batch_size = batch_size
        self.require_checkable = require_checkable

    def batches(self, cursor: str, known: Known | None = None) -> Iterator[tuple[str, list[CorpusDraft]]]:
        state = _load_json(cursor)
        today = date.today()
        if not state or state.get("done"):
            since = (today - timedelta(days=2)).isoformat()
            until = today.isoformat()
            mark = "*"
        else:
            since = str(state.get("since") or (today - timedelta(days=2)).isoformat())
            until = str(state.get("until") or today.isoformat())
            mark = str(state.get("cursor") or "*")
        query = f"OPEN_ACCESS:y HAS_FT:y FIRST_PDATE:[{since} TO {until}]"
        while True:
            payload = self.http.get_json(
                EPMC_SEARCH,
                params={
                    "query": query,
                    "format": "json",
                    "resultType": "core",
                    "pageSize": "25",
                    "cursorMark": mark,
                    "sort": "P_PDATE_D asc",
                },
            )
            results = (payload.get("resultList") or {}).get("result") or []
            batch = DraftBatch(self.batch_size)
            page_mark = mark
            for result in results:
                if not isinstance(result, dict):
                    continue
                draft = self._one(result, known)
                if draft is not None:
                    batch.add(draft)
                if batch.ready():
                    # Same cursor: a restart re-reads this page. Inserts are idempotent.
                    yield json.dumps({"since": since, "until": until, "cursor": page_mark, "done": False}), batch.take()
            nxt = payload.get("nextCursorMark")
            if not results or not nxt or nxt == mark:
                yield json.dumps({"since": since, "until": until, "cursor": "", "done": True}), batch.take()
                return
            mark = str(nxt)
            yield json.dumps({"since": since, "until": until, "cursor": mark, "done": False}), batch.take()

    def _one(self, result: dict, known: Known | None) -> CorpusDraft | None:
        meta = draft_from_europepmc_result(result)
        if not meta["open"] or not meta["pmcid"]:
            return None
        if known and known(doi=meta["doi"], pmcid=meta["pmcid"], pmid=meta["pmid"]):
            return None
        response = self.http.get(europepmc_xml_url(meta["pmcid"]))
        if response.status_code != 200:
            return None
        return draft_from_xml(
            response.content,
            source=self.name,
            source_url=europepmc_article_url(meta["pmcid"]),
            xml_url=europepmc_xml_url(meta["pmcid"]),
            source_open=True,
            default_field="medicine",
            require_checkable=self.require_checkable,
            pmcid=meta["pmcid"],
            pmid=meta["pmid"],
            doi=meta["doi"],
            journal=meta["journal"],
            license_hint=meta["license"],
            supplementary_hint=meta["has_suppl"],
        )


class PmcOaBackfill:
    name = "pmc_oa"

    def __init__(self, http: PoliteClient, *, batch_size: int, require_checkable: bool):
        self.http = http
        self.batch_size = batch_size
        self.require_checkable = require_checkable

    def batches(self, cursor: str, known: Known | None = None) -> Iterator[tuple[str, list[CorpusDraft]]]:
        if cursor == "done":
            return
        state = _load_json(cursor)
        token = state.get("token") or None
        skip = int(state.get("skip") or 0)
        while True:
            params = {"list-type": "2", "prefix": "metadata/", "max-keys": "1000"}
            if token:
                params["continuation-token"] = token
            response = self.http.get(PMC_S3, params=params)
            if response.status_code != 200:
                raise UpstreamError(f"pmc_list_{response.status_code}")
            keys, nxt = parse_list_objects(response.content)
            batch = DraftBatch(self.batch_size)
            for index, key in enumerate(keys):
                if index < skip:
                    continue
                if not key.startswith("metadata/") or not key.endswith(".json"):
                    continue
                draft = self._key(key, known)
                if draft is not None:
                    batch.add(draft)
                if batch.ready():
                    yield json.dumps({"token": token, "skip": index + 1}), batch.take()
            skip = 0
            if nxt:
                yield json.dumps({"token": nxt, "skip": 0}), batch.take()
                token = nxt
                continue
            yield "done", batch.take()
            return

    def _key(self, key: str, known: Known | None) -> CorpusDraft | None:
        from publicpapers.corpus.dedupe import clean_pmcid

        pmcid = clean_pmcid(key)
        if pmcid and known and known(pmcid=pmcid):
            return None
        meta = self.http.get_json(PMC_S3 + key)
        return _pmc_draft(self.http, meta, require_checkable=self.require_checkable, known=known)


class PmcOaSync:
    name = "pmc_oa"

    def __init__(self, http: PoliteClient, *, batch_size: int, require_checkable: bool):
        self.http = http
        self.batch_size = batch_size
        self.require_checkable = require_checkable

    def batches(self, cursor: str, known: Known | None = None) -> Iterator[tuple[str, list[CorpusDraft]]]:
        today = date.today()
        if not cursor or cursor == "done":
            day = today - timedelta(days=1)
            offset = 0
        else:
            day_text, _, offset_text = cursor.partition(":")
            day = date.fromisoformat(day_text)
            offset = int(offset_text or "0")
        while day <= today:
            term = (
                f"{day.year}/{day.month}/{day.day}[pmcrdat] AND "
                "(open_access[Filter] OR author_manuscript[Filter])"
            )
            payload = self.http.get_json(
                ESEARCH,
                params={
                    "db": "pmc",
                    "term": term,
                    "retmode": "json",
                    "retmax": "200",
                    "retstart": str(offset),
                },
            )
            result = payload.get("esearchresult") or {}
            id_list = result.get("idlist") or []
            drafts: list[CorpusDraft] = []
            for raw in id_list:
                draft = _pmc_id(self.http, str(raw), require_checkable=self.require_checkable, known=known)
                if draft is not None:
                    drafts.append(draft)
            if len(id_list) < 200:
                day = day + timedelta(days=1)
                offset = 0
                nxt = "done" if day > today else f"{day.isoformat()}:0"
            else:
                offset += len(id_list)
                nxt = f"{day.isoformat()}:{offset}"
            yield nxt, drafts
            if nxt == "done":
                return


class PreprintBackfill:
    def __init__(self, http: PoliteClient, *, server: str, batch_size: int, require_checkable: bool):
        self.http = http
        self.name = server
        self.server = server
        self.batch_size = batch_size
        self.require_checkable = require_checkable

    def batches(self, cursor: str, known: Known | None = None) -> Iterator[tuple[str, list[CorpusDraft]]]:
        start = date(2019, 6, 1) if self.server == "medrxiv" else date(2013, 11, 1)
        yield from _preprint_pages(
            self.http,
            server=self.server,
            cursor=cursor,
            start=start,
            end=date.today(),
            batch_size=self.batch_size,
            require_checkable=self.require_checkable,
            known=known,
        )


class PreprintSync:
    def __init__(self, http: PoliteClient, *, server: str, batch_size: int, require_checkable: bool):
        self.http = http
        self.name = server
        self.server = server
        self.batch_size = batch_size
        self.require_checkable = require_checkable

    def batches(self, cursor: str, known: Known | None = None) -> Iterator[tuple[str, list[CorpusDraft]]]:
        # A finished sync starts again at the overlapping window. `done` is not resumed.
        resume = "" if cursor == "done" else cursor
        yield from _preprint_pages(
            self.http,
            server=self.server,
            cursor=resume,
            start=date.today() - timedelta(days=3),
            end=date.today(),
            batch_size=self.batch_size,
            require_checkable=self.require_checkable,
            known=known,
        )


class PlosBackfill:
    name = "plos"

    def __init__(self, http: PoliteClient, *, batch_size: int, require_checkable: bool):
        self.http = http
        self.batch_size = batch_size
        self.require_checkable = require_checkable

    def batches(self, cursor: str, known: Known | None = None) -> Iterator[tuple[str, list[CorpusDraft]]]:
        start = int(cursor or "0")
        if cursor == "done":
            return
        yield from _plos_pages(
            self.http,
            start=start,
            query='doc_type:full AND article_type:"Research Article"',
            batch_size=self.batch_size,
            require_checkable=self.require_checkable,
            known=known,
        )


class PlosSync:
    name = "plos"

    def __init__(self, http: PoliteClient, *, batch_size: int, require_checkable: bool):
        self.http = http
        self.batch_size = batch_size
        self.require_checkable = require_checkable

    def batches(self, cursor: str, known: Known | None = None) -> Iterator[tuple[str, list[CorpusDraft]]]:
        if cursor == "done":
            cursor = ""
        start = int(cursor or "0")
        since = (date.today() - timedelta(days=3)).isoformat() + "T00:00:00Z"
        query = f'doc_type:full AND publication_date:[{since} TO NOW]'
        yield from _plos_pages(
            self.http,
            start=start,
            query=query,
            batch_size=self.batch_size,
            require_checkable=self.require_checkable,
            known=known,
        )


def _pmc_draft(http: PoliteClient, meta: dict, *, require_checkable: bool, known: Known | None) -> CorpusDraft | None:
    draft = draft_from_pmc_metadata(meta, require_checkable=False)
    if draft is None:
        return None
    if known and known(doi=draft.doi, pmcid=draft.pmcid, pmid=draft.pmid):
        return None
    if draft.retracted:
        return draft
    xml_url = pmc_oa_https_url(draft.xml_url) if draft.xml_url else ""
    if xml_url:
        draft.xml_url = xml_url
    if not xml_url:
        if require_checkable and not draft.checkable:
            return None
        return draft
    if not _http_url(xml_url):
        if require_checkable and not draft.checkable:
            return None
        return draft
    try:
        response = http.get(xml_url)
    except httpx.UnsupportedProtocol:
        if require_checkable and not draft.checkable:
            return None
        return draft
    if response.status_code != 200 or len(response.content) > _MAX_XML:
        if require_checkable and not draft.checkable:
            return None
        return draft
    scanned = draft_from_xml(
        response.content,
        source="pmc_oa",
        source_url=draft.source_url,
        xml_url=xml_url,
        source_open=True,
        default_field=draft.field,
        require_checkable=require_checkable,
        pmcid=draft.pmcid,
        pmid=draft.pmid,
        doi=draft.doi,
        journal=draft.journal,
        license_hint=draft.license_raw,
        supplementary_hint=draft.has_supplementary,
        retracted=draft.retracted,
    )
    return scanned


def _pmc_id(http: PoliteClient, numeric_id: str, *, require_checkable: bool, known: Known | None) -> CorpusDraft | None:
    from publicpapers.corpus.dedupe import clean_pmcid

    pmcid = clean_pmcid(numeric_id)
    if pmcid and known and known(pmcid=pmcid):
        return None
    listing = http.get(PMC_S3, params={"list-type": "2", "prefix": f"{pmcid}.", "delimiter": "/"})
    if listing.status_code != 200 or pmcid is None:
        return None
    keys, _token = parse_list_objects(listing.content)
    versions = []
    for key in keys:
        # CommonPrefixes come back as Prefix elements, which parse_list_objects
        # does not collect. Fall through to the metadata object when the list
        # returned Keys. Also accept a prefix-shaped Key.
        text = key.strip("/")
        if text.startswith(pmcid + "."):
            versions.append(text)
    if not versions:
        # ListObjects with a delimiter returns Prefix, not Key. Read those too.
        versions = _prefixes(listing.content)
    if not versions:
        versions = [f"{pmcid}.1"]
    latest = sorted(versions, key=_version_number)[-1]
    try:
        meta = http.get_json(PMC_S3 + "metadata/" + latest.split("/")[-1] + ".json")
    except UpstreamError:
        return None
    return _pmc_draft(http, meta, require_checkable=require_checkable, known=known)


def _preprint_pages(
    http: PoliteClient,
    *,
    server: str,
    cursor: str,
    start: date,
    end: date,
    batch_size: int,
    require_checkable: bool,
    known: Known | None,
) -> Iterator[tuple[str, list[CorpusDraft]]]:
    windows, offset = _resume_windows(cursor, start, end)
    if not windows:
        yield "done", []
        return
    for index, (window_start, window_end) in enumerate(windows):
        page = offset if index == 0 else 0
        pending: list[CorpusDraft] = []
        while page < 200_000:
            payload = http.get_json(
                f"{BIORXIV_API}/{server}/{window_start.isoformat()}/{window_end.isoformat()}/{page}"
            )
            collection = payload.get("collection") or []
            requested = page
            batch = DraftBatch(batch_size)
            for record in collection:
                draft = _preprint_draft(
                    http, record, server=server, require_checkable=require_checkable, known=known
                )
                if draft is not None:
                    batch.add(draft)
                if batch.ready():
                    yield f"{window_start.isoformat()}/{window_end.isoformat()}/{requested}", batch.take()
            if not collection:
                break
            page += len(collection)
            total = _message_total(payload)
            window_done = bool(total and page >= total) or (not total and len(collection) < 30)
            if window_done:
                pending = batch.take()
                break
            yield f"{window_start.isoformat()}/{window_end.isoformat()}/{page}", batch.take()
        if index + 1 < len(windows):
            nxt = windows[index + 1]
            yield f"{nxt[0].isoformat()}/{nxt[1].isoformat()}/0", pending
        else:
            yield "done", pending


def _preprint_draft(http, record, *, server: str, require_checkable: bool, known: Known | None) -> CorpusDraft | None:
    meta = draft_from_biorxiv(record, server=server)
    if meta is None:
        return None
    if known and known(doi=meta.doi):
        return None
    if not meta.xml_url:
        return None if require_checkable else meta
    response = http.get(meta.xml_url)
    if response.status_code != 200 or len(response.content) > _MAX_XML:
        return None if require_checkable else meta
    return draft_from_xml(
        response.content,
        source=server,
        source_url=meta.source_url,
        xml_url=meta.xml_url,
        source_open=False,
        default_field=meta.field,
        require_checkable=require_checkable,
        doi=meta.doi,
        journal=meta.journal,
        license_hint=meta.license_raw,
    )


def _plos_pages(
    http: PoliteClient,
    *,
    start: int,
    query: str,
    batch_size: int,
    require_checkable: bool,
    known: Known | None,
) -> Iterator[tuple[str, list[CorpusDraft]]]:
    offset = start
    while True:
        payload = http.get_json(
            PLOS_SEARCH,
            params={
                "q": query,
                "fl": "id,title_display,journal,publication_date,article_type",
                "wt": "json",
                "rows": "100",
                "start": str(offset),
            },
        )
        docs = ((payload.get("response") or {}).get("docs")) or []
        page_start = offset
        batch = DraftBatch(batch_size)
        for doc in docs:
            draft = _plos_draft(http, doc, require_checkable=require_checkable, known=known)
            if draft is not None:
                batch.add(draft)
            if batch.ready():
                yield str(page_start), batch.take()
        if not docs:
            yield "done", batch.take()
            return
        offset += len(docs)
        yield (str(offset) if len(docs) == 100 else "done"), batch.take()
        if len(docs) < 100:
            return


def _plos_draft(http, doc, *, require_checkable: bool, known: Known | None) -> CorpusDraft | None:
    meta = draft_from_plos(doc)
    if meta is None:
        return None
    if known and known(doi=meta.doi):
        return None
    response = http.get(meta.xml_url or "")
    if response.status_code != 200 or len(response.content) > _MAX_XML:
        return None if require_checkable else meta
    return draft_from_xml(
        response.content,
        source="plos",
        source_url=meta.source_url,
        xml_url=meta.xml_url,
        source_open=True,
        default_field=meta.field,
        require_checkable=require_checkable,
        doi=meta.doi,
        journal=meta.journal,
        license_hint="CC BY",
    )


def _resume_windows(cursor: str, start: date, end: date) -> tuple[list[tuple[date, date]], int]:
    windows = _windows(start, end)
    if not cursor or cursor == "done":
        return windows, 0
    left, _, offset_text = cursor.rpartition("/")
    window_start_text, _, window_end_text = left.partition("/")
    try:
        window_start = date.fromisoformat(window_start_text)
        offset = int(offset_text or "0")
    except ValueError:
        return windows, 0
    remaining = [item for item in windows if item[0] >= window_start]
    if window_end_text:
        try:
            window_end = date.fromisoformat(window_end_text)
        except ValueError:
            window_end = window_start
        if not remaining or remaining[0] != (window_start, window_end):
            remaining = [(window_start, window_end)] + [item for item in windows if item[0] > window_start]
    return remaining or windows, offset


def _windows(start: date, end: date) -> list[tuple[date, date]]:
    windows: list[tuple[date, date]] = []
    cursor = start
    while cursor <= end:
        stop = min(end, cursor + timedelta(days=90))
        windows.append((cursor, stop))
        cursor = stop + timedelta(days=1)
    return windows


def _message_total(payload: dict) -> int:
    messages = payload.get("messages") or [{}]
    if not isinstance(messages[0], dict):
        return 0
    try:
        return int(messages[0].get("total") or 0)
    except (TypeError, ValueError):
        return 0


def _prefixes(xml: bytes) -> list[str]:
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return []
    found = []
    for element in root.iter():
        if element.tag.endswith("Prefix") and element.text:
            found.append(element.text.strip("/"))
    return found


def _version_number(text: str) -> int:
    tail = text.rsplit(".", 1)[-1]
    return int(tail) if tail.isdigit() else 0


def _load_json(cursor: str) -> dict:
    if not cursor:
        return {}
    try:
        payload = json.loads(cursor)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _http_url(url: str) -> bool:
    lowered = url.lower()
    return lowered.startswith("http://") or lowered.startswith("https://")
