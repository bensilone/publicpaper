"""Findings page groups confirmed studies by paper and keeps a by-item view."""

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite

from publicpapers.models import Item, Paper
from publicpapers.service import (
    finding_author_clause,
    finding_category_clauses,
    new_id,
    paper_source_links,
    recent_finding_papers,
    utcnow,
)
from tests.test_findings import _item, _paper


def _confirm_item(session, paper, *, text, label, quote, evidence, when, position=0, kind="statistic"):
    item = _item(
        session,
        paper,
        text=text,
        label=label,
        quote=quote,
        evidence=evidence,
        when=when,
        kind=kind,
    )
    item.position = position
    return item


def _seed_two_papers(session):
    older = utcnow() - timedelta(hours=6)
    newer = utcnow() - timedelta(minutes=8)
    first = _paper(session, doi="10.9/paper-view-a", title="Alpha sleep study", confirmed=True, year=2019)
    first.authors = ["Ada Lovelace", "Alan Turing"]
    first.field = "biology"
    first.pmcid = "PMC1111111"
    first.topic_field = "Biochemistry, Genetics and Molecular Biology"
    first.topic_subfield = "Genetics"
    first.confirmed_at = older
    second = _paper(session, doi="10.9/paper-view-b", title="Beta oncology study", confirmed=True, year=2021)
    second.authors = ["Grace Hopper"]
    second.field = "medicine"
    second.pmcid = "PMC2222222"
    second.topic_field = "Medicine"
    second.topic_subfield = "Oncology"
    second.topic_subfield_id = "2730"
    second.confirmed_at = newer
    _confirm_item(
        session,
        first,
        text="Alpha consistent quote.",
        label="consistent",
        quote="Alpha consistent quote.",
        evidence={"check": "grim", "consistent": True, "mean": "4.50", "n": 10},
        when=older,
    )
    _confirm_item(
        session,
        first,
        text="Alpha flagged quote.",
        label="statistically_impossible",
        quote="Alpha flagged quote.",
        evidence={"check": "grim", "consistent": False, "mean": "4.51", "n": 10},
        when=older + timedelta(minutes=1),
        position=1,
    )
    _confirm_item(
        session,
        second,
        text="Beta consistent quote.",
        label="consistent",
        quote="Beta consistent quote.",
        evidence={"check": "pvalue", "p_recomputed": 0.04, "statistic": 2.1, "df": 18, "test": "t", "p_reported": "0.04"},
        when=newer,
        kind="statistic",
    )
    session.commit()
    return first, second


def test_findings_defaults_to_papers_with_breakout_and_source_links(client):
    session = client.app.state.Session()
    try:
        _seed_two_papers(session)
    finally:
        session.close()

    page = client.get("/findings")
    assert page.status_code == 200
    text = page.text
    assert 'aria-current="page">By paper</a>' in text
    assert "By item" in text
    assert "Alpha sleep study" in text
    assert "Beta oncology study" in text
    assert "Ada Lovelace" in text
    assert "Grace Hopper" in text
    assert "Alpha flagged quote." in text
    assert "Alpha consistent quote." in text
    assert "Beta consistent quote." in text
    assert "1 substantive flag" in text
    assert "Statistics · 1 flag · 1 consistent" in text
    assert "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1111111/" in text
    assert "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1111111/pdf/" in text
    assert "https://doi.org/10.9/paper-view-a" in text
    assert "Download PDF" in text
    assert "PMC article" in text
    assert "fraud" not in text.casefold()
    assert "prize" not in text.casefold()
    assert "PublicPapers" not in text
    # Newest confirmed paper is listed first.
    assert text.index("Beta oncology study") < text.index("Alpha sleep study")


def test_findings_item_view_toggle_keeps_filters(client):
    session = client.app.state.Session()
    try:
        _seed_two_papers(session)
    finally:
        session.close()

    items = client.get("/findings", params={"view": "items", "status": "flagged", "author": "Lovelace"})
    assert items.status_code == 200
    assert 'aria-current="page">By item</a>' in items.text
    assert "Alpha flagged quote." in items.text
    assert "Alpha consistent quote." not in items.text
    assert "Beta consistent quote." not in items.text
    assert "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1111111/" in items.text
    assert 'href="/findings?view=papers&amp;status=flagged&amp;author=Lovelace"' in items.text
    assert 'name="view" value="items"' in items.text
    assert 'name="author"' in items.text
    assert "Lovelace" in items.text

    papers = client.get("/findings", params={"view": "papers", "author": "Hopper", "category": "medicine"})
    assert papers.status_code == 200
    assert "Beta oncology study" in papers.text
    assert "Alpha sleep study" not in papers.text
    assert 'href="/findings?view=items&amp;author=Hopper&amp;category=medicine"' in papers.text


def test_findings_author_and_category_filters_in_both_views(client):
    session = client.app.state.Session()
    try:
        _seed_two_papers(session)
    finally:
        session.close()

    by_author = client.get("/findings", params={"author": "turing"})
    assert "Alpha sleep study" in by_author.text
    assert "Beta oncology study" not in by_author.text

    by_category = client.get("/findings", params={"category": "biology"})
    assert "Alpha sleep study" in by_category.text
    assert "Beta oncology study" not in by_category.text

    oncology = client.get("/findings", params={"category": "oncology"})
    assert "Beta oncology study" in oncology.text
    assert "Alpha sleep study" not in oncology.text

    items_author = client.get("/findings", params={"view": "items", "author": "Hopper"})
    assert "Beta consistent quote." in items_author.text
    assert "Alpha flagged quote." not in items_author.text

    items_category = client.get("/findings", params={"view": "items", "category": "Biology"})
    assert "Alpha consistent quote." in items_category.text
    assert "Beta consistent quote." not in items_category.text

    missing = client.get("/findings", params={"author": "Nobody Here"})
    assert "No confirmed findings match these filters." in missing.text


