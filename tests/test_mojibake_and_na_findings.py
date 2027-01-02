"""UTF-8 mojibake repair and public findings that skip not-applicable-only papers."""

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite

from publicpapers.article import readable_article
from publicpapers.intake.jats import parse_jats
from publicpapers.labels import NOT_APPLICABLE
from publicpapers.models import Contributor, Item, Lease, Paper, Submission
from publicpapers.service import (
    _public_confirmed_paper_filter,
    leaderboard_rows,
    new_id,
    pool_block_reason,
    recent_finding_papers,
    recent_findings,
    utcnow,
)
from publicpapers.textrepair import prepare_xml_bytes, repair_text
from tests.test_findings import _contributor, _item, _paper, _touch


def _latin1(text: str) -> str:
    return text.encode("utf-8").decode("latin-1")


def _cp1252(text: str) -> str:
    return text.encode("utf-8").decode("cp1252")


def test_utf8_mojibake_repairs_spaces_dashes_and_quotes_without_touching_names():
    thin = "N" + _latin1("\u2009") + "=" + _latin1("\u2009") + "94"
    assert thin == "Nâ\x80\x89=â\x80\x8994"
    assert repair_text(thin) == "N\u2009=\u200994"
    assert repair_text(_cp1252("N\u2009=\u200994")) == "N\u2009=\u200994"
    assert repair_text("2014" + _latin1("\u2013") + "15") == "2014–15"
    assert repair_text("wait" + _cp1252("\u2014") + "yes") == "wait—yes"
    assert repair_text("one" + _latin1("\u2019") + "s") == "one’s"
    assert repair_text("one" + _cp1252("\u2019") + "s") == "one’s"
    assert repair_text("1" + _latin1("\u00a0") + "h") == "1 h"
    mixed = "José Müller " + thin + " one" + _latin1("\u2019") + "s"
    assert repair_text(mixed) == "José Müller N\u2009=\u200994 one’s"
    for intact in ("José", "Müller", "château", "Nguyễn Văn Dân", "one’s", "N = 94"):
        assert repair_text(intact) == intact
    assert repair_text(repair_text(mixed)) == repair_text(mixed)


def test_misdecoded_abstract_and_latin1_declaration_parse_as_utf8():
    live = (
        "In a sample of self-identified mid-career faculty (N"
        + _latin1("\u2009")
        + "="
        + _latin1("\u2009")
        + "94), within one"
        + _latin1("\u2019")
        + "s department."
    )
    xml = (
        "<?xml version='1.0' encoding='UTF-8'?>"
        "<article><front><article-meta>"
        "<article-title>Age Inclusive Strategies</article-title>"
        "<abstract><p>" + live + "</p></abstract>"
        "</article-meta></front></article>"
    ).encode("utf-8")
    parsed = parse_jats(xml)
    assert "N = 94" in parsed.abstract
    assert "one’s" in parsed.abstract
    assert "â" not in parsed.abstract
    article = readable_article(xml)
    assert article is not None
    assert article["sections"] == []
    assert "N = 94" in article["abstract"]
    assert "â" not in article["abstract"]

    declared = (
        "<?xml version='1.0' encoding='ISO-8859-1'?>"
        "<article><front><article-meta><article-title>T</article-title>"
        "<abstract><p>José Müller wrote N\u2009=\u200994.</p></abstract>"
        "</article-meta></front></article>"
    ).encode("utf-8")
    rewritten = prepare_xml_bytes(declared)
    assert b"UTF-8" in rewritten[:80]
    clean = parse_jats(declared)
    assert "José Müller" in clean.abstract
    assert "N = 94" in clean.abstract


def _confirm(session, paper, item, label, quote):
    now = utcnow()
    paper.confirmed_at = now
    item.confirmed_label = label
    item.confirmed_quote = quote
    item.confirmed_evidence = {"check": "not_applicable" if label == NOT_APPLICABLE else "grim"}
    item.confirmed_at = now
    item.supporter_count = 5
    session.commit()


