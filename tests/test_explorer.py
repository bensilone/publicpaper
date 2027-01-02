"""Findings explorer: rates, filters, enrichment, and shareable URLs."""

from datetime import timedelta

import httpx

from publicpapers.corpus.http import PoliteClient
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.explorer.enrich import enrich_explorer
from publicpapers.explorer.extract import extract_jats_funding, extract_openalex
from publicpapers.explorer.ids import normalize_grant_id
from publicpapers.explorer.queryparse import parse_query
from publicpapers.explorer.stats import wilson_interval
from publicpapers.explorer.store import apply_openalex, catch_up_confirmed, upsert_confirmed_paper
from publicpapers.explorer.summaries import rebuild_summaries
from publicpapers.models import ExplorerGrant, ExplorerWork, Item, Paper
from publicpapers.service import new_id, utcnow
from tests.test_api import add_paper


def _paper(session, *, doi, title, year=2018, confirmed=True):
    paper = Paper(
        id=new_id(),
        doi=doi,
        title=title,
        authors=["Ada Smith"],
        year=year,
        field="medicine",
        source="pmc_oa",
        public=True,
        license="CC BY",
        abstract_text=title,
        content_hash="sha256:explorer",
        storage_key="",
        byte_size=1,
        confirmed_at=utcnow() - timedelta(hours=1) if confirmed else None,
        created_at=utcnow() - timedelta(days=2),
    )
    session.add(paper)
    session.flush()
    return paper


def _item(session, paper, label):
    item = Item(
        id=new_id(),
        paper_id=paper.id,
        kind="statistic",
        text="The printed mean is 4.50.",
        confirmed_label=label,
        confirmed_at=utcnow() - timedelta(minutes=30),
        confirmed_quote="The printed mean is 4.50.",
        confirmed_evidence={"check": "grim"},
        supporter_count=4,
    )
    session.add(item)
    session.flush()
    return item


def test_wilson_interval_and_grant_normalization():
    low, high = wilson_interval(5, 20)
    assert 0 < low < 0.25 < high < 1
    assert normalize_grant_id("R01 CA123456", funder_name="NIH") == "R01CA123456"
    tree = parse_query('title:"malaria" -funder:"X" country:NG,KE year:2015..2020')
    assert tree is not None
    assert tree.op == "and"


def test_openalex_and_jats_extract_funders_and_grants():
    extracted = extract_openalex(
        {
            "id": "https://openalex.org/W1",
            "display_name": "Malaria trial",
            "publication_year": 2018,
            "authorships": [
                {
                    "author": {"id": "https://openalex.org/A1", "display_name": "Ada"},
                    "countries": ["NG"],
                    "institutions": [
                        {
                            "id": "https://openalex.org/I1",
                            "display_name": "Lagos University",
                            "country_code": "NG",
                            "ror": "https://ror.org/00",
                        }
                    ],
                }
            ],
            "funders": [{"id": "https://openalex.org/F1", "display_name": "NIH", "ror": ""}],
            "awards": [
                {
                    "funder_award_id": "R01CA123456",
                    "funder_id": "https://openalex.org/F1",
                    "funder_display_name": "NIH",
                }
            ],
            "primary_topic": {
                "id": "https://openalex.org/T1",
                "display_name": "Malaria",
                "field": {"id": "https://openalex.org/fields/27", "display_name": "Medicine"},
                "subfield": {"id": "https://openalex.org/subfields/1", "display_name": "Infectious Diseases"},
            },
            "primary_location": {
                "license": "cc-by",
                "source": {
                    "id": "https://openalex.org/S1",
                    "display_name": "Malaria Journal",
                    "host_organization_name": "BMC",
                    "issn_l": "1475-2875",
                },
            },
            "open_access": {"is_oa": True, "oa_status": "gold"},
        }
    )
    assert extracted["countries"] == ["NG"]
    assert extracted["grants"][0]["raw"] == "R01CA123456"
    jats = extract_jats_funding(
        b"""<article><funding-group><award-group>
        <funding-source>Wellcome</funding-source><award-id>WT123</award-id>
        </award-group></funding-group></article>"""
    )
    assert jats["grants"][0]["raw"] == "WT123"


