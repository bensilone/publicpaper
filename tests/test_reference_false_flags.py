"""Shared regression cases for reference notes and known false flags.

Each fixture names the production item id when one was given. The live item
text is not in this repository, so the citation and record below are built
from the public bibliographic record for that case. Add a new dict to CASES
to extend the file.
"""

from publicpapers.checks.references import (
    ResolvedWork,
    family_name,
    reference_result,
    work_from_crossref,
    work_from_openalex,
)
from publicpapers.labels import (
    CONSISTENT,
    FLAG_LABELS,
    NOT_APPLICABLE,
    REFERENCE_METADATA_MISMATCH,
    REFERENCE_NOT_FOUND_NOTE,
    REFERENCE_UNRESOLVED,
    RETRACTED_CITATION,
    is_flag,
)
from publicpapers.reference_note_recheck import recheck_reference_notes
from publicpapers.resolver import FixedResolver
from tests.test_api import add_paper, confirm_model, lease_and_submit, make_user
from tests.test_reference_lookup_fixes import (
    FLIERS_AUTHORS,
    FLIERS_CITATION,
    FLIERS_CROSSREF,
    FLIERS_DOI,
    FLIERS_TITLE,
    LEZAK_AUTHORS,
    LEZAK_CITATION,
    LEZAK_TITLE,
)


def _run(case: dict) -> tuple[str, dict]:
    work = case["work"]
    if isinstance(work, dict) and work.get("_from") == "crossref":
        work = work_from_crossref(work["message"])
    elif isinstance(work, dict) and work.get("_from") == "openalex":
        work = work_from_openalex(work["message"])
    return reference_result(
        {"check": "reference", **case["extraction"]},
        work,
        quote=case.get("quote"),
        citation=case.get("citation"),
    )


