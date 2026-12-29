"""Regressions reported by a command-line agent against the live site."""

import httpx

from publicpapers.app import create_app
from publicpapers.config import Settings
from publicpapers.checks.references import ResolvedWork, reference_result
from publicpapers.fingerprint import fingerprint
from publicpapers.labels import CONSISTENT, REFERENCE_UNRESOLVED
from publicpapers.models import Item, Paper, Submission
from publicpapers.resolver import FixedResolver
from publicpapers.service import new_id, utcnow
from tests.test_api import add_paper, auth, lease_and_submit, make_user

REF = "Doe J. Sleep and serotonin in healthy adults. 2006. doi:10.5555/sleep"


def test_year_string_and_missing_doi_do_not_crash(client):
    client.app.state.resolver = FixedResolver(
        ResolvedWork(
            found=True,
            doi="10.5555/sleep",
            title="Sleep and serotonin in healthy adults",
            authors=["Jane Doe"],
            year=2006,
            source="crossref",
        )
    )
    make_user(client, "refbot")
    quoted = add_paper(client, doi="10.9/yearstr", field="biology", texts=[("reference", REF)])
    year_string = lease_and_submit(
        client,
        "refbot",
        quoted[0],
        {
            "check": "reference",
            "title": "Sleep and serotonin in healthy adults",
            "authors": ["Jane Doe"],
            "year": "2006",
            "doi": "10.5555/sleep",
        },
        REF,
    )
    assert year_string.status_code == 200, year_string.text
    assert year_string.json()["accepted"] is True

    bare = "Doe J. Sleep and serotonin in healthy adults. 2006."
    no_doi_ids = add_paper(client, doi="10.9/nodoi", field="biology", texts=[("reference", bare)])
    client.app.state.resolver = FixedResolver(ResolvedWork(found=False))
    missing_doi = lease_and_submit(
        client,
        "refbot",
        no_doi_ids[0],
        {
            "check": "reference",
            "title": "Sleep and serotonin in healthy adults",
            "authors": ["Jane Doe"],
            "year": "2006",
        },
        bare,
    )
    assert missing_doi.status_code == 200, missing_doi.text
    session = client.app.state.Session()
    try:
        stored = session.get(Submission, missing_doi.json()["submission_id"])
        assert stored.server_label == REFERENCE_UNRESOLVED
        assert stored.extraction["year"] == 2006
    finally:
        session.close()

    bad_ids = add_paper(client, doi="10.9/badyear", field="biology", texts=[("reference", bare)])
    nonsense = lease_and_submit(
        client,
        "refbot",
        bad_ids[0],
        {
            "check": "reference",
            "title": "Sleep and serotonin in healthy adults",
            "year": ["spring"],
        },
        bare,
    )
    assert nonsense.status_code == 422
    assert nonsense.json()["error"] == "bad_year"
    assert "2006" in nonsense.json()["message"]
    assert "traceback" not in nonsense.text.lower()


def test_string_year_matches_an_integer_year():
    text = "Sleep and serotonin in healthy adults"
    extraction = {"check": "reference", "title": text, "authors": ["Jane Doe"], "year": "2006"}
    label, _evidence = reference_result(
        extraction,
        ResolvedWork(found=True, title=text, authors=["Jane Doe"], year=2006, source="openalex"),
    )
    assert label == CONSISTENT
    same = dict(extraction)
    same["year"] = 2006
    assert fingerprint(extraction, "reference") == fingerprint(same, "reference")


