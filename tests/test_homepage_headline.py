"""Homepage findings summary counts confirmed-issue papers, not items."""

from datetime import timedelta

from publicpapers.homepage import (
    SNAPSHOT_NAME,
    drop_homepage_snapshot_memory,
    payload_is_complete,
    reset_homepage_snapshot_cache,
)
from publicpapers.inconsistent import format_papers_headline, inconsistency_headline
from publicpapers.labels import (
    FLAG_LABELS,
    PUBLISHER_CORRECTION,
    REFERENCE_METADATA_MISMATCH,
    REFERENCE_NOT_FOUND_NOTE,
    RETRACTED_CITATION,
    is_citation_note,
    is_substantive_flag,
)
from publicpapers.models import HomepageSnapshot, Paper
from publicpapers.service import utcnow
from tests.test_findings import _paper
from tests.test_findings_views import _confirm_item


def _headline(client) -> dict:
    session = client.app.state.Session()
    try:
        return inconsistency_headline(session)
    finally:
        session.close()


def _seed_flagged_paper(
    session,
    *,
    doi: str,
    title: str,
    cited: int,
    items: list[tuple[str, str, dict]],
    confirmed: bool = True,
    public: bool = True,
    source: str = "pmc_oa",
    hidden_flag: bool = False,
) -> Paper:
    paper = _paper(
        session,
        doi=doi,
        title=title,
        confirmed=confirmed,
        public=public,
        source=source,
    )
    paper.cited_by_count = cited
    when = utcnow() - timedelta(hours=1)
    for index, (label, kind, evidence) in enumerate(items):
        _confirm_item(
            session,
            paper,
            text=f"{title} item {index}.",
            label=label,
            quote=f"{title} item {index}.",
            evidence=evidence,
            when=when + timedelta(minutes=index),
            position=index,
            kind=kind,
        )
    if hidden_flag:
        hidden = _confirm_item(
            session,
            paper,
            text=f"{title} hidden flag.",
            label="statistically_impossible",
            quote=f"{title} hidden flag.",
            evidence={"check": "grim", "consistent": False, "mean": "4.51", "n": 10},
            when=when,
            kind="statistic",
        )
        hidden.is_hidden_test = True
    session.commit()
    return paper


def test_flag_labels_split_cleanly_into_substantive_and_citation_notes():
    substantive = {label for label in FLAG_LABELS if is_substantive_flag(label)}
    notes = {label for label in FLAG_LABELS if is_citation_note(label)}
    assert substantive
    assert notes
    assert substantive.isdisjoint(notes)
    assert substantive | notes == set(FLAG_LABELS)
    assert RETRACTED_CITATION in substantive
    assert REFERENCE_METADATA_MISMATCH in notes
    assert PUBLISHER_CORRECTION in notes


def test_format_papers_headline_handles_singular_plural_and_zero():
    assert format_papers_headline(papers=0, substantive=0, citation_notes=0, citations=0) == ""
    assert (
        format_papers_headline(papers=1, substantive=1, citation_notes=0, citations=1)
        == "1 paper with confirmed issues: 1 substantive, 0 citation notes. This paper is cited 1 time"
    )
    assert (
        format_papers_headline(papers=1, substantive=0, citation_notes=1, citations=0)
        == "1 paper with confirmed issues: 0 substantive, 1 citation note. This paper is cited 0 times"
    )
    assert (
        format_papers_headline(papers=2, substantive=1, citation_notes=1, citations=2)
        == "2 papers with confirmed issues: 1 substantive, 1 citation note. These papers are cited 2 times"
    )
    assert (
        format_papers_headline(papers=231, substantive=80, citation_notes=151, citations=19267)
        == "231 papers with confirmed issues: 80 substantive, 151 citation notes. These papers are cited 19,267 times"
    )
    text = format_papers_headline(papers=3, substantive=2, citation_notes=1, citations=9)
    folded = text.casefold()
    assert "fraud" not in folded
    assert "prize" not in folded
    assert "check" not in folded


def test_empty_database_hides_the_homepage_headline(client):
    headline = _headline(client)
    assert headline["papers"] == 0
    assert headline["substantive"] == 0
    assert headline["citation_notes"] == 0
    assert headline["citations"] == 0
    assert headline["text"] == ""
    home = client.get("/")
    assert home.status_code == 200
    assert "papers with confirmed issues" not in home.text
    assert "inconsistencies confirmed" not in home.text


