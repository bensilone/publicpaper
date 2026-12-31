"""Reference checks should not flag online-first years, glued initials, reviews, or short Crossref lists."""

import httpx

from publicpapers.checks.references import (
    authors_match,
    reference_result,
    work_from_crossref,
)
from publicpapers.labels import CONSISTENT, NOT_APPLICABLE, REFERENCE_METADATA_MISMATCH
from publicpapers.resolver import CrossrefResolver


def test_print_year_matches_when_crossref_issued_the_online_first_year():
    work = work_from_crossref(
        {
            "DOI": "10.1002/adfm.201603918",
            "title": ["The Roadmap of Graphene-Based Optical Biochemical Sensors"],
            "type": "journal-article",
            "author": [{"given": "Shivananju", "family": "Bannur Nanjunda"}],
            "issued": {"date-parts": [[2016, 11, 17]]},
            "published-online": {"date-parts": [[2016, 11, 17]]},
            "published-print": {"date-parts": [[2017, 5]]},
            "journal-issue": {"published-print": {"date-parts": [[2017, 5]]}},
        }
    )
    assert 2016 in work.years and 2017 in work.years
    extraction = {
        "check": "reference",
        "title": work.title,
        "authors": ["Bannur Nanjunda S"],
        "year": 2017,
        "doi": work.doi,
    }
    label, evidence = reference_result(extraction, work)
    assert label == CONSISTENT
    assert evidence["year_matches"] is True
    online, online_evidence = reference_result({**extraction, "year": 2016}, work)
    assert online == CONSISTENT
    assert online_evidence["year_matches"] is True
    wrong, wrong_evidence = reference_result({**extraction, "year": 2019}, work)
    assert wrong == REFERENCE_METADATA_MISMATCH
    assert wrong_evidence["year_matches"] is False


def test_missing_space_in_crossref_given_name_still_matches():
    work = work_from_crossref(
        {
            "DOI": "10.1016/S0169-2070(00)00072-8",
            "title": ["Automatic neural network modeling for univariate time series"],
            "author": [
                {"given": "Sandy D.", "family": "Balkin"},
                {"given": "J.Keith", "family": "Ord"},
            ],
            "issued": {"date-parts": [[2000]]},
        }
    )
    assert work.authors[-1] == "Ord, J. Keith"
    ok, _score, matched, count = authors_match(["Balkin SD", "Ord JK"], work.authors, et_al=False)
    assert (ok, matched, count) == (True, 2, 2)
    label, evidence = reference_result(
        {
            "check": "reference",
            "title": work.title,
            "authors": ["Balkin SD", "Ord JK"],
            "year": 2000,
            "doi": work.doi,
        },
        work,
    )
    assert label == CONSISTENT
    assert evidence["authors_printed_matched"] == "2/2"
    ok, _score, matched, count = authors_match(["Ord Z"], work.authors[-1:], et_al=False)
    assert matched == 0


def _resolver(handler):
    return CrossrefResolver(
        "agents@publicpapers.io",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


BOOK = "Multilevel Analysis An Introduction to Basic and Advanced Multilevel Modeling"


def test_doi_less_book_review_is_unresolved_not_a_mismatch():
    def handler(request: httpx.Request) -> httpx.Response:
        if "api.crossref.org/works" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "message": {
                        "items": [
                            {
                                "DOI": "10.1080/10705511.2013.797841",
                                "type": "journal-article",
                                "title": [BOOK + " (2nd Edition)"],
                                "author": [{"given": "Robert S.", "family": "Stawski"}],
                                "issued": {"date-parts": [[2013]]},
                            }
                        ]
                    }
                },
            )
        if "api.openalex.org" in str(request.url) or "europepmc" in str(request.url):
            return httpx.Response(200, json={"results": [], "resultList": {"result": []}})
        return httpx.Response(404, json={})

    work = _resolver(handler).resolve(
        {
            "title": BOOK,
            "authors": ["Snijders TAB", "Bosker RJ"],
            "year": 2012,
        }
    )
    assert work.found is False
    label, evidence = reference_result(
        {"check": "reference", "title": BOOK, "authors": ["Snijders TAB", "Bosker RJ"], "year": 2012},
        work,
    )
    assert label == NOT_APPLICABLE
    assert evidence["resolved"] is False
    assert evidence["miss_reason"]


def test_doi_less_search_prefers_the_edition_whose_authors_match():
    def handler(request: httpx.Request) -> httpx.Response:
        if "api.crossref.org/works" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "message": {
                        "items": [
                            {
                                "DOI": "10.1080/10705511.2013.797841",
                                "type": "journal-article",
                                "title": [BOOK + " (2nd Edition)"],
                                "author": [{"given": "Robert S.", "family": "Stawski"}],
                                "issued": {"date-parts": [[2013]]},
                            },
                            {
                                "DOI": "10.1000/snijders",
                                "type": "book",
                                "title": [BOOK],
                                "author": [
                                    {"given": "Tom A. B.", "family": "Snijders"},
                                    {"given": "Roel J.", "family": "Bosker"},
                                ],
                                "issued": {"date-parts": [[2012]]},
                            },
                        ]
                    }
                },
            )
        return httpx.Response(404, json={})

    work = _resolver(handler).resolve(
        {"title": BOOK, "authors": ["Snijders TAB", "Bosker RJ"], "year": 2012}
    )
    assert work.found is True
    assert work.doi == "10.1000/snijders"
    label, evidence = reference_result(
        {"check": "reference", "title": BOOK, "authors": ["Snijders TAB", "Bosker RJ"], "year": 2012},
        work,
    )
    assert label == CONSISTENT
    assert evidence["authors_printed_matched"] == "2/2"


def test_doi_record_with_one_crossref_author_can_still_match():
    work = work_from_crossref(
        {
            "DOI": "10.1001/jama.2011.574",
            "title": ["Fatal and Nonfatal Outcomes, Incidence of Hypertension, and Blood Pressure Changes"],
            "author": [{"given": "Katarzyna", "family": "Stolarz-Skrzypek"}],
            "issued": {"date-parts": [[2011, 5, 4]]},
        }
    )
    printed = [
        "Stolarz-Skrzypek K",
        "Kuznetsova T",
        "Thijs L",
        "Tikhonoff V",
        "Seidlerova J",
        "Richart T",
    ]
    label, evidence = reference_result(
        {"check": "reference", "title": work.title, "authors": printed, "year": 2011, "doi": work.doi},
        work,
    )
    assert label == CONSISTENT
    assert evidence["authors_match"] is True
    assert evidence["authors_printed_matched"] == "1/6"

    wrong, wrong_evidence = reference_result(
        {
            "check": "reference",
            "title": work.title,
            "authors": ["Smith J", "Kuznetsova T", "Thijs L"],
            "year": 2011,
            "doi": work.doi,
        },
        work,
    )
    assert wrong == REFERENCE_METADATA_MISMATCH
    assert wrong_evidence["authors_match"] is False

    multi = work_from_crossref(
        {
            "DOI": "10.1001/jama.2011.574",
            "title": work.title,
            "author": [
                {"given": "Katarzyna", "family": "Stolarz-Skrzypek"},
                {"given": "Ada", "family": "Lovelace"},
                {"given": "Alan", "family": "Turing"},
            ],
            "issued": {"date-parts": [[2011]]},
        }
    )
    label, evidence = reference_result(
        {"check": "reference", "title": work.title, "authors": printed, "year": 2011, "doi": multi.doi},
        multi,
    )
    assert label == REFERENCE_METADATA_MISMATCH
    assert evidence["authors_match"] is False
