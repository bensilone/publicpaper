"""Lookup and matching regressions for two verified reference false flags."""

from urllib.parse import parse_qs, urlparse

import httpx

from publicpapers.checks.references import (
    canonical_author,
    family_name,
    reference_result,
    work_from_crossref,
)
from publicpapers.labels import CONSISTENT, NOT_APPLICABLE, REFERENCE_UNRESOLVED
from publicpapers.reference_recheck import recheck_references
from publicpapers.resolver import CrossrefResolver
from tests.test_api import add_paper, lease_and_submit, make_user

LEZAK_TITLE = "Neuropsychological assessment"
LEZAK_CITATION = (
    "19. Lezak MD Howieson DB Loring DW Neuropsychological assessment 2004 "
    "New York Oxford University Press Lezak MD, Howieson DB, Loring DW (2004) "
    "Neuropsychological assessment. Oxford University Press, New York"
)
LEZAK_AUTHORS = ["Lezak MD", "Howieson DB", "Loring DW"]
LEZAK_OPENALEX = {
    "id": "https://openalex.org/W2905533035",
    "doi": None,
    "display_name": "Neuropsychological assessment, 4th ed.",
    "publication_year": 2004,
    "type": "book",
    "authorships": [
        {"author": {"display_name": "Muriel Deutsch Lezak"}},
        {"author": {"display_name": "Diane B. Howieson"}},
        {"author": {"display_name": "David W. Loring"}},
    ],
}
LEZAK_OPENLIBRARY = {
    "title": "Neuropsychological assessment",
    "author_name": ["Muriel Deutsch Lezak", "Diane B. Howieson", "David W. Loring"],
    "first_publish_year": 1977,
    "publish_year": [1977, 2004],
    "isbn": ["9780195111217"],
}

FLIERS_DOI = "10.1111/j.1475-3588.2009.00538.x"
FLIERS_TITLE = "Undertreatment of Motor Problems in Children with ADHD"
FLIERS_CITATION = (
    "Fliers EA, Franke B, Lambregts-Rommelse NNJ, Altink ME, Buschgens CJM, "
    "Nijhuis-van der Sanden MWG, et al. Undertreatment of motor problems in "
    "children with ADHD. Child Adolesc Ment Health. 2009;15(2):85–90. "
    "https://doi.org/10.1111/j.1475-3588.2009.00538.x. "
    "PubMed PMID: 20376200; PubMed Central PMCID: PMC2850122."
)
FLIERS_AUTHORS = [
    "Fliers EA",
    "Franke B",
    "Lambregts-Rommelse NNJ",
    "Altink ME",
    "Buschgens CJM",
    "Nijhuis‐van der Sanden MWG",
]
FLIERS_CROSSREF = {
    "DOI": FLIERS_DOI,
    "title": [FLIERS_TITLE],
    "type": "journal-article",
    "author": [
        {"given": "Ellen A.", "family": "Fliers"},
        {"given": "Barbara", "family": "Franke"},
        {"given": "Nanda N.J.", "family": "Lambregts‐Rommelse"},
        {"given": "Marieke E.", "family": "Altink"},
        {"given": "Cathelijne J.M.", "family": "Buschgens"},
        {"given": "Maria W.G.", "family": "Nijhuis‐van der Sanden"},
        {"given": "Joseph A.", "family": "Sergeant"},
        {"given": "Stephen V.", "family": "Faraone"},
        {"given": "Jan K.", "family": "Buitelaar"},
    ],
    "published-print": {"date-parts": [[2010, 5]]},
    "published-online": {"date-parts": [[2010, 4]]},
    "issued": {"date-parts": [[2010, 4]]},
    "published": {"date-parts": [[2010, 4]]},
}


def _resolver(handler):
    return CrossrefResolver(
        "agents@publicpapers.io",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def _query(request: httpx.Request) -> dict[str, list[str]]:
    return parse_qs(urlparse(str(request.url)).query)


def _not_found_check(request: httpx.Request) -> httpx.Response | None:
    if request.method == "POST" and "references/check" in str(request.url):
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "status": "not_found",
                        "work": None,
                        "identifiers": [],
                        "differences": [],
                    }
                ]
            },
        )
    return None


