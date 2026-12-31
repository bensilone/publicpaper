"""Strict full-text license gate for paper pages, Layer 2, and overrides."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import inspect, text

from publicpapers.corpus.license import (
    FULL_TEXT_LICENSE_NOTE,
    classify_license,
    license_allows_full_text,
    paper_may_show_full_text,
)
from publicpapers.db import init_db, upgrade_schema
from publicpapers.jobs.papers import license_hidden_report_rows, license_override_command
from publicpapers.models import CorpusPaper, Paper, PaperLicenseOverride
from publicpapers.reviews import paper_license_redistributable
from publicpapers.service import new_id, utcnow
from tests.test_findings import _item, _paper
from tests.test_paper_page import HASH, JATS, _confirm_paper

SPELLED_CC_BY = "Creative Commons Attribution 4.0 International License"
SPELLED_CC_BY_SA = "Creative Commons Attribution-ShareAlike 4.0 International License"
SPELLED_CC_BY_NC = "Creative Commons Attribution-NonCommercial 4.0 International License"
SPELLED_CC_BY_ND = "Creative Commons Attribution-NoDerivatives 4.0 International License"
SPELLED_CC_BY_NC_ND = "Creative Commons Attribution-NonCommercial-NoDerivatives 4.0 International License"
INTRO = "The introduction explains why the printed mean needs a check."


@pytest.mark.parametrize(
    ("raw", "code", "allowed"),
    [
        ("CC-BY-4.0", "cc-by", True),
        ("CC BY 4.0", "cc-by", True),
        ("CC-BY-SA-4.0", "cc-by-sa", True),
        ("CC0", "cc0", True),
        ("public domain", "cc0", True),
        (SPELLED_CC_BY, "cc-by", True),
        ("This article is licensed under a Creative Commons Attribution 4.0 International License.", "cc-by", True),
        (SPELLED_CC_BY_SA, "cc-by-sa", True),
        (SPELLED_CC_BY_NC, "cc-by-nc", False),
        (SPELLED_CC_BY_ND, "cc-by-nd", False),
        (SPELLED_CC_BY_NC_ND, "cc-by-nc-nd", False),
        ("Creative Commons Attribution NonCommercial NoDerivatives 4.0", "cc-by-nc-nd", False),
        ("CC-BY-NC-4.0", "cc-by-nc", False),
        ("CC-BY-ND-4.0", "cc-by-nd", False),
        ("", "unknown", False),
        (None, "unknown", False),
        ("All rights reserved", "all-rights-reserved", False),
    ],
)
def test_spelled_out_and_short_license_strings(raw, code, allowed):
    decision = classify_license(raw, source_open=False)
    assert decision.code == code
    assert license_allows_full_text(raw) is allowed
    if raw and ("NonCommercial" in raw or "NoDerivatives" in raw or "NC" in raw or "-ND" in raw):
        assert allowed is False
        assert decision.redistributable is False


def test_nc_nd_wording_is_never_allowed():
    for raw in (
        SPELLED_CC_BY_NC,
        SPELLED_CC_BY_ND,
        SPELLED_CC_BY_NC_ND,
        "https://creativecommons.org/licenses/by-nc/4.0/",
        "https://creativecommons.org/licenses/by-nd/4.0/",
        "cc_by_nc_nd",
    ):
        assert license_allows_full_text(raw) is False
        assert classify_license(raw, source_open=True).redistributable is False


def _store_snapshot(client, paper):
    key = f"snapshots/{paper.id}/{HASH}.xml"
    paper.storage_key = client.app.state.storage.put_bytes(key, JATS, "application/xml")
    paper.content_hash = "sha256:" + HASH


def _confirmed_snapshot_paper(
    client,
    *,
    doi,
    license,
    pmcid,
    abstract="This abstract describes a small integer study of treated scores.",
):
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi=doi, title="Readable integer study", confirmed=False)
        paper.pmcid = pmcid
        paper.license = license
        paper.abstract_text = abstract
        item = _item(
            session,
            paper,
            text="The treated group had a mean score of 5.20 (N = 10) on the integer scale.",
            label=None,
            quote=None,
            evidence=None,
            when=utcnow(),
        )
        _store_snapshot(client, paper)
        _confirm_paper(
            session,
            paper,
            [
                (
                    item,
                    "consistent",
                    "The treated group had a mean score of 5.20 (N = 10) on the integer scale.",
                    {"check": "grim", "consistent": True, "mean": "5.20", "n": 10},
                )
            ],
        )
        paper.content_hash = "sha256:" + HASH
        session.commit()
        return paper.id
    finally:
        session.close()


def test_paper_page_hides_nc_full_text_and_keeps_findings(client):
    _confirmed_snapshot_paper(client, doi="10.9/nc-snapshot", license="CC-BY-NC-4.0", pmcid="PMC5550101")
    page = client.get("/lookup", params={"doi": "10.9/nc-snapshot"})
    html = page.text
    assert page.status_code == 200
    assert page.headers.get("cache-control") == "private, no-store"
    assert FULL_TEXT_LICENSE_NOTE in html
    assert "This abstract describes a small integer study of treated scores." in html
    assert INTRO not in html
    assert "Scores by group" not in html
    assert "The treated group had a mean score of 5.20 (N = 10) on the integer scale." in html
    assert "Agrees with the printed values" in html
    assert "PMC article" in html
    assert "fraud" not in html.casefold()
    assert "prize" not in html.casefold()


def test_paper_page_hides_unknown_license_snapshot(client):
    _confirmed_snapshot_paper(client, doi="10.9/unknown-snapshot", license=None, pmcid="PMC5550102")
    html = client.get("/lookup", params={"doi": "10.9/unknown-snapshot"}).text
    assert FULL_TEXT_LICENSE_NOTE in html
    assert INTRO not in html
    assert "This abstract describes a small integer study of treated scores." in html


def test_paper_page_shows_spelled_out_cc_by(client):
    _confirmed_snapshot_paper(client, doi="10.9/spelled-cc-by", license=SPELLED_CC_BY, pmcid="PMC5550103")
    html = client.get("/lookup", params={"doi": "10.9/spelled-cc-by"}).text
    assert INTRO in html
    assert FULL_TEXT_LICENSE_NOTE not in html


def test_stricter_when_intake_and_corpus_disagree(client):
    paper_id = _confirmed_snapshot_paper(client, doi="10.9/disagree-license", license="CC-BY-4.0", pmcid="PMC5550104")
    session = client.app.state.Session()
    try:
        paper = session.get(Paper, paper_id)
        now = utcnow()
        session.add(
            CorpusPaper(
                id=new_id(),
                pmcid=paper.pmcid,
                doi=paper.doi,
                title=paper.title,
                license="CC-BY-NC-4.0",
                license_code="cc-by-nc",
                redistributable=False,
                source="europepmc",
                source_url="https://example.test/paper",
                paper_id=paper.id,
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
        paper = session.get(Paper, paper_id)
        assert paper_may_show_full_text(session, paper) is False
        assert paper_license_redistributable(session, paper) is False
    finally:
        session.close()
    html = client.get("/lookup", params={"doi": "10.9/disagree-license"}).text
    assert FULL_TEXT_LICENSE_NOTE in html
    assert INTRO not in html


def test_corpus_cc_by_does_not_override_unknown_intake(client):
    paper_id = _confirmed_snapshot_paper(client, doi="10.9/unknown-intake", license=None, pmcid="PMC5550105")
    session = client.app.state.Session()
    try:
        paper = session.get(Paper, paper_id)
        now = utcnow()
        session.add(
            CorpusPaper(
                id=new_id(),
                pmcid=paper.pmcid,
                doi=paper.doi,
                title=paper.title,
                license="CC BY 4.0",
                license_code="cc-by",
                redistributable=True,
                source="europepmc",
                source_url="https://example.test/paper",
                paper_id=paper.id,
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
        paper = session.get(Paper, paper_id)
        assert paper_license_redistributable(session, paper) is False
    finally:
        session.close()


def test_admin_override_can_reenable_reviewed_paper(client):
    paper_id = _confirmed_snapshot_paper(
        client,
        doi="10.9/override-cc-by",
        license="Publisher custom open-access wording",
        pmcid="PMC5550106",
    )
    html = client.get("/lookup", params={"doi": "10.9/override-cc-by"}).text
    assert FULL_TEXT_LICENSE_NOTE in html
    assert INTRO not in html

    session = client.app.state.Session()
    try:
        assert (
            license_override_command(
                paper_id=paper_id,
                allow=True,
                note="Human-reviewed spelled-out CC-BY",
                reviewed_by="operator",
                session=session,
            )
            == 0
        )
        paper = session.get(Paper, paper_id)
        assert paper_may_show_full_text(session, paper) is True
        row = session.get(PaperLicenseOverride, paper_id)
        assert row is not None
        assert row.allowed is True
        assert row.reviewed_by == "operator"
    finally:
        session.close()

    html = client.get("/lookup", params={"doi": "10.9/override-cc-by"}).text
    assert INTRO in html
    assert FULL_TEXT_LICENSE_NOTE not in html

    session = client.app.state.Session()
    try:
        assert license_override_command(paper_id=paper_id, clear=True, session=session) == 0
        paper = session.get(Paper, paper_id)
        assert paper_may_show_full_text(session, paper) is False
    finally:
        session.close()
    html = client.get("/lookup", params={"doi": "10.9/override-cc-by"}).text
    assert INTRO not in html


def test_hidden_snapshot_report_lists_license_strings(client):
    hidden_id = _confirmed_snapshot_paper(client, doi="10.9/hidden-report", license="CC-BY-ND-4.0", pmcid="PMC5550107")
    shown_id = _confirmed_snapshot_paper(client, doi="10.9/shown-report", license="CC-BY-4.0", pmcid="PMC5550108")
    session = client.app.state.Session()
    try:
        hidden = session.get(Paper, hidden_id)
        now = utcnow()
        session.add(
            CorpusPaper(
                id=new_id(),
                pmcid=hidden.pmcid,
                doi=hidden.doi,
                title=hidden.title,
                license="CC BY-ND 4.0",
                license_code="cc-by-nd",
                redistributable=False,
                source="europepmc",
                source_url="https://example.test/paper",
                paper_id=hidden.id,
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
        rows = license_hidden_report_rows(session)
        ids = {row["paper_id"] for row in rows}
        assert hidden_id in ids
        assert shown_id not in ids
        match = next(row for row in rows if row["paper_id"] == hidden_id)
        assert match["intake_license"] == "CC-BY-ND-4.0"
        assert match["corpus_license"] == "CC BY-ND 4.0"
        assert match["corpus_license_code"] == "cc-by-nd"
    finally:
        session.close()


def test_upgrade_schema_creates_paper_license_overrides_idempotently(client):
    engine = client.app.state.engine
    init_db(engine, corpus_indexes=False)
    upgrade_schema(engine, corpus_indexes=False)
    upgrade_schema(engine, corpus_indexes=False)
    tables = set(inspect(engine).get_table_names())
    assert "paper_license_overrides" in tables
    columns = {info["name"] for info in inspect(engine).get_columns("paper_license_overrides")}
    for name in ("paper_id", "allowed", "note", "reviewed_by", "reviewed_at"):
        assert name in columns
    with engine.connect() as conn:
        if engine.dialect.name == "sqlite":
            sql = conn.execute(
                text("SELECT sql FROM sqlite_master WHERE name = 'paper_license_overrides'")
            ).scalar()
            assert sql is not None
            assert "CONCURRENTLY" not in sql.upper()
        else:
            names = {
                row[0]
                for row in conn.execute(
                    text("SELECT indexname FROM pg_indexes WHERE tablename = 'paper_license_overrides'")
                )
            }
            assert names


def test_override_row_round_trip_on_this_database(client):
    paper_id = _confirmed_snapshot_paper(client, doi="10.9/override-round-trip", license="CC-BY-4.0", pmcid="PMC5550109")
    session = client.app.state.Session()
    try:
        session.add(
            PaperLicenseOverride(
                paper_id=paper_id,
                allowed=False,
                note="deny",
                reviewed_by="operator",
                reviewed_at=datetime.now(timezone.utc),
            )
        )
        session.commit()
        paper = session.get(Paper, paper_id)
        assert paper_may_show_full_text(session, paper) is False
    finally:
        session.close()
    html = client.get("/lookup", params={"doi": "10.9/override-round-trip"}).text
    assert INTRO not in html
    assert FULL_TEXT_LICENSE_NOTE in html