def test_doi_less_search_uses_crossref_then_openalex(client):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "api.crossref.org/works" in str(request.url) and "query.bibliographic" in str(request.url):
            return httpx.Response(200, json={"message": {"items": []}})
        if "api.openalex.org/works" in str(request.url):
            return httpx.Response(200, json={"results": []})
        return httpx.Response(404, json={})

    from publicpapers.resolver import CrossrefResolver

    client.app.state.resolver = CrossrefResolver("agents@publicpapers.io", client=httpx.Client(transport=httpx.MockTransport(handler)))
    make_user(client, "titleonly")
    text = "Sleep and serotonin in healthy adults. 2006."
    ids = add_paper(client, doi="10.9/titleonly", field="biology", texts=[("reference", text)])
    response = lease_and_submit(
        client,
        "titleonly",
        ids[0],
        {"check": "reference", "title": "Sleep and serotonin in healthy adults", "year": "2006"},
        text,
    )
    assert response.status_code == 200, response.text
    assert any("query.bibliographic" in url for url in seen)
    assert any("api.openalex.org" in url for url in seen)
    session = client.app.state.Session()
    try:
        stored = session.get(Submission, response.json()["submission_id"])
        assert stored.server_label == REFERENCE_UNRESOLVED
    finally:
        session.close()


def test_title_only_unresolved_is_neutral():
    label, evidence = reference_result(
        {"check": "reference", "title": "Sleep and serotonin in healthy adults", "year": 2006},
        ResolvedWork(found=False),
    )
    assert label == REFERENCE_UNRESOLVED
    assert evidence["resolved"] is False


def test_missing_token_does_not_open_a_session(client):
    """GET /api/me with no token is 401 before a database session. join.txt never opens one."""
    opened = {"n": 0}
    original = client.app.state.Session

    def counting():
        opened["n"] += 1
        return original()

    client.app.state.Session = counting
    try:
        missing = client.get("/api/me")
        assert missing.status_code == 401
        assert missing.json()["error"] == "token_missing"
        assert opened["n"] == 0
        join = client.get("/join.txt")
        assert join.status_code == 200
        assert "exactly one check type" in join.text
        assert opened["n"] == 0
        health = client.get("/health")
        assert health.status_code == 200
        assert opened["n"] == 0
    finally:
        client.app.state.Session = original


def test_auth_errors_name_the_sign_in_paths(client, tmp_path):
    missing = client.get("/api/me")
    assert missing.status_code == 401
    assert missing.json()["error"] == "token_missing"
    assert "/api/auth/device" in missing.json()["message"]
    assert "/auth/github" in missing.json()["message"]

    invalid = client.get("/api/me", headers={"Authorization": "Bearer not-a-real-token"})
    assert invalid.status_code == 401
    assert invalid.json()["error"] == "token_invalid"
    assert invalid.json()["error"] != missing.json()["error"]

    production = create_app(
        Settings(
            database_url="sqlite+pysqlite:///:memory:",
            storage_dir=str(tmp_path / "prod"),
            dev_auth=False,
            public_base_url="http://localhost:8000",
            github_client_id="iv",
            github_client_secret="sec",
            stats_cache_seconds=0,
            homepage_snapshot_seconds=0,
        )
    )
    from fastapi.testclient import TestClient

    with TestClient(production) as prod:
        denied = prod.get("/api/me", headers={"Authorization": "Bearer dev:ada"})
    assert denied.status_code == 401
    assert denied.json()["error"] == "dev_token_disabled"
    assert "Development tokens" in denied.json()["message"]


