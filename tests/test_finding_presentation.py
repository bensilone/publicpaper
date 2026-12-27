"""Presentation tiers, summaries, grouping, and abstract heading cleanup."""

from datetime import timedelta

from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy import select

from publicpapers.labels import (
    FLAG_LABELS,
    PUBLISHER_CORRECTION,
    PUBLISHER_EXPRESSION_OF_CONCERN,
    PUBLISHER_RETRACTION,
    REFERENCE_METADATA_MISMATCH,
    REFERENCE_UNRESOLVED,
    RETRACTED_CITATION,
    finding_summary,
    finding_tier,
    is_citation_note,
    is_flag,
    is_substantive_flag,
)
from publicpapers.models import Paper
from publicpapers.presentation import (
    check_group_heading,
    present_findings,
    strip_leading_abstract_heading,
)
from publicpapers.service import finding_author_clause, finding_category_clauses, utcnow
from tests.test_findings import _item, _paper
from tests.test_findings_views import _confirm_item


def test_flag_labels_and_scoring_keys_stay_unchanged():
    assert REFERENCE_METADATA_MISMATCH in FLAG_LABELS
    assert REFERENCE_UNRESOLVED in FLAG_LABELS
    assert PUBLISHER_CORRECTION in FLAG_LABELS
    assert RETRACTED_CITATION in FLAG_LABELS
    assert is_flag(REFERENCE_METADATA_MISMATCH)
    assert is_flag("statistically_impossible")


def test_finding_tier_splits_substantive_flags_from_citation_notes():
    assert finding_tier("consistent") == "consistent"
    assert finding_tier("rng_match_disclosed") == "consistent"
    assert finding_tier("no_match") == "consistent"
    assert finding_tier("statistically_impossible") == "substantive"
    assert finding_tier("inconsistent") == "substantive"
    assert finding_tier("p_value_mismatch") == "substantive"
    assert finding_tier("rng_match_undisclosed") == "substantive"
    assert finding_tier(RETRACTED_CITATION) == "substantive"
    assert finding_tier(PUBLISHER_RETRACTION) == "substantive"
    assert finding_tier(PUBLISHER_EXPRESSION_OF_CONCERN) == "substantive"
    assert finding_tier("arm_sum_mismatch") == "substantive"
    assert finding_tier("registry_enrollment_mismatch") == "substantive"
    assert finding_tier(REFERENCE_METADATA_MISMATCH) == "citation_note"
    assert finding_tier(REFERENCE_UNRESOLVED) == "citation_note"
    assert finding_tier(PUBLISHER_CORRECTION) == "citation_note"
    assert is_citation_note(REFERENCE_METADATA_MISMATCH)
    assert not is_substantive_flag(REFERENCE_METADATA_MISMATCH)
    assert is_substantive_flag(RETRACTED_CITATION)
    assert finding_tier("not_applicable") == "not_applicable"


def test_finding_summary_covers_every_combination():
    assert finding_summary(substantive=0, citation_notes=0) == "All checks consistent"
    assert finding_summary(substantive=0, citation_notes=13) == "No substantive flags · 13 citation notes"
    assert finding_summary(substantive=0, citation_notes=1) == "No substantive flags · 1 citation note"
    assert finding_summary(substantive=2, citation_notes=0) == "2 substantive flags"
    assert finding_summary(substantive=1, citation_notes=0) == "1 substantive flag"
    assert finding_summary(substantive=2, citation_notes=5) == "2 substantive flags · 5 citation notes"
    assert finding_summary(substantive=1, citation_notes=1) == "1 substantive flag · 1 citation note"


def test_check_group_heading_lists_only_present_counts():
    assert (
        check_group_heading("References", substantive=0, citation_notes=13, consistent=200)
        == "References · 13 notes · 200 consistent"
    )
    assert check_group_heading("Statistics", substantive=2, citation_notes=0, consistent=8) == (
        "Statistics · 2 flags · 8 consistent"
    )
    assert check_group_heading("Code", substantive=1, citation_notes=0, consistent=0) == "Code · 1 flag"