def test_explorer_page_rates_filters_and_advanced_query(client):
    session = client.app.state.Session()
    try:
        flagged = _paper(session, doi="10.9/explorer-a", title="Malaria outcomes in Lagos")
        clean = _paper(session, doi="10.9/explorer-b", title="Sleep study", year=2016)
        _item(session, flagged, "statistically_impossible")
        _item(session, flagged, "consistent")
        _item(session, clean, "consistent")
        session.commit()
        catch_up_confirmed(session, limit=20)
        work = session.query(ExplorerWork).filter_by(doi="10.9/explorer-a").one()
        apply_openalex(
            session,
            work,
            extract_openalex(
                {
                    "id": "https://openalex.org/W9",
                    "display_name": flagged.title,
                    "publication_year": 2018,
                    "authorships": [
                        {
                            "author": {"id": "https://openalex.org/A9", "display_name": "Ada"},
                            "countries": ["NG"],
                            "institutions": [
                                {
                                    "id": "https://openalex.org/I9",
                                    "display_name": "Lagos University",
                                    "country_code": "NG",
                                }
                            ],
                        }
                    ],
                    "funders": [{"id": "https://openalex.org/F9", "display_name": "NIH"}],
                    "awards": [
                        {
                            "funder_award_id": "R01CA123456",
                            "funder_id": "https://openalex.org/F9",
                            "funder_display_name": "NIH",
                        }
                    ],
                    "primary_topic": {"id": "https://openalex.org/T9", "display_name": "Malaria"},
                    "primary_location": {
                        "license": "cc-by",
                        "source": {"id": "https://openalex.org/S9", "display_name": "Malaria Journal"},
                    },
                    "open_access": {"is_oa": True, "oa_status": "gold"},
                }
            ),
        )
        rebuild_summaries(session)
        session.commit()
    finally:
        session.close()

    page = client.get("/findings")
    assert page.status_code == 200
    text = page.text
    assert "Share of confirmed papers with a substantive flag" in text
    assert "style=" not in text
    assert "explorer-bar-fill" in text
    assert "not a random sample" in text
    assert "Malaria outcomes in Lagos" in text
    assert "Sleep study" in text
    assert "fraud" not in text.casefold()
    assert "prize" not in text.casefold()
    assert "ethnicity" not in text.casefold()
    assert 'href="/lookup?doi=10.9/explorer-a"' in text

    filtered = client.get("/findings", params={"q": "malaria", "dimension": "country"})
    assert filtered.status_code == 200
    assert "Malaria outcomes in Lagos" in filtered.text
    assert "Sleep study" not in filtered.text
    assert "q=malaria" in filtered.text

    advanced = client.get(
        "/findings",
        params={"aq": 'title:"malaria" country:NG year:2015..2020', "dimension": "funder"},
    )
    assert advanced.status_code == 200
    assert "Malaria outcomes in Lagos" in advanced.text
    assert "Sleep study" not in advanced.text

    excluded = client.get("/findings", params={"aq": '-funder:"NIH"'})
    assert "Malaria outcomes in Lagos" not in excluded.text
    assert "Sleep study" in excluded.text

    api = client.get("/api/findings/explore", params={"dimension": "year", "measure": "share_substantive"})
    assert api.status_code == 200
    again = client.get("/api/findings/explore", params={"dimension": "year", "measure": "share_substantive"})
    assert again.status_code == 200
    payload = api.json()
    assert payload["min_n"] == 20
    assert payload["state"]["measure"] == "share_substantive"
    assert "groups" in payload
    hidden = [row for row in payload["groups"] if row["n"] < 20]
    assert all(row["suppressed"] for row in hidden)

    items = client.get("/findings/items")
    assert items.status_code == 200
    assert "Finding items" in items.text


def test_enrich_explorer_is_resumable_and_hides_the_key(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENALEX_API_KEY", "secret-explorer-key")
    engine = make_engine("sqlite+pysqlite:///" + str(tmp_path / "explorer.db"))
    init_db(engine)
    factory = make_session_factory(engine)
    session = factory()
    paper = _paper(session, doi="10.9/enrich-explorer", title="Grant paper")
    _item(session, paper, "consistent")
    session.commit()

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        assert "secret-explorer-key" not in str(request.url) or request.url.params.get("api_key") == "secret-explorer-key"
        if request.url.host == "api.crossref.org":
            return httpx.Response(
                200,
                json={"message": {"funder": [{"name": "NIH", "award": ["R01CA123456"]}]}},
            )
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": "https://openalex.org/W2",
                        "doi": "https://doi.org/10.9/enrich-explorer",
                        "display_name": "Grant paper",
                        "publication_year": 2019,
                        "authorships": [],
                        "funders": [],
                        "awards": [],
                        "topics": [],
                        "primary_location": {"source": {"display_name": "Journal"}},
                        "open_access": {"is_oa": True, "oa_status": "gold"},
                    }
                ]
            },
        )

    http = PoliteClient(
        "agents@publicpapers.io",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        pace=False,
    )
    first = enrich_explorer(session, http, budget=4, contact="agents@publicpapers.io")
    assert first["enriched"] >= 1
    work = session.query(ExplorerWork).filter_by(doi="10.9/enrich-explorer").one()
    assert work.enrich_pending is False
    grants = session.query(ExplorerGrant).all()
    assert any(row.grant_key == "R01CA123456" for row in grants)
    second = enrich_explorer(session, http, budget=4, contact="agents@publicpapers.io")
    assert second["enriched"] == 0
    session.close()
    engine.dispose()
