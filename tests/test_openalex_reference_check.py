"""OpenAlex /references/check: batches, Retry-After, mapping, and full text."""

from __future__ import annotations

import json

import httpx
import pytest

from publicpapers.checks.references import reference_result
from publicpapers.labels import (
    CONSISTENT,
    REFERENCE_METADATA_MISMATCH,
    NOT_APPLICABLE,
    RETRACTED_CITATION,
)
from publicpapers.reference_check import (
    CHECK_URL,
    MemoryReferenceCheckCache,
    ReferenceChecker,
    prepare_reference_text,
    search_query_text,
)
from publicpapers.reference_recheck import title_looks_truncated
from publicpapers.resolver import CrossrefResolver

LONG_REF = (
    "5. Ritz P. Chronic cellular dehydration in the aged patient. "
    "J Gerontol A Biol Sci Med Sci. 2001;56:M349-M352."
)
TRUNCATED_60 = LONG_REF[:60]
TITLE = "Chronic cellular dehydration in the aged patient"


def test_truncated_example_is_exactly_60_chars():
    assert len(TRUNCATED_60) == 60
    assert TRUNCATED_60 == "5. Ritz P. Chronic cellular dehydration in the aged patient."
    assert title_looks_truncated(TRUNCATED_60, LONG_REF) is True
    assert search_query_text(TRUNCATED_60, LONG_REF) == LONG_REF
    assert prepare_reference_text(LONG_REF) == LONG_REF
    assert len(prepare_reference_text(LONG_REF)) > 60


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr("publicpapers.reference_check.time.sleep", lambda _s: None)
    monkeypatch.setattr("publicpapers.resolver.time.sleep", lambda _s: None)


def _found_result(raw, *, retracted=False, doi="10.1093/gerona/56.6.m349", mismatch=False):
    ident_status = "mismatch" if mismatch else "match"
    return {
        "raw_reference_string": raw,
        "status": "found",
        "matched_on": "identifier" if not mismatch else "text",
        "work_id": "https://openalex.org/W1",
        "work": {
            "id": "https://openalex.org/W1",
            "doi": f"https://doi.org/{doi}",
            "title": TITLE,
            "publication_year": 2001,
            "authors": ["P Ritz"],
            "is_retracted": retracted,
        },
        "differences": [],
        "identifiers": [
            {
                "type": "doi",
                "value": doi,
                "status": ident_status,
                "work_id": "https://openalex.org/W2" if mismatch else "https://openalex.org/W1",
                "work": {
                    "title": "A different paper" if mismatch else TITLE,
                    "publication_year": 1999 if mismatch else 2001,
                    "doi": "https://doi.org/10.1000/other" if mismatch else f"https://doi.org/{doi}",
                },
            }
        ],
    }


def _payload(results):
    return {"meta": {"count": len(results)}, "results": results}


def _checker(handler, cache=None):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return ReferenceChecker("agents@publicpapers.io", client, cache=cache or MemoryReferenceCheckCache())


def _resolver(handler, cache=None):
    return CrossrefResolver(
        "agents@publicpapers.io",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        check_cache=cache or MemoryReferenceCheckCache(),
    )


def test_batching_101_references_makes_two_calls():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith(CHECK_URL)
        body = json.loads(request.content.decode())
        calls.append(len(body["references"]))
        results = [_found_result(item) for item in body["references"]]
        return httpx.Response(200, json=_payload(results))

    refs = [f"{index}. Example reference title number {index} for batching." for index in range(101)]
    outcomes = _checker(handler).check_references(refs)
    assert calls == [100, 1]
    assert len(outcomes) == 101
    assert all(item and item["status"] == "found" for item in outcomes)


def test_429_honors_retry_after(monkeypatch):
    sleeps = []
    monkeypatch.setattr("publicpapers.reference_check.time.sleep", lambda seconds: sleeps.append(seconds))
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "7"}, json={"reason": "reference_check"})
        body = json.loads(request.content.decode())
        return httpx.Response(200, json=_payload([_found_result(body["references"][0])]))

    result = _checker(handler).check_one(LONG_REF)
    assert result is not None
    assert result["status"] == "found"
    assert sleeps == [7.0]
    assert calls["n"] == 2


def test_full_reference_is_not_cut_at_60_characters():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and str(request.url).startswith(CHECK_URL):
            body = json.loads(request.content.decode())
            seen.extend(body["references"])
            return httpx.Response(200, json=_payload([_found_result(body["references"][0])]))
        if request.url.host == "api.crossref.org":
            return httpx.Response(
                200,
                json={
                    "message": {
                        "DOI": "10.1093/gerona/56.6.m349",
                        "title": [TITLE],
                        "author": [{"given": "P.", "family": "Ritz"}],
                        "issued": {"date-parts": [[2001]]},
                    }
                },
            )
        return httpx.Response(404, json={})

    work = _resolver(handler).resolve(
        {"title": TRUNCATED_60, "authors": ["Ritz P"], "year": 2001},
        citation=LONG_REF,
    )
    assert seen == [LONG_REF]
    assert all(len(item) > 60 for item in seen)
    assert TRUNCATED_60 not in seen
    assert work.found is True