# Fixture cases. ``expect`` is the label the current rules must return.
CASES = [
    {
        # cb053733: Lezak Neuropsychological Assessment, 2004 book, no DOI.
        # A lookup miss is a note, not a flag, and must not count as an inconsistency.
        "id": "cb053733",
        "citation": LEZAK_CITATION,
        "extraction": {"title": LEZAK_TITLE, "authors": LEZAK_AUTHORS, "year": 2004},
        "work": ResolvedWork(found=False, miss_reason="lookup_miss"),
        "expect": NOT_APPLICABLE,
        "note": REFERENCE_NOT_FOUND_NOTE,
    },
    {
        # 1a879069: Fliers et al., DOI 10.1111/j.1475-3588.2009.00538.x.
        # Printed year 2009 vs Crossref 2010, plus the compound surname
        # Nijhuis-van der Sanden with a Unicode hyphen.
        "id": "1a879069",
        "citation": FLIERS_CITATION,
        "quote": FLIERS_CITATION,
        "extraction": {
            "title": "Undertreatment of motor problems in children with ADHD",
            "authors": FLIERS_AUTHORS,
            "year": 2009,
            "doi": FLIERS_DOI,
        },
        "work": {"_from": "crossref", "message": FLIERS_CROSSREF},
        "expect": CONSISTENT,
    },
    {
        # a5b1e0e3: chapter "Coulomb's law of friction" cited against the book
        # "Contact Mechanics and Friction". The containing work matches.
        "id": "a5b1e0e3",
        "citation": (
            "Popov VL. Coulomb's law of friction. In: Contact Mechanics and Friction. "
            "Berlin: Springer; 2010."
        ),
        "extraction": {
            "title": "Coulomb's law of friction",
            "authors": ["Popov VL"],
            "year": 2010,
        },
        "work": ResolvedWork(
            found=True,
            title="Contact Mechanics and Friction",
            authors=["Valentin L. Popov"],
            year=2010,
            kind="book",
            source="crossref",
            years=[2010],
        ),
        "expect": CONSISTENT,
    },
    {
        # ea45f4cb: consortium name on the record, printed list truncated with et al.
        "id": "ea45f4cb",
        "citation": "Lovelace A, et al. A consortium trial of sleep. 2014.",
        "quote": "Lovelace A, et al. A consortium trial of sleep. 2014.",
        "extraction": {
            "title": "A consortium trial of sleep",
            "authors": ["Lovelace A", "et al."],
            "year": 2014,
            "doi": "10.5555/consortium",
        },
        "work": ResolvedWork(
            found=True,
            doi="10.5555/consortium",
            title="A consortium trial of sleep",
            authors=["The Sleep Consortium", "Ada Lovelace", "Alan Roe", "Mina Cho"],
            year=2014,
            years=[2014],
            source="crossref",
        ),
        "expect": CONSISTENT,
    },
    {
        # 3727e138: printed year one year before the Crossref year, as with
        # print versus online or Crossref versus PubMed.
        "id": "3727e138",
        "citation": "Doe J. Sleep and serotonin in healthy adults. 2014.",
        "extraction": {
            "title": "Sleep and serotonin in healthy adults",
            "authors": ["Jane Doe"],
            "year": 2014,
            "doi": "10.5555/sleep",
        },
        "work": ResolvedWork(
            found=True,
            doi="10.5555/sleep",
            title="Sleep and serotonin in healthy adults",
            authors=["Jane Doe"],
            year=2015,
            years=[2015],
            source="crossref",
        ),
        "expect": CONSISTENT,
    },
    {
        # 6696fa54: compound surname printed with a space, record with a hyphen.
        "id": "6696fa54",
        "citation": FLIERS_CITATION,
        "extraction": {
            "title": FLIERS_TITLE,
            "authors": ["Nijhuis van der Sanden MWG"],
            "year": 2010,
            "doi": FLIERS_DOI,
        },
        "work": {
            "_from": "crossref",
            "message": {
                "DOI": FLIERS_DOI,
                "title": [FLIERS_TITLE],
                "author": [{"given": "Maria W.G.", "family": "Nijhuis‐van der Sanden"}],
                "issued": {"date-parts": [[2010]]},
            },
        },
        "expect": CONSISTENT,
    },
    {
        # 8de05e45: 2020 preprint year cited with the 2021 journal DOI.
        "id": "8de05e45",
        "citation": (
            "Lovelace A, Roe A. Sleep and serotonin in healthy adults. "
            "bioRxiv. 2020. doi:10.1101/2020.01.01.000001"
        ),
        "extraction": {
            "title": "Sleep and serotonin in healthy adults",
            "authors": ["Lovelace A", "Roe A"],
            "year": 2020,
            "doi": "10.5555/journal-2021",
        },
        "work": ResolvedWork(
            found=True,
            doi="10.5555/journal-2021",
            title="Sleep and serotonin in healthy adults: a journal version",
            authors=["Ada Lovelace", "Alan Roe"],
            year=2021,
            years=[2021],
            kind="journal-article",
            source="crossref",
            related_dois=["10.1101/2020.01.01.000001"],
        ),
        "expect": CONSISTENT,
    },
    {
        # 1488834a: medRxiv title and year cited with the revised journal DOI.
        "id": "1488834a",
        "citation": (
            "Doe J, Roe A. Early estimate of vaccine effectiveness. "
            "medRxiv. 2020. doi:10.1101/2020.12.01.20240001"
        ),
        "extraction": {
            "title": "Early estimate of vaccine effectiveness",
            "authors": ["Doe J", "Roe A"],
            "year": 2020,
            "doi": "10.5555/journal-revised",
        },
        "work": ResolvedWork(
            found=True,
            doi="10.5555/journal-revised",
            title="Vaccine effectiveness after revision",
            authors=["Jane Doe", "Alan Roe"],
            year=2021,
            years=[2021],
            kind="journal-article",
            source="crossref",
        ),
        "expect": CONSISTENT,
    },
    {
        # 3707d1ef: OpenAlex lists fewer authors than the citation. The leading
        # authors match, so the short record is not a mismatch.
        "id": "3707d1ef",
        "citation": (
            "Lovelace A, Roe A, Cho M, Hopper G. A paper with a short OpenAlex list. 2014."
        ),
        "extraction": {
            "title": "A paper with a short OpenAlex list",
            "authors": ["Lovelace A", "Roe A", "Cho M", "Hopper G"],
            "year": 2014,
            "doi": "10.5555/short-openalex",
        },
        "work": {
            "_from": "openalex",
            "message": {
                "doi": "https://doi.org/10.5555/short-openalex",
                "display_name": "A paper with a short OpenAlex list",
                "publication_year": 2014,
                "type": "article",
                "authorships": [
                    {"author": {"display_name": "Ada Lovelace"}},
                    {"author": {"display_name": "Alan Roe"}},
                ],
            },
        },
        "expect": CONSISTENT,
    },
]