def test_headline_counts_papers_and_splits_substantive_from_citation_notes(client):
    session = client.app.state.Session()
    try:
        _seed_flagged_paper(
            session,
            doi="10.9/headline-substantive",
            title="Substantive sleep study",
            cited=12,
            items=[
                (
                    "statistically_impossible",
                    "statistic",
                    {"check": "grim", "consistent": False, "mean": "4.51", "n": 10},
                ),
                (
                    "statistically_impossible",
                    "statistic",
                    {"check": "grim", "consistent": False, "mean": "4.52", "n": 10},
                ),
                (
                    REFERENCE_METADATA_MISMATCH,
                    "reference",
                    {"check": "reference", "consistent": False},
                ),
            ],
        )
        _seed_flagged_paper(
            session,
            doi="10.9/headline-notes",
            title="Citation notes review",
            cited=30,
            items=[
                (
                    REFERENCE_METADATA_MISMATCH,
                    "reference",
                    {"check": "reference", "consistent": False},
                ),
                (
                    "reference_unresolved",
                    "reference",
                    {"check": "reference", "consistent": False},
                ),
            ],
        )
        _seed_flagged_paper(
            session,
            doi="10.9/headline-retracted",
            title="Retracted citation study",
            cited=5,
            items=[
                (
                    RETRACTED_CITATION,
                    "reference",
                    {"check": "reference", "consistent": False, "retracted": True},
                )
            ],
        )
        _seed_flagged_paper(
            session,
            doi="10.9/headline-correction",
            title="Publisher correction notice",
            cited=7,
            items=[
                (
                    PUBLISHER_CORRECTION,
                    "statistic",
                    {"check": "editorial_notice", "consistent": False},
                )
            ],
        )
        _seed_flagged_paper(
            session,
            doi="10.9/headline-clean",
            title="Consistent only study",
            cited=99,
            items=[
                (
                    "consistent",
                    "statistic",
                    {"check": "grim", "consistent": True, "mean": "4.50", "n": 10},
                )
            ],
        )
        _seed_flagged_paper(
            session,
            doi="10.9/headline-note-only",
            title="Lookup miss study",
            cited=44,
            items=[
                (
                    "not_applicable",
                    "reference",
                    {"check": "reference", "note": REFERENCE_NOT_FOUND_NOTE},
                )
            ],
        )
        _seed_flagged_paper(
            session,
            doi="10.9/headline-open",
            title="Unconfirmed flagged study",
            cited=80,
            confirmed=False,
            items=[
                (
                    "p_value_mismatch",
                    "statistic",
                    {"check": "pvalue", "p_reported": "0.03", "p_recomputed": 0.41, "statistic": 0.83, "df": 28, "test": "t"},
                )
            ],
        )
        _seed_flagged_paper(
            session,
            doi="10.9/headline-hidden",
            title="Hidden test flag study",
            cited=18,
            items=[
                (
                    "consistent",
                    "statistic",
                    {"check": "grim", "consistent": True, "mean": "4.50", "n": 10},
                )
            ],
            hidden_flag=True,
        )
    finally:
        session.close()

    headline = _headline(client)
    assert headline["papers"] == 4
    assert headline["substantive"] == 2
    assert headline["citation_notes"] == 2
    assert headline["citations"] == 54
    assert headline["text"] == (
        "4 papers with confirmed issues: 2 substantive, 2 citation notes. "
        "These papers are cited 54 times"
    )

    home = client.get("/")
    assert home.status_code == 200
    featured = home.text.split('aria-label="Featured findings"', 1)[1].split('aria-label="How it works"', 1)[0]
    assert (
        "4 papers with confirmed issues: 2 substantive, 2 citation notes. "
        "These papers are cited 54 times."
    ) in featured
    folded = featured.casefold()
    assert "fraud" not in folded
    assert "prize" not in folded
    assert "inconsistencies confirmed" not in folded
    assert "checks" not in folded


def test_homepage_headline_is_cached_with_the_snapshot(client):
    session = client.app.state.Session()
    try:
        _seed_flagged_paper(
            session,
            doi="10.9/headline-snap-a",
            title="Snapshot first study",
            cited=11,
            items=[
                (
                    "inconsistent",
                    "statistic",
                    {"check": "grim", "consistent": False, "mean": "4.51", "n": 10},
                )
            ],
        )
    finally:
        session.close()

    client.app.state.settings.homepage_snapshot_seconds = 1800
    reset_homepage_snapshot_cache()
    first = client.get("/")
    assert first.status_code == 200
    assert (
        "1 paper with confirmed issues: 1 substantive, 0 citation notes. "
        "This paper is cited 11 times."
    ) in first.text

    session = client.app.state.Session()
    try:
        _seed_flagged_paper(
            session,
            doi="10.9/headline-snap-b",
            title="Snapshot later notes study",
            cited=19,
            items=[
                (
                    REFERENCE_METADATA_MISMATCH,
                    "reference",
                    {"check": "reference", "consistent": False},
                )
            ],
        )
        row = session.get(HomepageSnapshot, SNAPSHOT_NAME)
        assert row is not None
        assert payload_is_complete(row.payload)
        stored = row.payload["inconsistency_headline"]
        assert stored["papers"] == 1
        assert stored["substantive"] == 1
        assert stored["citation_notes"] == 0
        assert stored["citations"] == 11
    finally:
        session.close()

    drop_homepage_snapshot_memory()
    second = client.get("/")
    assert second.status_code == 200
    assert (
        "1 paper with confirmed issues: 1 substantive, 0 citation notes. "
        "This paper is cited 11 times."
    ) in second.text
    assert "2 papers with confirmed issues" not in second.text