def test_not_applicable_only_paper_stays_finished_and_off_public_findings(client):
    session = client.app.state.Session()
    try:
        na_paper = _paper(
            session,
            doi="10.9/na-only",
            title="Age Inclusive Strategies to Address Mid-Career Faculty Perceptions",
            confirmed=False,
        )
        na_item = _item(
            session,
            na_paper,
            text="Isolation was higher among those who considered leaving (p=.001).",
            label=None,
            quote=None,
            evidence=None,
            when=utcnow(),
        )
        _confirm(
            session,
            na_paper,
            na_item,
            NOT_APPLICABLE,
            "Isolation was higher among those who considered leaving (p=.001).",
        )
        clean = _paper(session, doi="10.9/clean-finding", title="Clean integer study", confirmed=False)
        clean_item = _item(
            session,
            clean,
            text="The treated group had a mean score of 5.20 (N = 10).",
            label=None,
            quote=None,
            evidence=None,
            when=utcnow() - timedelta(minutes=1),
        )
        _confirm(
            session,
            clean,
            clean_item,
            "consistent",
            "The treated group had a mean score of 5.20 (N = 10).",
        )
        flagged = _paper(session, doi="10.9/flag-finding", title="Flagged integer study", confirmed=False)
        flagged_item = _item(
            session,
            flagged,
            text="The treated group had a mean score of 5.23 (N = 10).",
            label=None,
            quote=None,
            evidence=None,
            when=utcnow() - timedelta(minutes=2),
        )
        _confirm(
            session,
            flagged,
            flagged_item,
            "statistically_impossible",
            "The treated group had a mean score of 5.23 (N = 10).",
        )
        mixed = _paper(session, doi="10.9/mixed-finding", title="Mixed integer study", confirmed=False)
        mixed_clean = _item(
            session,
            mixed,
            text="The mixed mean is 4.50 (N = 10).",
            label=None,
            quote=None,
            evidence=None,
            when=utcnow() - timedelta(minutes=3),
        )
        mixed_na = _item(
            session,
            mixed,
            text="RMSE only table.",
            label=None,
            quote=None,
            evidence=None,
            when=utcnow() - timedelta(minutes=3),
        )
        mixed_na.position = 1
        now = utcnow()
        mixed.confirmed_at = now
        mixed_clean.confirmed_label = "consistent"
        mixed_clean.confirmed_quote = mixed_clean.text
        mixed_clean.confirmed_evidence = {"check": "grim"}
        mixed_clean.confirmed_at = now
        mixed_na.confirmed_label = NOT_APPLICABLE
        mixed_na.confirmed_quote = mixed_na.text
        mixed_na.confirmed_evidence = {"check": "not_applicable"}
        mixed_na.confirmed_at = now
        session.commit()

        stored_na = session.scalar(select(Paper).where(Paper.doi == "10.9/na-only"))
        stored_item = session.scalar(select(Item).where(Item.paper_id == stored_na.id))
        assert stored_na.confirmed_at is not None
        assert pool_block_reason(session, stored_item) == "confirmed"

        papers = recent_finding_papers(session, limit=20, page=1)
        dois = {row["doi"] for row in papers["papers"]}
        assert "10.9/na-only" not in dois
        assert {"10.9/clean-finding", "10.9/flag-finding", "10.9/mixed-finding"} <= dois
        items = recent_findings(session, limit=20, page=1)
        item_dois = {row["doi"] for row in items["findings"]}
        assert "10.9/na-only" not in item_dois
        assert "10.9/clean-finding" in item_dois
        for dialect in (sqlite.dialect(), postgresql.dialect()):
            sql = str(
                select(Paper.id)
                .where(*_public_confirmed_paper_filter())
                .compile(dialect=dialect, compile_kwargs={"literal_binds": False})
            )
            assert "EXISTS" in sql.upper()
    finally:
        session.close()

    findings_papers = client.get("/findings/items")
    assert findings_papers.status_code == 200
    assert "Age Inclusive Strategies" not in findings_papers.text
    assert "Clean integer study" not in findings_papers.text
    assert "Flagged integer study" in findings_papers.text
    findings_items = client.get("/findings/items", params={"view": "list"})
    assert "Age Inclusive Strategies" not in findings_items.text
    assert "Clean integer study" not in findings_items.text
    assert "Flagged integer study" in findings_items.text

    stats = client.get("/api/stats").json()
    assert stats["papers_confirmed"] == 3
    home = client.get("/")
    assert "Age Inclusive Strategies" not in home.text
    assert "Clean integer study" in home.text
    listed = client.get("/api/papers").json()
    assert "10.9/na-only" not in {row["doi"] for row in listed["papers"]}

    lookup = client.get("/lookup", params={"doi": "10.9/na-only"})
    assert lookup.status_code == 200
    assert "No applicable checks were found on this study." in lookup.text
    assert 'chip chip-consistent">Confirmed' not in lookup.text
    assert "1 consistent" not in lookup.text