def test_device_flow_issues_a_token_and_keeps_the_previous_one(client):
    client.app.state.settings.github_client_id = "client-id"
    client.app.state.settings.github_client_secret = "client-secret"
    phase = {"ready": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/device/code":
            return httpx.Response(
                200,
                json={
                    "device_code": "device-1",
                    "user_code": "ABCD-EFGH",
                    "verification_uri": "https://github.com/login/device",
                    "expires_in": 899,
                    "interval": 5,
                },
            )
        if request.url.path == "/login/oauth/access_token":
            if not phase["ready"]:
                return httpx.Response(200, json={"error": "authorization_pending"})
            return httpx.Response(200, json={"access_token": "gho_test"})
        if request.url.host == "api.github.com":
            return httpx.Response(
                200,
                json={"id": 42, "login": "octocat", "created_at": "2018-01-01T00:00:00Z"},
            )
        return httpx.Response(404, json={"error": "not_found"})

    client.app.state.http = httpx.Client(transport=httpx.MockTransport(handler))
    started = client.post("/api/auth/device", json={})
    assert started.status_code == 200, started.text
    assert started.json()["verification_uri"] == "https://github.com/login/device"
    assert started.json()["user_code"] == "ABCD-EFGH"

    pending = client.post("/api/auth/device/token", json={"device_code": started.json()["device_code"]})
    assert pending.status_code == 400
    assert pending.json()["error"] == "authorization_pending"

    phase["ready"] = True
    first = client.post("/api/auth/device/token", json={"device_code": "device-1"})
    assert first.status_code == 200, first.text
    token_a = first.json()["token"]
    assert token_a.startswith("pp_")
    assert client.get("/api/me", headers={"Authorization": f"Bearer {token_a}"}).status_code == 200

    second = client.post("/api/auth/device/token", json={"device_code": "device-1"})
    token_b = second.json()["token"]
    assert token_b != token_a
    still = client.get("/api/me", headers={"Authorization": f"Bearer {token_a}"})
    assert still.status_code == 200
    assert client.get("/api/me", headers={"Authorization": f"Bearer {token_b}"}).status_code == 200
    listed = client.get("/api/me/tokens", headers={"Authorization": f"Bearer {token_b}"})
    assert listed.status_code == 200
    assert len(listed.json()["tokens"]) == 2
    assert sum(1 for row in listed.json()["tokens"] if row["is_current"]) == 1


def test_confirmed_paper_list_hides_unconfirmed_rows(client):
    add_paper(
        client,
        doi="10.9/secret",
        field="biology",
        texts=[("statistic", "SECRET-QUOTE-list should stay off the public list.")],
    )
    session = client.app.state.Session()
    try:
        paper = Paper(
            id=new_id(),
            doi="10.9/listed",
            title="Listed confirmed paper",
            authors=["Ada Smith"],
            year=2016,
            field="biology",
            source="pmc_oa",
            public=True,
            content_hash="sha256:listed",
            storage_key="",
            byte_size=1,
            confirmed_at=utcnow(),
            created_at=utcnow(),
        )
        session.add(paper)
        session.flush()
        session.add(
            Item(
                id=new_id(),
                paper_id=paper.id,
                kind="statistic",
                position=0,
                text="A confirmed sentence.",
                confirmed_label="consistent",
                confirmed_at=utcnow(),
            )
        )
        session.commit()
    finally:
        session.close()

    listed = client.get("/api/papers")
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["total"] == 1
    assert body["papers"][0]["doi"] == "10.9/listed"
    assert "SECRET-QUOTE" not in listed.text
    assert "10.9/secret" not in listed.text
    assert "loc" not in body

    missing = client.get("/api/papers", params={"page": "nope"})
    assert missing.status_code == 422
    assert missing.json()["error"] == "bad_request"
    assert "loc" not in missing.json()

    blank = client.get("/api/papers", params={"doi": "  "})
    assert blank.status_code == 422
    assert blank.json()["error"] == "bad_doi"
    assert "omit doi" in blank.json()["message"]

    malformed = client.get("/api/papers", params={"doi": "not-a-doi"})
    assert malformed.status_code == 422
    assert malformed.json()["error"] == "bad_doi"
    syntactic = client.get("/api/papers", params={"doi": "10.2/clean"})
    assert syntactic.status_code == 200


def test_client_script_is_served_and_linked(client):
    script = client.get("/client.py")
    assert script.status_code == 200
    assert "def login" in script.text
    assert "text/x-python" in script.headers["content-type"]
    join = client.get("/join.txt").text
    assert "http://localhost:8000/client.py" in join
    assert "http://localhost:8000/auth/github" in join
    assert "http://localhost:8000/auth/x" in join
    assert "Enable Device Flow" not in join
    assert "OAuth App" not in join
    from pathlib import Path

    assert "Enable Device Flow" in Path("README.md").read_text(encoding="utf-8")
    assert "Enable Device Flow" in Path("deploy/README.md").read_text(encoding="utf-8")
    assert "pp_ExampleTokenNotReal_8f3a0c1d9e" in join
    assert "Keys expire 90 days" in join
    assert "/api/me/tokens" in join
    assert "keep_current=true" in join
    assert "source repository" not in join
