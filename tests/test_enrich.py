"""OpenAlex budget exhaustion must not stall ingest."""

from __future__ import annotations

import time

import httpx

from publicpapers.config import Settings
from publicpapers.corpus.http import PoliteClient, RateLimited
from publicpapers.corpus.metadata import enrich_drafts, enrich_pending
from publicpapers.corpus.records import CorpusDraft
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.models import CorpusPaper
from publicpapers.service import utcnow


def _draft(doi: str) -> CorpusDraft:
    return CorpusDraft(
        pmcid=None,
        pmid=None,
        doi=doi,
        title="Pending study",
        journal=None,
        year=2020,
        field="other",
        subject=None,
        license_raw="CC BY",
        license_code="cc-by",
        redistributable=False,
        source="europepmc",
        source_url=f"https://doi.org/{doi}",
        xml_url=None,
        has_tables=True,
        n_refs=2,
    )


def _client(handler, *, pace: bool = True) -> PoliteClient:
    return PoliteClient(
        "agents@publicpapers.io",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        pace=pace,
    )


def test_openalex_429_skips_without_sleeping(capsys):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        assert "api_key" not in str(request.url)
        return httpx.Response(
            429,
            headers={"Retry-After": "120", "x-ratelimit-remaining": "0"},
        )

    http = _client(handler)
    draft = _draft("10.1000/blocked")
    started = time.perf_counter()
    enrich_drafts(http, [draft], contact="agents@publicpapers.io")
    enrich_drafts(http, [_draft("10.1000/also")], contact="agents@publicpapers.io")
    assert time.perf_counter() - started < 2
    assert calls["n"] == 1
    assert draft.enrichment_pending is True
    assert draft.openalex_id is None
    warning = capsys.readouterr().out
    assert warning.count("WARNING corpus api.openalex.org") == 1
    assert "120" in warning


def test_remaining_header_opens_the_breaker(capsys):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if request.url.host == "api.crossref.org":
            return httpx.Response(404)
        return httpx.Response(
            200,
            headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "45"},
            json={"results": []},
        )

    http = _client(handler, pace=False)
    first = _draft("10.1000/empty")
    enrich_drafts(http, [first], contact="agents@publicpapers.io")
    assert first.enrichment_pending is False
    second = _draft("10.1000/later")
    enrich_drafts(http, [second], contact="agents@publicpapers.io")
    assert second.enrichment_pending is True
    assert calls["n"] == 2  # one OpenAlex, one Crossref; the second batch does not call
    assert capsys.readouterr().out.count("WARNING corpus api.openalex.org") == 1


_OPENALEX_OK = {
    "x-ratelimit-limit": "10000",
    "x-ratelimit-remaining": "9997",
    "x-ratelimit-onetime-remaining": "0",
    "x-ratelimit-prepaid-remaining-usd": "0",
    "x-ratelimit-remaining-usd": "0.9997",
    "x-ratelimit-reset": "84434",
}


def test_openalex_normal_headers_do_not_trip_the_breaker(capsys):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        assert "api_key" not in str(request.url)
        if request.url.host == "api.crossref.org":
            return httpx.Response(404)
        return httpx.Response(200, headers=_OPENALEX_OK, json={"results": []})

    http = _client(handler, pace=False)
    enrich_drafts(http, [_draft("10.1000/first")], contact="agents@publicpapers.io")
    enrich_drafts(http, [_draft("10.1000/second")], contact="agents@publicpapers.io")
    # Each miss calls OpenAlex and then Crossref. The breaker stays open, so both do.
    assert calls["n"] == 4
    assert "WARNING corpus api.openalex.org" not in capsys.readouterr().out