def test_findings_paper_pagination_preserves_filters(client):
    session = client.app.state.Session()
    try:
        now = utcnow()
        for index in range(11):
            paper = _paper(
                session,
                doi=f"10.9/page-{index}",
                title=f"Paged study {index}",
                confirmed=True,
                year=2020,
            )
            paper.authors = ["Paged Author"]
            paper.field = "physics"
            paper.confirmed_at = now - timedelta(minutes=index)
            _confirm_item(
                session,
                paper,
                text=f"Paged quote {index}.",
                label="consistent",
                quote=f"Paged quote {index}.",
                evidence={"check": "grim", "consistent": True, "mean": "1.00", "n": 4},
                when=now - timedelta(minutes=index),
            )
        session.commit()
    finally:
        session.close()

    first = client.get("/findings", params={"author": "Paged Author", "category": "physics"})
    assert first.status_code == 200
    assert "Paged study 0" in first.text
    assert "Paged study 10" not in first.text
    assert "Page 1 of 2" in first.text
    assert 'href="/findings?view=papers&amp;author=Paged+Author&amp;category=physics&amp;page=2"' in first.text

    second = client.get(
        "/findings",
        params={"view": "papers", "author": "Paged Author", "category": "physics", "page": 2},
    )
    assert second.status_code == 200
    assert "Paged study 10" in second.text
    assert "Paged study 0" not in second.text
    assert 'href="/findings?view=papers&amp;author=Paged+Author&amp;category=physics"' in second.text
    assert 'href="/findings?view=items&amp;author=Paged+Author&amp;category=physics"' in second.text


def test_findings_collapses_a_long_consistent_breakout(client):
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/many-items", title="Many item study", confirmed=True)
        paper.authors = ["Many Author"]
        paper.pmcid = "PMC3333333"
        when = utcnow() - timedelta(hours=1)
        _confirm_item(
            session,
            paper,
            text="Many flagged quote.",
            label="statistically_impossible",
            quote="Many flagged quote.",
            evidence={"check": "grim", "consistent": False, "mean": "2.22", "n": 8},
            when=when,
        )
        for index in range(8):
            _confirm_item(
                session,
                paper,
                text=f"Many consistent quote {index}.",
                label="consistent",
                quote=f"Many consistent quote {index}.",
                evidence={"check": "grim", "consistent": True, "mean": "2.20", "n": 8},
                when=when + timedelta(minutes=index + 1),
                position=index + 1,
            )
        session.commit()
        payload = recent_finding_papers(session)
    finally:
        session.close()

    assert payload["total"] == 1
    entry = payload["papers"][0]
    assert entry["flagged_count"] == 1
    assert entry["consistent_count"] == 8
    assert entry["collapse_consistent"] is True
    page = client.get("/findings")
    assert "Many flagged quote." in page.text
    assert "1 substantive flag" in page.text
    assert "8 consistent items" in page.text
    assert "<details" in page.text
    assert "Many consistent quote 0." in page.text
    assert "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC3333333/pdf/" in page.text


def test_findings_author_and_category_sql_compiles_for_sqlite_and_postgres():
    author = finding_author_clause("Ada_Lovelace%")
    category = finding_category_clauses("Genetics lab")
    statement = select(Paper.id).where(author, *category)
    for dialect in (sqlite.dialect(), postgresql.dialect()):
        sql = str(statement.compile(dialect=dialect, compile_kwargs={"literal_binds": True})).lower()
        assert "authors" in sql
        assert "like" in sql
        assert "topic_subfield" in sql or "topic_field" in sql


def test_paper_source_links_cover_pmc_doi_and_openalex():
    paper = Paper(
        id=new_id(),
        doi="10.9/links",
        pmcid="12896180",
        title="Link study",
        authors=["Link Author"],
        year=2024,
        field="medicine",
        source="pmc_oa",
        public=True,
        content_hash="sha256:links",
        storage_key="",
        byte_size=1,
        openalex_id="W123",
        created_at=utcnow(),
    )
    links = {row["kind"]: row["url"] for row in paper_source_links(paper)}
    assert links["pmc"] == "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC12896180/"
    assert links["pdf"] == "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC12896180/pdf/"
    assert links["doi"] == "https://doi.org/10.9/links"
    assert links["openalex"] == "https://openalex.org/W123"


def test_unconfirmed_papers_stay_off_the_paper_view(client):
    session = client.app.state.Session()
    try:
        hidden = _paper(session, doi="10.9/hidden-view", title="Hidden queue study", confirmed=False)
        hidden.authors = ["Hidden Author"]
        _item(
            session,
            hidden,
            text="Hidden queue quote.",
            label="consistent",
            quote="Hidden queue quote.",
            evidence={"check": "grim", "consistent": True, "mean": "1.00", "n": 4},
            when=utcnow(),
        )
        session.commit()
    finally:
        session.close()

    page = client.get("/findings")
    assert "Hidden queue study" not in page.text
    assert "Hidden queue quote." not in page.text
    items = client.get("/findings", params={"view": "items"})
    assert "Hidden queue quote." not in items.text