def test_lezak_book_resolves_after_openalex_author_year_retry():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        checked = _not_found_check(request)
        if checked is not None:
            return checked
        url = str(request.url)
        seen.append(url)
        if "api.crossref.org/works" in url:
            return httpx.Response(200, json={"message": {"items": []}})
        if "api.openalex.org/works" in url:
            params = _query(request)
            filt = (params.get("filter") or [""])[0]
            if "raw_author_name.search:lezak" in filt.casefold() and "publication_year:2004" in filt:
                return httpx.Response(200, json={"results": [LEZAK_OPENALEX]})
            return httpx.Response(200, json={"results": []})
        if "europepmc" in url:
            return httpx.Response(200, json={"resultList": {"result": []}})
        return httpx.Response(404, json={})

    extraction = {"title": LEZAK_TITLE, "authors": LEZAK_AUTHORS, "year": 2004}
    work = _resolver(handler).resolve(extraction, citation=LEZAK_CITATION)
    assert work.found is True
    assert work.source == "openalex"
    assert any("raw_author_name.search" in url and "lezak" in url.casefold() for url in seen)
    label, evidence = reference_result(
        {"check": "reference", **extraction},
        work,
        citation=LEZAK_CITATION,
    )
    assert label == CONSISTENT
    assert evidence["authors_match"] is True
    assert evidence["year_matches"] is True


def test_lezak_book_falls_back_to_open_library():
    def handler(request: httpx.Request) -> httpx.Response:
        checked = _not_found_check(request)
        if checked is not None:
            return checked
        url = str(request.url)
        if "api.crossref.org/works" in url:
            return httpx.Response(200, json={"message": {"items": []}})
        if "api.openalex.org" in url:
            return httpx.Response(200, json={"results": []})
        if "europepmc" in url:
            return httpx.Response(200, json={"resultList": {"result": []}})
        if "openlibrary.org/search.json" in url:
            return httpx.Response(200, json={"docs": [LEZAK_OPENLIBRARY]})
        return httpx.Response(404, json={})

    extraction = {"title": LEZAK_TITLE, "authors": LEZAK_AUTHORS, "year": 2004}
    work = _resolver(handler).resolve(extraction, citation=LEZAK_CITATION)
    assert work.found is True
    assert work.source == "openlibrary"
    assert 2004 in work.years
    label, evidence = reference_result(
        {"check": "reference", **extraction},
        work,
        citation=LEZAK_CITATION,
    )
    assert label == CONSISTENT
    assert evidence["year_matches"] is True


def test_fliers_year_and_compound_surname_match_europepmc_and_crossref():
    def handler(request: httpx.Request) -> httpx.Response:
        checked = _not_found_check(request)
        if checked is not None:
            return checked
        url = str(request.url)
        if request.url.host == "api.crossref.org" and "/works/" in request.url.path:
            return httpx.Response(200, json={"message": FLIERS_CROSSREF})
        if "europepmc" in url:
            return httpx.Response(
                200,
                json={
                    "resultList": {
                        "result": [
                            {
                                "doi": FLIERS_DOI,
                                "title": FLIERS_TITLE,
                                "pubYear": "2009",
                                "authorString": "Fliers EA, Nijhuis-van der Sanden MW.",
                            }
                        ]
                    }
                },
            )
        return httpx.Response(404, json={})

    extraction = {
        "title": "Undertreatment of motor problems in children with ADHD",
        "authors": FLIERS_AUTHORS,
        "year": 2009,
        "doi": FLIERS_DOI,
    }
    work = _resolver(handler).resolve(extraction, citation=FLIERS_CITATION)
    assert work.found is True
    assert 2010 in work.years
    assert 2009 in work.years
    assert work.authors[5] == "Nijhuis‐van der Sanden, Maria W. G."
    label, evidence = reference_result(
        {"check": "reference", **extraction},
        work,
        quote=FLIERS_CITATION,
        citation=FLIERS_CITATION,
    )
    assert label == CONSISTENT
    assert evidence["year_matches"] is True
    assert evidence["authors_match"] is True


def test_compound_surname_keeps_hyphenated_particle():
    printed = "Nijhuis‐van der Sanden MWG"
    record = "Maria W.G. Nijhuis‐van der Sanden"
    assert family_name(printed) == "nijhuis-van der sanden"
    assert family_name(record) == "nijhuis-van der sanden"
    assert canonical_author(printed) == canonical_author("Nijhuis-van der Sanden, Maria W.G.")
    work = work_from_crossref(
        {
            "DOI": FLIERS_DOI,
            "title": [FLIERS_TITLE],
            "author": [{"given": "Maria W.G.", "family": "Nijhuis‐van der Sanden"}],
            "issued": {"date-parts": [[2010]]},
        }
    )
    assert work.authors == ["Nijhuis‐van der Sanden, Maria W. G."]
    label, evidence = reference_result(
        {
            "check": "reference",
            "title": FLIERS_TITLE,
            "authors": [printed],
            "year": 2010,
            "doi": FLIERS_DOI,
        },
        work,
    )
    assert label == CONSISTENT
    assert evidence["authors_match"] is True
    assert family_name("Ria Nijhuis‐van der Sanden") != "der sanden"


