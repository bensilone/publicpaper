"""Reference lookups retry a short Crossref or OpenAlex failure before refusing."""

import httpx
import pytest

from publicpapers.intake.fetch import UpstreamError
from publicpapers.resolver import CrossrefResolver

DOI = "10.1000/sleep"


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr("publicpapers.resolver.time.sleep", lambda _s: None)


def _crossref_record():
    return {
        "message": {
            "DOI": DOI,
            "title": ["Sleep and serotonin in healthy adults"],
            "author": [{"given": "Jane", "family": "Doe"}],
            "issued": {"date-parts": [[2014]]},
        }
    }


def _openalex_record():
    return {
        "id": "https://openalex.org/W1",
        "doi": f"https://doi.org/{DOI}",
        "title": "Sleep and serotonin in healthy adults",
        "authorships": [{"author": {"display_name": "Jane Doe"}}],
        "publication_year": 2014,
    }


def _resolver(handler):
    return CrossrefResolver(
        "agents@publicpapers.io",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def test_doi_lookup_retries_a_crossref_429():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if len(calls) == 1:
            return httpx.Response(429, json={})
        return httpx.Response(200, json=_crossref_record())

    work = _resolver(handler).resolve({"doi": DOI, "title": "Sleep and serotonin in healthy adults"})
    assert work.found is True
    assert calls == ["api.crossref.org", "api.crossref.org"]


def test_doi_lookup_retries_a_dropped_connection():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if len(calls) == 1:
            raise httpx.RemoteProtocolError("server disconnected", request=request)
        return httpx.Response(200, json=_crossref_record())

    work = _resolver(handler).resolve({"doi": DOI})
    assert work.found is True
    assert len(calls) == 2


def test_persistent_crossref_429_falls_back_to_openalex():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "api.crossref.org":
            return httpx.Response(429, json={})
        return httpx.Response(200, json=_openalex_record())

    work = _resolver(handler).resolve({"doi": DOI})
    assert work.found is True
    assert calls.count("api.crossref.org") == 3
    assert "api.openalex.org" in calls


def test_crossref_outage_and_openalex_miss_stays_an_outage():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.crossref.org":
            return httpx.Response(503, json={})
        return httpx.Response(404, json={})

    with pytest.raises(UpstreamError):
        _resolver(handler).resolve({"doi": DOI})


def test_crossref_404_still_uses_openalex_and_a_miss_is_unresolved():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(404, json={})

    work = _resolver(handler).resolve({"doi": DOI})
    assert work.found is False
    assert calls == ["api.crossref.org", "api.openalex.org"]


def test_timeout_is_not_retried_on_crossref_but_openalex_can_answer():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "api.crossref.org":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json=_openalex_record())

    work = _resolver(handler).resolve({"doi": DOI})
    assert work.found is True
    assert calls.count("api.crossref.org") == 1


def test_title_search_retries_a_429():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if len(calls) == 1:
            return httpx.Response(429, json={})
        if "api.crossref.org" in str(request.url):
            return httpx.Response(200, json={"message": {"items": [_crossref_record()["message"]]}})
        return httpx.Response(404, json={})

    work = _resolver(handler).resolve(
        {"title": "Sleep and serotonin in healthy adults", "authors": ["Jane Doe"], "year": 2014}
    )
    assert work.found is True
    assert len(calls) >= 2


def test_join_documents_503_and_retry_after(client):
    text = client.get("/join.txt").text
    assert "Retry-After" in text
    assert "upstream_unavailable" in text
    assert "check_inconclusive" not in text
    assert "grimmer_inconclusive" in text
    assert "GET" in text and "/api/me/leases" in text