def test_present_findings_groups_by_check_type():
    payload = present_findings(
        [
            {"kind": "statistic", "check": "grim", "label": "consistent"},
            {"kind": "statistic", "check": "grim", "label": "statistically_impossible"},
            {"kind": "table", "check": "arm_sum", "label": "consistent"},
            {"kind": "code_consistency", "check": "code_consistency", "label": "inconsistent"},
            {"kind": "reference", "check": "reference", "label": "reference_metadata_mismatch"},
            {"kind": "reference", "check": "reference", "label": "consistent"},
            {"kind": "statistic", "check": "editorial_notice", "label": "publisher_correction"},
        ]
    )
    assert payload["summary"] == "2 substantive flags · 2 citation notes"
    titles = [group["title"] for group in payload["check_groups"]]
    assert titles == ["Statistics", "Tables", "Code", "References", "Publisher notices"]
    references = next(group for group in payload["check_groups"] if group["key"] == "references")
    assert references["heading"] == "References · 1 note · 1 consistent"
    assert references["citation_note_count"] == 1
    assert references["consistent_count"] == 1


def test_strip_leading_abstract_heading_only_when_redundant():
    assert strip_leading_abstract_heading("Abstract Background of the study.") == "Background of the study."
    assert strip_leading_abstract_heading("Abstract: Methods and results.") == "Methods and results."
    assert strip_leading_abstract_heading("Abstract:Background without a space.") == "Background without a space."
    assert strip_leading_abstract_heading("This abstract describes a small integer study.") == (
        "This abstract describes a small integer study."
    )
    assert strip_leading_abstract_heading("Abstracts of randomized trials were screened.") == (
        "Abstracts of randomized trials were screened."
    )
    assert strip_leading_abstract_heading("Background already clean.") == "Background already clean."


def _seed_notes_only_paper(session, *, notes=13, consistent=8):
    paper = _paper(session, doi="10.9/pmc12896180", title="Citation notes study", confirmed=True)
    paper.authors = ["Notes Author"]
    paper.pmcid = "PMC12896180"
    paper.abstract_text = "Abstract Background of a citation-notes paper."
    when = utcnow() - timedelta(hours=1)
    for index in range(notes):
        _confirm_item(
            session,
            paper,
            text=f"Cited work {index}.",
            label="reference_metadata_mismatch",
            quote=f"Cited work {index}.",
            evidence={"check": "reference", "consistent": False},
            when=when + timedelta(minutes=index),
            position=index,
            kind="reference",
        )
    for index in range(consistent):
        _confirm_item(
            session,
            paper,
            text=f"Matched citation {index}.",
            label="consistent",
            quote=f"Matched citation {index}.",
            evidence={"check": "reference", "consistent": True},
            when=when + timedelta(minutes=notes + index),
            position=notes + index,
            kind="reference",
        )
    session.commit()
    return paper


def test_findings_and_lookup_keep_citation_notes_collapsed(client):
    session = client.app.state.Session()
    try:
        _seed_notes_only_paper(session)
    finally:
        session.close()

    findings = client.get("/findings")
    assert findings.status_code == 200
    text = findings.text
    assert "No substantive flags · 13 citation notes" in text
    assert "References · 13 notes · 8 consistent" in text
    assert "13 citation notes" in text
    assert "8 consistent items" in text
    assert "<details" in text
    assert "Cited work 0." in text
    assert "Flagged items" not in text
    # Grouped by-paper rows should not repeat the check-type chip on every item.
    paper_html = text.split("Citation notes study", 1)[1]
    assert paper_html.count(">Reference</span>") == 0
    assert "PublicPapers" not in text

    lookup = client.get("/lookup", params={"doi": "10.9/pmc12896180"})
    assert lookup.status_code == 200
    html = lookup.text
    assert "No substantive flags · 13 citation notes" in html
    assert "References · 13 notes · 8 consistent" in html
    assert "Citation note" in html
    assert "Flagged for review" not in html
    assert html.count('class="finding-fold-check"') == 0
    assert "<h3>Abstract</h3>" in html
    assert "Abstract Background of a citation-notes paper." not in html
    assert "Background of a citation-notes paper." in html
    assert "finding-notes" in html
    assert "finding-consistent" in html