def test_stored_mojibake_abstract_renders_cleanly_on_lookup(client):
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/mojibake-abstract", title="Mojibake abstract study", confirmed=False)
        paper.abstract_text = (
            "Faculty (Nâ\x80\x89=â\x80\x8994) with José Müller and oneâ\x80\x99s department."
        )
        item = _item(
            session,
            paper,
            text="The treated group had a mean score of 5.20 (N = 10).",
            label=None,
            quote=None,
            evidence=None,
            when=utcnow(),
        )
        _confirm(
            session,
            paper,
            item,
            "consistent",
            "The treated group had a mean score of 5.20 (N = 10).",
        )
    finally:
        session.close()

    html = client.get("/lookup", params={"doi": "10.9/mojibake-abstract"}).text
    assert "José Müller" in html
    assert "N = 94" in html or "N\u2009=\u200994" in html
    assert "one’s" in html or "one's" in html
    assert "â" not in html
    assert "\x80" not in html


def test_leaderboard_excludes_not_applicable_only_confirmed_papers(client):
    now = utcnow()
    session = client.app.state.Session()
    try:
        helper = _contributor(session, "na-board-helper")
        na_paper = _paper(
            session,
            doi="10.9/na-board",
            title="Not applicable only board paper",
            confirmed=False,
        )
        na_item = _item(
            session,
            na_paper,
            text="Isolation was higher among those who considered leaving (p=.001).",
            label=None,
            quote=None,
            evidence=None,
            when=now,
        )
        _confirm(
            session,
            na_paper,
            na_item,
            NOT_APPLICABLE,
            "Isolation was higher among those who considered leaving (p=.001).",
        )
        clean = _paper(session, doi="10.9/clean-board", title="Clean board paper", confirmed=False)
        clean_item = _item(
            session,
            clean,
            text="The treated group had a mean score of 5.20 (N = 10).",
            label=None,
            quote=None,
            evidence=None,
            when=now,
        )
        _confirm(
            session,
            clean,
            clean_item,
            "consistent",
            "The treated group had a mean score of 5.20 (N = 10).",
        )
        mixed = _paper(session, doi="10.9/mixed-board", title="Mixed board paper", confirmed=False)
        mixed_clean = _item(
            session,
            mixed,
            text="The mixed mean is 4.50 (N = 10).",
            label=None,
            quote=None,
            evidence=None,
            when=now,
        )
        mixed_na = _item(
            session,
            mixed,
            text="RMSE only table.",
            label=None,
            quote=None,
            evidence=None,
            when=now,
        )
        mixed_na.position = 1
        mixed.confirmed_at = now
        mixed_clean.confirmed_label = "consistent"
        mixed_clean.confirmed_quote = mixed_clean.text
        mixed_clean.confirmed_evidence = {"check": "grim"}
        mixed_clean.confirmed_at = now
        mixed_na.confirmed_label = NOT_APPLICABLE
        mixed_na.confirmed_quote = mixed_na.text
        mixed_na.confirmed_evidence = {"check": "not_applicable"}
        mixed_na.confirmed_at = now
        session.flush()
        _touch(session, helper, na_item, agreed=True, when=now)
        _touch(session, helper, clean_item, agreed=True, when=now)
        _touch(session, helper, mixed_clean, agreed=True, when=now)
        session.commit()
        for dialect in (sqlite.dialect(), postgresql.dialect()):
            sql = str(
                select(Paper.id)
                .where(*_public_confirmed_paper_filter())
                .compile(dialect=dialect, compile_kwargs={"literal_binds": False})
            )
            assert "EXISTS" in sql.upper()
        rows = leaderboard_rows(session, cache_seconds=0)
        assert rows[0]["login"] == "na-board-helper"
        assert rows[0]["submissions"] == 3
        assert rows[0]["confirmed_checks"] == 3
        assert rows[0]["papers_helped"] == 2
        assert rows[0]["score"] == 3 + 30 + 50
    finally:
        session.close()

    api = client.get("/api/leaderboard").json()["contributors"]
    assert api[0]["login"] == "na-board-helper"
    assert api[0]["papers_helped"] == 2
    page = client.get("/leaderboard")
    assert page.status_code == 200
    assert "na-board-helper" in page.text
    home = client.get("/")
    assert "2 papers confirmed" in home.text
    assert "3 papers confirmed" not in home.text