def test_doi_free_lookup_miss_is_not_applicable_and_keeps_reason():
    def handler(request: httpx.Request) -> httpx.Response:
        checked = _not_found_check(request)
        if checked is not None:
            return checked
        if "api.crossref.org" in str(request.url):
            return httpx.Response(400, json={"message": "query rejected"})
        if "api.openalex.org" in str(request.url):
            return httpx.Response(200, json={"results": []})
        if "europepmc" in str(request.url):
            return httpx.Response(200, json={"resultList": {"result": []}})
        return httpx.Response(404, json={})

    extraction = {"title": LEZAK_TITLE, "authors": LEZAK_AUTHORS, "year": 2004}
    work = _resolver(handler).resolve(extraction, citation=LEZAK_CITATION)
    assert work.found is False
    assert "request_rejected_400" in (work.miss_reason or "")
    assert "empty_result" in (work.miss_reason or "")
    label, evidence = reference_result(
        {"check": "reference", **extraction},
        work,
        citation=LEZAK_CITATION,
    )
    assert label == NOT_APPLICABLE
    assert evidence["miss_reason"]
    assert "request_rejected_400" in evidence["miss_reason"]


def test_printed_doi_that_does_not_resolve_stays_unresolved():
    def handler(request: httpx.Request) -> httpx.Response:
        checked = _not_found_check(request)
        if checked is not None:
            return checked
        return httpx.Response(404, json={})

    extraction = {
        "title": "Sleep and serotonin in healthy adults",
        "authors": ["Jane Doe"],
        "year": 2014,
        "doi": "10.5555/missing-doi",
    }
    work = _resolver(handler).resolve(
        extraction,
        citation="Doe J. Sleep and serotonin in healthy adults. 2014. doi:10.5555/missing-doi",
    )
    assert work.found is False
    label, evidence = reference_result(
        {"check": "reference", **extraction},
        work,
        citation="Doe J. Sleep and serotonin in healthy adults. 2014. doi:10.5555/missing-doi",
    )
    assert label == REFERENCE_UNRESOLVED
    assert evidence["resolved"] is False
    assert evidence["miss_reason"]


def test_item_filtered_reference_recheck_dry_run_writes_nothing(client):
    first = "Lezak MD. Neuropsychological assessment. Oxford University Press. 2004."
    second = "Doe J. Sleep and serotonin in healthy adults. 2014."
    item_ids = add_paper(
        client,
        doi="10.9/recheck-filter",
        field="psychology",
        texts=[("reference", first), ("reference", second)],
    )
    from publicpapers.checks.references import ResolvedWork
    from publicpapers.resolver import FixedResolver

    client.app.state.resolver = FixedResolver(ResolvedWork(found=False))
    make_user(client, "recheck-a")
    make_user(client, "recheck-b")
    submitted = lease_and_submit(
        client,
        "recheck-a",
        item_ids[0],
        {"check": "reference", "title": LEZAK_TITLE, "authors": ["Lezak MD"], "year": 2004},
        first,
        label="consistent",
    )
    assert submitted.status_code == 200, submitted.text
    other = lease_and_submit(
        client,
        "recheck-b",
        item_ids[1],
        {
            "check": "reference",
            "title": "Sleep and serotonin in healthy adults",
            "authors": ["Doe J"],
            "year": 2014,
        },
        second,
        label="consistent",
    )
    assert other.status_code == 200, other.text

    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        from publicpapers.models import Submission

        before = {
            row.id: (row.server_label, row.fingerprint, row.server_evidence)
            for row in session.scalars(select(Submission))
        }
        preview = recheck_references(
            session,
            client.app.state.storage,
            client.app.state.settings,
            client.app.state.resolver,
            dry_run=True,
            item_ids=[item_ids[0]],
        )
        assert preview["reference_items"] == 1
        assert preview["checked"] == 0
        assert preview["changed"] == 0
        after = {
            row.id: (row.server_label, row.fingerprint, row.server_evidence)
            for row in session.scalars(select(Submission))
        }
        assert after == before
        both = recheck_references(
            session,
            client.app.state.storage,
            client.app.state.settings,
            client.app.state.resolver,
            dry_run=True,
        )
        assert both["reference_items"] >= 2
    finally:
        session.close()