def test_lookup_strips_abstract_colon_prefix_and_leaves_normal_text(client):
    session = client.app.state.Session()
    try:
        colon = _paper(session, doi="10.9/abstract-colon", title="Colon abstract study", confirmed=True)
        colon.abstract_text = "Abstract: Printed means were checked against integer bounds."
        _item(
            session,
            colon,
            text="Mean 4.50 n 10.",
            label="consistent",
            quote="Mean 4.50 n 10.",
            evidence={"check": "grim", "consistent": True, "mean": "4.50", "n": 10},
            when=utcnow(),
        )
        plain = _paper(session, doi="10.9/abstract-plain", title="Plain abstract study", confirmed=True)
        plain.abstract_text = "Printed means were checked against integer bounds."
        _item(
            session,
            plain,
            text="Mean 3.00 n 8.",
            label="consistent",
            quote="Mean 3.00 n 8.",
            evidence={"check": "grim", "consistent": True, "mean": "3.00", "n": 8},
            when=utcnow(),
        )
        session.commit()
    finally:
        session.close()

    colon_html = client.get("/lookup", params={"doi": "10.9/abstract-colon"}).text
    assert "Printed means were checked against integer bounds." in colon_html
    assert "Abstract: Printed means" not in colon_html
    assert "All checks consistent" in colon_html

    plain_html = client.get("/lookup", params={"doi": "10.9/abstract-plain"}).text
    assert "Printed means were checked against integer bounds." in plain_html


def test_lookup_shows_substantive_flags_apart_from_citation_notes(client):
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/mixed-findings", title="Mixed findings study", confirmed=True)
        paper.abstract_text = "A mixed study."
        when = utcnow()
        _confirm_item(
            session,
            paper,
            text="Impossible mean.",
            label="statistically_impossible",
            quote="Impossible mean.",
            evidence={"check": "grim", "consistent": False, "mean": "4.51", "n": 10},
            when=when,
        )
        _confirm_item(
            session,
            paper,
            text="Mismatched citation.",
            label="reference_unresolved",
            quote="Mismatched citation.",
            evidence={"check": "reference", "consistent": False},
            when=when + timedelta(minutes=1),
            position=1,
            kind="reference",
        )
        session.commit()
    finally:
        session.close()

    html = client.get("/lookup", params={"doi": "10.9/mixed-findings"}).text
    assert "1 substantive flag · 1 citation note" in html
    assert "Statistics · 1 flag" in html
    assert "References · 1 note" in html
    assert "Flagged for review" in html
    assert "Citation note" in html
    findings = client.get("/findings").text
    assert "1 substantive flag · 1 citation note" in findings
    assert "Impossible mean." in findings
    assert "finding-fold finding-fold-flagged" in findings
    flagged_summary = findings.split("finding-fold-flagged", 1)[1].split("</summary>", 1)[0]
    assert "Impossible mean." in flagged_summary


def test_by_item_view_keeps_check_labels_for_mixed_kinds(client):
    session = client.app.state.Session()
    try:
        _seed_notes_only_paper(session, notes=1, consistent=1)
    finally:
        session.close()

    items = client.get("/findings", params={"view": "items"})
    assert items.status_code == 200
    assert "finding-fold-check" in items.text
    assert ">Reference</span>" in items.text
    assert "Citation note" in items.text


def test_homepage_lists_a_confirmed_study_once_when_it_has_many_items(client):
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/many-items-home", title="Many items confirmed study", confirmed=True)
        when = utcnow() - timedelta(hours=1)
        for index in range(12):
            _confirm_item(
                session,
                paper,
                text=f"Confirmed item {index} on the many-items study.",
                label="consistent",
                quote=f"Confirmed item {index} on the many-items study.",
                evidence={"check": "grim", "consistent": True, "mean": "4.50", "n": 10},
                when=when + timedelta(minutes=index),
                position=index,
            )
        session.commit()
    finally:
        session.close()

    home = client.get("/")
    assert home.status_code == 200
    recent = home.text.split('aria-label="Recent findings"', 1)[1].split('aria-label="Leaderboard"', 1)[0]
    assert recent.count("Many items confirmed study") == 1
    assert "12 items" in recent
    assert home.text.count("Many items confirmed study") < 10
    findings = client.get("/findings")
    assert findings.text.count("Many items confirmed study") == 1


def test_findings_filter_sql_still_compiles_for_sqlite_and_postgres():
    author = finding_author_clause("Ada_Lovelace%")
    category = finding_category_clauses("Genetics lab")
    statement = select(Paper.id).where(author, *category)
    for dialect in (sqlite.dialect(), postgresql.dialect()):
        sql = str(statement.compile(dialect=dialect, compile_kwargs={"literal_binds": True})).lower()
        assert "authors" in sql
        assert "like" in sql
