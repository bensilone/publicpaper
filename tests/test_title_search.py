"""DOI-less title search distinguishes a miss from an upstream outage."""

import httpx
import pytest

from publicpapers.intake.fetch import UpstreamError
from publicpapers.resolver import CrossrefResolver

TITLE = "Sleep and serotonin in healthy adults"


def _item():
    return {
        "DOI": "10.1000/sleep",
        "title": [TITLE],
        "author": [{"given": "A.", "family": "Prabhu"}],
        "issued": {"date-parts": [[2014]]},
    }


def _resolver(handler):
    return CrossrefResolver(
        "agents@publicpapers.io",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def test_title_search_uses_a_matching_crossref_record():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "api.crossref.org/works" in str(request.url):
            assert "query.bibliographic=" in str(request.url)
            assert "Prabhu" not in str(request.url)
            return httpx.Response(200, json={"message": {"items": [_item()]}})
        return httpx.Response(404, json={})

    work = _resolver(handler).resolve({"title": TITLE, "authors": ["Prabhu A", "Other B"], "year": 2014})
    assert work.found is True
    assert work.title == TITLE
    assert work.authors == ["Prabhu, A."]
    assert any("api.crossref.org" in url for url in seen)
    assert not any("api.openalex.org" in url for url in seen)


def test_title_search_miss_is_not_an_outage():
    def handler(request: httpx.Request) -> httpx.Response:
        if "api.crossref.org" in str(request.url):
            return httpx.Response(400, json={"message": "query rejected"})
        if "api.openalex.org" in str(request.url):
            return httpx.Response(200, json={"results": []})
        return httpx.Response(404, json={})

    work = _resolver(handler).resolve({"title": TITLE})
    assert work.found is False


def test_openalex_is_used_when_crossref_is_down():
    def handler(request: httpx.Request) -> httpx.Response:
        if "api.crossref.org" in str(request.url):
            raise httpx.ConnectTimeout("slow")
        if "api.openalex.org" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "https://openalex.org/W1",
                            "doi": "https://doi.org/10.1000/sleep",
                            "display_name": TITLE,
                            "publication_year": 2014,
                            "authorships": [{"author": {"display_name": "A. Prabhu"}}],
                        }
                    ]
                },
            )
        return httpx.Response(503, json={})

    work = _resolver(handler).resolve({"title": TITLE, "year": "2014"})
    assert work.found is True
    assert work.source == "openalex"
    assert work.year == 2014


def test_title_search_outage_when_every_source_fails():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("down")

    with pytest.raises(UpstreamError):
        _resolver(handler).resolve({"title": TITLE})