def test_remaining_usd_zero_trips_the_breaker(capsys):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if request.url.host == "api.crossref.org":
            return httpx.Response(404)
        return httpx.Response(
            200,
            headers={
                "x-ratelimit-remaining": "100",
                "x-ratelimit-onetime-remaining": "0",
                "x-ratelimit-remaining-usd": "0",
                "x-ratelimit-reset": "30",
            },
            json={"results": []},
        )

    http = _client(handler, pace=False)
    enrich_drafts(http, [_draft("10.1000/spent")], contact="agents@publicpapers.io")
    enrich_drafts(http, [_draft("10.1000/after")], contact="agents@publicpapers.io")
    assert calls["n"] == 2
    assert capsys.readouterr().out.count("WARNING corpus api.openalex.org") == 1


def test_api_key_is_sent_and_not_logged(monkeypatch, capsys):
    monkeypatch.setenv("OPENALEX_API_KEY", "super-secret-key")
    monkeypatch.setenv("OPENALEX_MAILTO", "ops@publicpapers.io")
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["key"] = request.url.params.get("api_key") or ""
        seen["mailto"] = request.url.params.get("mailto") or ""
        return httpx.Response(429, headers={"Retry-After": "10"})

    http = _client(handler, pace=False)
    enrich_drafts(http, [_draft("10.1000/keyed")], contact="agents@publicpapers.io")
    assert seen["key"] == "super-secret-key"
    assert seen["mailto"] == "ops@publicpapers.io"
    assert "super-secret-key" not in capsys.readouterr().out


def test_europepmc_429_is_not_retried():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(429, headers={"Retry-After": "90"})

    http = _client(handler)
    started = time.perf_counter()
    try:
        http.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search")
        raise AssertionError("expected RateLimited")
    except RateLimited as exc:
        assert exc.host == "www.ebi.ac.uk"
    assert time.perf_counter() - started < 2
    assert calls["n"] == 1
    try:
        http.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search")
        raise AssertionError("breaker should still be open")
    except RateLimited:
        pass
    assert calls["n"] == 1


def test_enrich_pending_respects_the_request_budget(tmp_path):
    settings = Settings(
        database_url="sqlite+pysqlite:///:memory:",
        storage_backend="local",
        storage_dir=str(tmp_path),
        dev_auth=False,
        public_base_url="http://localhost:8000",
    )
    engine = make_engine(settings.database_url)
    init_db(engine)
    factory = make_session_factory(engine)
    now = utcnow()
    with factory() as session:
        for index in range(30):
            session.add(
                CorpusPaper(
                    id=f"row-{index:02d}",
                    doi=f"10.1000/pending.{index}",
                    title=f"Paper {index}",
                    year=2020,
                    field="other",
                    redistributable=False,
                    source="europepmc",
                    source_url=f"https://doi.org/10.1000/pending.{index}",
                    has_tables=True,
                    has_supplementary=False,
                    has_statistics=False,
                    n_refs=1,
                    checkable=True,
                    rich=True,
                    priority=1,
                    status="indexed",
                    sample_key=index + 1,
                    era="newer",
                    retracted=False,
                    enrichment_pending=True,
                    created_at=now,
                    updated_at=now,
                )
            )
        session.commit()
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            dois = request.url.params.get("filter", "")
            results = []
            for part in dois.split("|"):
                doi = part.removeprefix("doi:")
                if not doi.startswith("10."):
                    continue
                results.append(
                    {
                        "id": "https://openalex.org/W" + doi[-2:],
                        "doi": f"https://doi.org/{doi}",
                        "is_retracted": False,
                        "publication_year": 2020,
                        "topics": [{"display_name": "Molecular biology"}],
                    }
                )
            return httpx.Response(200, json={"results": results})

        http = _client(handler, pace=False)
        result = enrich_pending(session, http, budget=1, contact="agents@publicpapers.io")
        assert result["requests"] == 1
        assert result["cleared"] == 25
        assert calls["n"] == 1
        still = session.query(CorpusPaper).filter(CorpusPaper.enrichment_pending.is_(True)).count()
        assert still == 5
        done = session.get(CorpusPaper, "row-00")
        assert done is not None
        assert done.enrichment_pending is False
        assert done.field == "biology"