def test_false_flag_fixtures_match_the_new_rules():
    assert {case["id"] for case in CASES} >= {
        "cb053733",
        "1a879069",
        "a5b1e0e3",
        "ea45f4cb",
        "3727e138",
        "6696fa54",
        "8de05e45",
        "1488834a",
        "3707d1ef",
    }
    for case in CASES:
        label, evidence = _run(case)
        assert label == case["expect"], (case["id"], label, evidence)
        if case.get("note"):
            assert evidence.get("note") == case["note"]
            assert label == NOT_APPLICABLE
            assert not is_flag(label)


def test_isbn_book_miss_is_a_note_not_a_flag():
    citation = "Lezak MD. Neuropsychological assessment. Oxford University Press. 2004. ISBN 9780195111217."
    label, evidence = reference_result(
        {
            "check": "reference",
            "title": LEZAK_TITLE,
            "authors": LEZAK_AUTHORS,
            "year": 2004,
            "isbn": "9780195111217",
        },
        ResolvedWork(found=False, miss_reason="lookup_miss"),
        citation=citation,
    )
    assert label == NOT_APPLICABLE
    assert evidence["note"] == REFERENCE_NOT_FOUND_NOTE
    assert label not in FLAG_LABELS


def test_website_and_report_misses_are_notes():
    for citation, title in (
        ("CDC. How COVID-19 spreads. https://www.cdc.gov/coronavirus/2019-ncov/prevent-getting-sick/", "How COVID-19 spreads"),
        ("WHO. Situation report 181. 2020.", "Situation report 181"),
    ):
        label, evidence = reference_result(
            {"check": "reference", "title": title, "year": 2020},
            ResolvedWork(found=False, miss_reason="lookup_miss"),
            citation=citation,
        )
        assert label == NOT_APPLICABLE
        assert evidence["note"] == REFERENCE_NOT_FOUND_NOTE


def test_printed_doi_that_does_not_resolve_stays_a_flag():
    label, evidence = reference_result(
        {
            "check": "reference",
            "title": "Sleep and serotonin in healthy adults",
            "authors": ["Jane Doe"],
            "year": 2014,
            "doi": "10.5555/missing-doi",
        },
        ResolvedWork(found=False, miss_reason="identifier_not_found"),
        citation="Doe J. Sleep and serotonin. 2014. doi:10.5555/missing-doi",
    )
    assert label == REFERENCE_UNRESOLVED
    assert is_flag(label)
    assert evidence.get("note") is None


def test_printed_doi_for_a_different_work_stays_a_flag():
    label, evidence = reference_result(
        {
            "check": "reference",
            "title": "Sleep and serotonin in healthy adults",
            "authors": ["Jane Doe"],
            "year": 2014,
            "doi": "10.5555/other-paper",
        },
        ResolvedWork(
            found=True,
            doi="10.5555/other-paper",
            title="A completely different paper",
            authors=["Mina Cho"],
            year=2011,
            years=[2011],
            identifier_mismatch=True,
        ),
    )
    assert label == REFERENCE_METADATA_MISMATCH
    assert is_flag(label)
    assert evidence["doi_matches"] is False


def test_retracted_citation_stays_a_flag():
    label, evidence = reference_result(
        {
            "check": "reference",
            "title": "Sleep and serotonin in healthy adults",
            "authors": ["Jane Doe"],
            "year": 2014,
            "doi": "10.5555/sleep",
        },
        ResolvedWork(
            found=True,
            doi="10.5555/sleep",
            title="Sleep and serotonin in healthy adults",
            authors=["Jane Doe"],
            year=2014,
            years=[2014],
            retracted=True,
        ),
    )
    assert label == RETRACTED_CITATION
    assert is_flag(label)
    assert evidence["retracted"] is True