def test_not_found_is_not_inconsistent():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and str(request.url).startswith(CHECK_URL):
            body = json.loads(request.content.decode())
            return httpx.Response(
                200,
                json=_payload(
                    [
                        {
                            "raw_reference_string": body["references"][0],
                            "status": "not_found",
                            "work": None,
                            "identifiers": [],
                            "differences": [],
                        }
                    ]
                ),
            )
        if "api.crossref.org" in str(request.url):
            return httpx.Response(200, json={"message": {"items": []}})
        if "api.openalex.org/works" in str(request.url):
            return httpx.Response(200, json={"results": []})
        return httpx.Response(404, json={})

    extraction = {"title": TITLE, "authors": ["Ritz P"], "year": 2001}
    work = _resolver(handler).resolve(extraction, citation=LONG_REF)
    label, evidence = reference_result(
        {"check": "reference", **extraction},
        work,
        citation=LONG_REF,
    )
    assert work.found is False
    assert label == NOT_APPLICABLE
    assert label != REFERENCE_METADATA_MISMATCH
    assert evidence["resolved"] is False
    assert evidence["miss_reason"]


def test_doi_mismatch_maps_to_metadata_mismatch():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and str(request.url).startswith(CHECK_URL):
            body = json.loads(request.content.decode())
            return httpx.Response(200, json=_payload([_found_result(body["references"][0], mismatch=True)]))
        return httpx.Response(404, json={})

    extraction = {
        "title": TITLE,
        "authors": ["Ritz P"],
        "year": 2001,
        "doi": "10.1093/gerona/56.6.m349",
    }
    work = _resolver(handler).resolve(extraction, citation=LONG_REF + " https://doi.org/10.1093/gerona/56.6.m349")
    label, evidence = reference_result({"check": "reference", **extraction}, work, citation=LONG_REF)
    assert work.identifier_mismatch is True
    assert evidence["doi_matches"] is False
    assert label == REFERENCE_METADATA_MISMATCH


def test_retracted_maps_to_retracted_citation():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and str(request.url).startswith(CHECK_URL):
            body = json.loads(request.content.decode())
            return httpx.Response(200, json=_payload([_found_result(body["references"][0], retracted=True)]))
        if request.url.host == "api.crossref.org":
            return httpx.Response(
                200,
                json={
                    "message": {
                        "DOI": "10.1093/gerona/56.6.m349",
                        "title": [TITLE],
                        "author": [{"given": "P.", "family": "Ritz"}],
                        "issued": {"date-parts": [[2001]]},
                    }
                },
            )
        return httpx.Response(404, json={})

    extraction = {"title": TITLE, "authors": ["Ritz P"], "year": 2001, "doi": "10.1093/gerona/56.6.m349"}
    work = _resolver(handler).resolve(extraction, citation=LONG_REF)
    label, evidence = reference_result({"check": "reference", **extraction}, work, citation=LONG_REF)
    assert work.retracted is True
    assert evidence["retracted"] is True
    assert label == RETRACTED_CITATION


def test_found_match_is_consistent():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and str(request.url).startswith(CHECK_URL):
            body = json.loads(request.content.decode())
            return httpx.Response(200, json=_payload([_found_result(body["references"][0])]))
        if request.url.host == "api.crossref.org":
            return httpx.Response(
                200,
                json={
                    "message": {
                        "DOI": "10.1093/gerona/56.6.m349",
                        "title": [TITLE],
                        "author": [{"given": "P.", "family": "Ritz"}],
                        "issued": {"date-parts": [[2001]]},
                    }
                },
            )
        return httpx.Response(404, json={})

    extraction = {"title": TITLE, "authors": ["Ritz P"], "year": 2001, "doi": "10.1093/gerona/56.6.m349"}
    work = _resolver(handler).resolve(extraction, citation=LONG_REF)
    label, _evidence = reference_result({"check": "reference", **extraction}, work, citation=LONG_REF)
    assert label == CONSISTENT


def test_cache_skips_a_second_bill():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        body = json.loads(request.content.decode())
        return httpx.Response(200, json=_payload([_found_result(item) for item in body["references"]]))

    cache = MemoryReferenceCheckCache()
    checker = _checker(handler, cache=cache)
    first = checker.check_one(LONG_REF)
    second = checker.check_one(LONG_REF)
    assert first == second
    assert calls["n"] == 1
    assert checker.cached_count == 1
