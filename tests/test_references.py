from publicpapers.checks.references import (
    ResolvedWork,
    reference_result,
    work_from_crossref,
    work_from_openalex,
)
from publicpapers.labels import (
    CONSISTENT,
    REFERENCE_METADATA_MISMATCH,
    REFERENCE_UNRESOLVED,
    RETRACTED_CITATION,
)


def _work(**kwargs):
    base = dict(
        found=True,
        doi="10.5555/sleep",
        title="Sleep and serotonin in healthy adults",
        authors=["Jane Doe", "Alan Roe"],
        year=2014,
        retracted=False,
        source="crossref",
    )
    base.update(kwargs)
    return ResolvedWork(**base)


def _extraction(**kwargs):
    base = dict(
        title="Sleep and serotonin in healthy adults",
        authors=["Jane Doe", "Alan Roe"],
        year=2014,
        doi="10.5555/sleep",
    )
    base.update(kwargs)
    return base


def test_exact_record_matches():
    label, evidence = reference_result(_extraction(), _work())
    assert label == CONSISTENT
    assert evidence["title_matches"] is True
    assert evidence["year_matches"] is True
    assert evidence["authors_match"] is True


def test_year_and_title_mismatches():
    label, _ = reference_result(_extraction(year=2015), _work())
    assert label == REFERENCE_METADATA_MISMATCH
    label, _ = reference_result(_extraction(title="A theory of glacial motion"), _work())
    assert label == REFERENCE_METADATA_MISMATCH


def test_unresolved_and_retracted():
    label, _ = reference_result(_extraction(), ResolvedWork(found=False))
    assert label == REFERENCE_UNRESOLVED
    label, evidence = reference_result(_extraction(), _work(retracted=True))
    assert label == RETRACTED_CITATION
    assert evidence["retracted"] is True


def test_et_al_accepts_a_prefix_of_the_author_list():
    label, _ = reference_result(
        _extraction(authors=["Doe J", "et al."]),
        _work(authors=["Jane Doe", "Alan Roe", "Mina Cho"]),
    )
    assert label == CONSISTENT


def test_subtitle_still_matches():
    label, _ = reference_result(
        _extraction(title="Sleep and serotonin in healthy adults: a review"),
        _work(),
    )
    assert label == CONSISTENT


def test_crossref_and_openalex_parsers_share_the_retraction_list():
    message = {
        "DOI": "10.1000/ABC",
        "title": ["A retracted report"],
        "author": [{"given": "Ada", "family": "Lovelace"}],
        "issued": {"date-parts": [[2011]]},
        "update-to": [{"type": "retraction", "DOI": "10.1000/notice"}],
    }
    work = work_from_crossref(message)
    assert work.retracted is True
    assert work.year == 2011
    assert work.authors == ["Ada Lovelace"]

    openalex = work_from_openalex(
        {
            "doi": "https://doi.org/10.1000/abc",
            "title": "A retracted report",
            "publication_year": 2011,
            "authorships": [{"author": {"display_name": "Ada Lovelace"}}],
            "is_retracted": False,
        },
        retraction_dois={"10.1000/abc"},
    )
    assert openalex.retracted is True
    assert openalex.authors == ["Ada Lovelace"]
