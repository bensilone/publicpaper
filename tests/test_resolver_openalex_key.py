"""Resolver OpenAlex calls send OPENALEX_API_KEY and never leak it."""

from __future__ import annotations

import logging

import httpx
import pytest

from publicpapers.intake.fetch import UpstreamError, openalex_work
from publicpapers.resolver import CrossrefResolver

DOI = "10.1000/sleep"
TITLE = "Sleep and serotonin in healthy adults"
SECRET = "super-secret-openalex-key"


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr("publicpapers.resolver.time.sleep", lambda _s: None)


def _openalex_record():
    return {
        "id": "https://openalex.org/W1",
        "doi": f"https://doi.org/{DOI}",
        "display_name": TITLE,
        "title": TITLE,
        "authorships": [{"author": {"display_name": "Jane Doe"}}],
        "publication_year": 2014,
    }


def _resolver(handler):
    return CrossrefResolver(
        "agents@publicpapers.io",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def _openalex_urls(seen: list[str]) -> list[str]:
    return [url for url in seen if "api.openalex.org" in url]


def test_doi_fallback_attaches_api_key_when_set(monkeypatch):
    monkeypatch.setenv("OPENALEX_API_KEY", SECRET)
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        if request.url.host == "api.crossref.org":
            return httpx.Response(404, json={})
        return httpx.Response(200, json=_openalex_record())

    work = _resolver(handler).resolve({"doi": DOI})
    assert work.found is True
    openalex = [url for url in seen if url.host == "api.openalex.org"]
    assert openalex
    assert all(url.params.get("api_key") == SECRET for url in openalex)
    assert all("mailto" not in url.params for url in openalex)


def test_title_search_attaches_api_key_when_set(monkeypatch):
    monkeypatch.setenv("OPENALEX_API_KEY", SECRET)
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        if request.url.host == "api.crossref.org":
            return httpx.Response(200, json={"message": {"items": []}})
        if request.url.host == "api.openalex.org":
            return httpx.Response(200, json={"results": [_openalex_record()]})
        return httpx.Response(404, json={})

    work = _resolver(handler).resolve({"title": TITLE, "authors": ["Jane Doe"], "year": 2014})
    assert work.found is True
    openalex = [url for url in seen if url.host == "api.openalex.org"]
    assert openalex
    assert all(url.params.get("api_key") == SECRET for url in openalex)
    assert all(url.params.get("search") == TITLE for url in openalex)


def test_api_key_absent_when_unset(monkeypatch):
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "api.crossref.org":
            return httpx.Response(404, json={})
        return httpx.Response(200, json=_openalex_record())

    work = _resolver(handler).resolve({"doi": DOI})
    assert work.found is True
    openalex = _openalex_urls(seen)
    assert openalex
    assert all("api_key" not in url for url in openalex)
    assert all("mailto=" not in url for url in openalex)


def test_title_search_key_absent_when_unset(monkeypatch):
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "api.crossref.org":
            return httpx.Response(400, json={"message": "query rejected"})
        if request.url.host == "api.openalex.org":
            return httpx.Response(200, json={"results": []})
        return httpx.Response(404, json={})

    work = _resolver(handler).resolve({"title": TITLE})
    assert work.found is False
    openalex = _openalex_urls(seen)
    assert openalex
    assert all("api_key" not in url for url in openalex)


def test_crossref_requests_do_not_receive_the_openalex_key(monkeypatch):
    monkeypatch.setenv("OPENALEX_API_KEY", SECRET)
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(
            200,
            json={
                "message": {
                    "DOI": DOI,
                    "title": [TITLE],
                    "author": [{"given": "Jane", "family": "Doe"}],
                    "issued": {"date-parts": [[2014]]},
                }
            },
        )

    work = _resolver(handler).resolve({"doi": DOI})
    assert work.found is True
    assert seen
    assert all(url.host == "api.crossref.org" for url in seen)
    assert all("api_key" not in url.params for url in seen)
    assert all(SECRET not in str(url) for url in seen)


def test_key_is_absent_from_logs_cache_and_errors(monkeypatch, caplog):
    monkeypatch.setenv("OPENALEX_API_KEY", SECRET)
    caplog.set_level(logging.INFO, logger="publicpapers")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.crossref.org":
            return httpx.Response(404, json={})
        raise httpx.ConnectTimeout("slow", request=request)

    resolver = _resolver(handler)
    with pytest.raises(UpstreamError) as caught:
        resolver.resolve({"doi": DOI})
    assert SECRET not in str(caught.value)
    assert SECRET not in repr(caught.value)
    cause = caught.value.__cause__
    if cause is not None:
        assert SECRET not in str(cause)
        assert SECRET not in repr(cause)
        request = getattr(cause, "request", None)
        if request is not None:
            assert SECRET not in str(request.url)
    logged = caplog.text
    assert SECRET not in logged
    assert all(SECRET not in key for key in resolver._cache)
    assert all(SECRET not in str(value) for value in resolver._cache.values())


def test_successful_lookup_does_not_cache_the_key(monkeypatch, caplog):
    monkeypatch.setenv("OPENALEX_API_KEY", SECRET)
    caplog.set_level(logging.INFO, logger="publicpapers")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.crossref.org":
            return httpx.Response(503, json={})
        return httpx.Response(200, json=_openalex_record())

    resolver = _resolver(handler)
    work = resolver.resolve({"doi": DOI})
    assert work.found is True
    assert list(resolver._cache) == [DOI]
    cached = resolver._cache[DOI]
    assert SECRET not in str(cached)
    assert SECRET not in caplog.text
    assert SECRET not in (cached.doi or "")
    assert SECRET not in (cached.title or "")


def test_persistent_openalex_429_logs_without_the_key(monkeypatch, caplog):
    monkeypatch.setenv("OPENALEX_API_KEY", SECRET)
    caplog.set_level(logging.INFO, logger="publicpapers")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.crossref.org":
            return httpx.Response(404, json={})
        assert request.url.params.get("api_key") == SECRET
        return httpx.Response(429, json={})

    with pytest.raises(UpstreamError) as caught:
        _resolver(handler).resolve({"doi": DOI})
    assert SECRET not in str(caught.value)
    assert SECRET not in caplog.text
    assert "upstream_error" in caplog.text


def test_intake_openalex_work_attaches_key_when_set(monkeypatch):
    monkeypatch.setenv("OPENALEX_API_KEY", SECRET)
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, json=_openalex_record())

    client = httpx.Client(transport=httpx.MockTransport(handler))
    payload = openalex_work(client, DOI, contact="agents@publicpapers.io")
    assert payload is not None
    assert seen
    assert seen[0].params.get("api_key") == SECRET


def test_intake_openalex_work_omits_key_when_unset(monkeypatch):
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=_openalex_record())

    client = httpx.Client(transport=httpx.MockTransport(handler))
    payload = openalex_work(client, DOI, contact="agents@publicpapers.io")
    assert payload is not None
    assert seen
    assert all("api_key" not in url for url in seen)
