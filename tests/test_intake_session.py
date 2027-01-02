"""Intake fetches outside a transaction, reuses corpus bytes, and keeps 503s."""

from datetime import datetime, timezone

import httpx
from sqlalchemy import select, text

from publicpapers.intake.fetch import INTAKE_HTTP_TIMEOUT
from publicpapers.models import CorpusPaper, Paper
from publicpapers.service import new_id
from tests.test_api import auth, make_user
from tests.test_jats import FIXTURE


def _ok_handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if "fullTextXML" in url:
        return httpx.Response(200, content=FIXTURE, headers={"content-type": "application/xml"})
    if "api.openalex.org" in url:
        return httpx.Response(
            200,
            json={"id": "https://openalex.org/W9", "cited_by_count": 3, "publication_year": 2019},
        )
    if "europepmc" in url and "search" in url:
        return httpx.Response(
            200,
            json={
                "resultList": {
                    "result": [{"pmcid": "PMC123", "isOpenAccess": "Y", "doi": "10.1234/example.paper"}]
                }
            },
        )
    return httpx.Response(404, json={})


def _install_http(client, handler):
    client.app.state.http.close()
    transport = httpx.MockTransport(handler)
    client.app.state.http = httpx.Client(transport=transport, timeout=INTAKE_HTTP_TIMEOUT)
    client.app.state.resolver.client = client.app.state.http


def test_intake_timeout_is_twenty_seconds():
    assert INTAKE_HTTP_TIMEOUT == 20.0
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["timeout"] = request.extensions.get("timeout")
        return httpx.Response(200, content=FIXTURE)

    from publicpapers.intake.fetch import fetch_pmc_xml

    http = httpx.Client(transport=httpx.MockTransport(handler), timeout=45.0)
    fetch_pmc_xml(http, "PMC123", contact="agents@publicpapers.io")
    timeout = seen["timeout"]
    assert timeout["read"] == 20.0 or timeout == 20.0


def test_intake_fetch_does_not_hold_a_transaction(client, monkeypatch):
    make_user(client, "intake-tx")
    held = []

    def wrapped(http, pmcid, contact):
        engine = client.app.state.engine
        if engine.dialect.name == "postgresql":
            with engine.connect() as conn:
                idle = conn.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE datname = current_database() "
                        "AND state = 'idle in transaction' "
                        "AND pid <> pg_backend_pid()"
                    )
                ).scalar()
            held.append(int(idle or 0))
        else:
            with engine.connect() as conn:
                held.append(bool(conn.connection.in_transaction))
        return FIXTURE

    monkeypatch.setattr("publicpapers.intake.fetch.fetch_pmc_xml", wrapped)
    monkeypatch.setattr(
        "publicpapers.intake.fetch.openalex_work",
        lambda *args, **kwargs: {"id": "https://openalex.org/W1"},
    )
    response = client.post("/api/intake", headers=auth("intake-tx"), json={"pmcid": "PMC123"})
    assert response.status_code == 200, response.text
    assert held, "fetch was not called"
    assert all(value in {0, False} for value in held)


def test_intake_reuses_corpus_xml_without_europe_pmc(client):
    make_user(client, "intake-corpus")
    settings = client.app.state.settings
    from publicpapers.corpus.materialize import corpus_storage

    store = corpus_storage(settings)
    key = "corpus/xml/PMC123.xml"
    store.put_bytes(key, FIXTURE, "application/xml")
    session = client.app.state.Session()
    try:
        now = datetime.now(timezone.utc)
        session.add(
            CorpusPaper(
                id=new_id(),
                pmcid="PMC123",
                doi="10.1234/example.paper",
                title="Example study of integer scores",
                year=2019,
                field="medicine",
                redistributable=True,
                source="europepmc",
                source_url="https://europepmc.org/article/PMC/123",
                xml_key=key,
                status="indexed",
                sample_key=1,
                era="newer",
                openalex_id="https://openalex.org/Wstored",
                cited_by_count=11,
                topic_field="Medicine",
                topic_field_id="27",
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
    finally:
        session.close()

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(500, json={})

    _install_http(client, handler)
    response = client.post("/api/intake", headers=auth("intake-corpus"), json={"pmcid": "PMC123"})
    assert response.status_code == 200, response.text
    assert response.json()["pmcid"] == "PMC123"
    assert calls == []
    session = client.app.state.Session()
    try:
        paper = session.scalar(select(Paper).where(Paper.pmcid == "PMC123"))
        assert paper is not None
        assert paper.openalex_id == "https://openalex.org/Wstored"
        assert paper.cited_by_count == 11
    finally:
        session.close()


def test_intake_upstream_failure_stays_503(client):
    make_user(client, "intake-down")

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    _install_http(client, handler)
    response = client.post("/api/intake", headers=auth("intake-down"), json={"pmcid": "PMC123"})
    assert response.status_code == 503
    assert response.json()["error"] == "upstream_unavailable"


def test_second_intake_returns_the_stored_paper(client):
    make_user(client, "intake-twice")
    _install_http(client, _ok_handler)
    first = client.post("/api/intake", headers=auth("intake-twice"), json={"pmcid": "PMC123"})
    assert first.status_code == 200, first.text
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return _ok_handler(request)

    _install_http(client, handler)
    second = client.post("/api/intake", headers=auth("intake-twice"), json={"pmcid": "PMC123"})
    assert second.status_code == 200, second.text
    assert second.json()["paper_id"] == first.json()["paper_id"]
    assert calls == []