def test_real_metadata_contradiction_stays_a_flag():
    label, evidence = reference_result(
        {
            "check": "reference",
            "title": "Sleep and serotonin in healthy adults",
            "authors": ["Smith J", "Jones K"],
            "year": 2014,
            "doi": "10.5555/sleep",
        },
        ResolvedWork(
            found=True,
            doi="10.5555/sleep",
            title="Sleep and serotonin in healthy adults",
            authors=["Jane Doe", "Alan Roe"],
            year=2014,
            years=[2014],
        ),
    )
    assert label == REFERENCE_METADATA_MISMATCH
    assert evidence["authors_match"] is False


def test_compound_surname_space_and_unicode_hyphen_fold_together():
    assert family_name("Nijhuis van der Sanden MWG") == "nijhuis van der sanden"
    assert family_name("Nijhuis‐van der Sanden MWG") == "nijhuis-van der sanden"


def test_chapter_doi_matches_the_containing_book_title():
    work = work_from_crossref(
        {
            "DOI": "10.1007/978-3-642-10803-7_10",
            "title": ["Coulomb's Law of Friction"],
            "container-title": ["Contact Mechanics and Friction"],
            "type": "book-chapter",
            "author": [{"given": "Valentin L.", "family": "Popov"}],
            "issued": {"date-parts": [[2010]]},
        }
    )
    assert work.container_title == "Contact Mechanics and Friction"
    label, evidence = reference_result(
        {
            "check": "reference",
            "title": "Contact Mechanics and Friction",
            "authors": ["Popov VL"],
            "year": 2010,
            "doi": work.doi,
        },
        work,
        citation="Popov VL. Contact Mechanics and Friction. Springer. 2010.",
    )
    assert label == CONSISTENT
    assert evidence["title_matches"] is True


def test_reference_note_recheck_dry_run_lists_changes_and_writes_nothing(client):
    citation = "CDC. How COVID-19 spreads. 2020. https://www.cdc.gov/"
    item_id = add_paper(
        client,
        doi="10.9/ref-note-recheck",
        field="medicine",
        texts=[("reference", citation)],
    )[0]
    client.app.state.resolver = FixedResolver(ResolvedWork(found=False, miss_reason="lookup_miss"))
    client.app.state.settings.clean_pass_weight = 3
    client.app.state.settings.flag_weight = 4
    extraction = {"check": "reference", "title": "How COVID-19 spreads", "year": 2020}
    for index in range(5):
        name = f"note-recheck-{index}"
        make_user(client, name)
        response = lease_and_submit(
            client,
            name,
            item_id,
            extraction,
            citation,
            label=REFERENCE_UNRESOLVED,
            model=confirm_model(index),
        )
        assert response.status_code == 200, response.text

    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        from publicpapers.models import Item, Submission

        item = session.get(Item, item_id)
        # New submissions already store the note. Seed the old flag so the
        # dry run has a confirmed reference flag to list.
        item.confirmed_label = REFERENCE_UNRESOLVED
        item.confirmed_at = item.confirmed_at
        for row in session.scalars(select(Submission).where(Submission.item_id == item_id)):
            row.server_label = REFERENCE_UNRESOLVED
        session.commit()
        before = {
            row.id: (row.server_label, row.fingerprint, row.server_evidence)
            for row in session.scalars(select(Submission))
        }
        preview = recheck_reference_notes(
            session,
            client.app.state.storage,
            client.app.state.settings,
            client.app.state.resolver,
            dry_run=True,
        )
        assert preview["changed"] == 0
        assert preview["would_change"] >= 1
        assert any(row["item_id"] == item_id and row["to"] == NOT_APPLICABLE for row in preview["changes"])
        after = {
            row.id: (row.server_label, row.fingerprint, row.server_evidence)
            for row in session.scalars(select(Submission))
        }
        assert after == before
        session.refresh(item)
        assert item.confirmed_label == REFERENCE_UNRESOLVED
    finally:
        session.close()
