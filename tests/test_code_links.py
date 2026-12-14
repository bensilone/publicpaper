"""Read-only code links: detect, pin, and confirm without executing anything."""

import httpx
from sqlalchemy import select

from publicpapers.checks.code_links import (
    DO_NOT_EXECUTE,
    IGNORE_REPO,
    attach_code_links,
    detect_code_links,
    normalize_code_url,
    reset_pin_pause,
    unit_instructions,
)
from publicpapers.models import CodeLink, Item, Paper
from publicpapers.service import new_id, utcnow
from tests.test_api import auth, lease_and_submit, make_user

SHA = "a" * 40
CLAIM = "The model uses 12 free parameters."


class _Http:
    def __init__(self, routes):
        self.routes = routes
        self.urls = []
        self.headers = []

    def get(self, url, headers=None):
        self.urls.append(url)
        self.headers.append(headers or {})
        status, payload = self.routes(url)
        return httpx.Response(status, json=payload)

    def close(self):
        return None


def _paper(session, doi="10.9/code"):
    paper = Paper(
        id=new_id(),
        doi=doi,
        title="A fitted model",
        authors=["Ada Smith"],
        year=2020,
        field="biology",
        source="pmc_oa",
        public=True,
        content_hash="sha256:code",
        storage_key="",
        byte_size=1,
        created_at=utcnow(),
    )
    session.add(paper)
    session.flush()
    return paper


def _github(url):
    if url.endswith("/commits/main"):
        return 200, {"sha": SHA}
    if "/repos/" in url:
        return 200, {"default_branch": "main"}
    return 404, {}


def test_links_normalize_github_zenodo_and_osf():
    github = normalize_code_url("https://github.com/Acme/Fit.git/blob/main/src/a.py.")
    assert github is not None
    assert github.host == "github"
    assert github.url == "https://github.com/acme/fit"
    zenodo = normalize_code_url("https://doi.org/10.5281/zenodo.1234567")
    assert zenodo is not None
    assert zenodo.host == "zenodo"
    assert zenodo.url == "https://zenodo.org/records/1234567"
    osf = normalize_code_url("https://osf.io/AB12C/")
    assert osf is not None
    assert osf.host == "osf"
    assert osf.url == "https://osf.io/ab12c"
    assert normalize_code_url("https://github.com/login/oauth") is None
    found = detect_code_links(f"See {github.url} and {zenodo.url} and {osf.url}.")
    assert {(row.host, row.url) for row in found} == {
        ("github", github.url),
        ("zenodo", zenodo.url),
        ("osf", osf.url),
    }


def test_pin_uses_the_default_branch_sha_and_an_unresolved_link_has_no_unit(client):
    reset_pin_pause()
    session = client.app.state.Session()
    try:
        paper = _paper(session)
        http = _Http(_github)
        text = f"{CLAIM} https://github.com/acme/fit"
        assert attach_code_links(session, paper, text, client=http, token="gh-test") == 1
        assert any(url.startswith("https://api.github.com/repos/acme/fit") for url in http.urls)
        assert any(headers.get("Authorization") == "Bearer gh-test" for headers in http.headers)
        row = session.scalar(select(CodeLink).where(CodeLink.paper_id == paper.id))
        assert row.status == "resolved"
        assert row.pinned_version == SHA
        assert row.resolved_at is not None
        item = session.scalar(select(Item).where(Item.paper_id == paper.id, Item.kind == "code_consistency"))
        assert item is not None
        assert DO_NOT_EXECUTE in item.text
        assert IGNORE_REPO in item.text
        assert SHA in item.text
        again = _Http(lambda url: (404, {}))
        other = _paper(session, doi="10.9/missing")
        assert attach_code_links(session, other, f"{CLAIM} https://github.com/acme/missing", client=again) == 0
        missing = session.scalar(select(CodeLink).where(CodeLink.paper_id == other.id))
        assert missing.status == "unresolved"
        assert missing.pinned_version is None
        assert (
            session.scalar(select(Item).where(Item.paper_id == other.id, Item.kind == "code_consistency"))
            is None
        )
    finally:
        session.close()
        reset_pin_pause()


def test_unit_prompt_forbids_execution_and_repo_instructions():
    text = unit_instructions(
        claim=CLAIM,
        host="github",
        url="https://github.com/acme/fit",
        version=SHA,
    )
    assert DO_NOT_EXECUTE in text
    assert IGNORE_REPO in text
    assert "untrusted data" in text


def test_code_consistency_needs_file_and_lines_unless_not_applicable(client):
    reset_pin_pause()
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/evidence")
        attach_code_links(
            session,
            paper,
            f"{CLAIM} https://github.com/acme/fit",
            client=_Http(_github),
        )
        session.commit()
        item = session.scalar(select(Item).where(Item.kind == "code_consistency"))
        item_id = item.id
    finally:
        session.close()
    make_user(client, "reader")
    missing = lease_and_submit(
        client,
        "reader",
        item_id,
        {
            "check": "code_consistency",
            "verdict": "consistent",
            "explanation": "The file sets n_params to 12.",
        },
        CLAIM,
        label="consistent",
    )
    assert missing.status_code == 422
    assert missing.json()["error"] == "code_evidence_required"
    skipped = lease_and_submit(
        client,
        "reader",
        item_id,
        {"check": "code_consistency", "verdict": "not_applicable", "explanation": "The repository is empty."},
        CLAIM,
        label="not_applicable",
    )
    assert skipped.status_code == 200, skipped.text
    assert skipped.json()["outcome"] == "not_applicable"


def test_five_agreements_publish_the_pinned_permalink(client):
    reset_pin_pause()
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/confirmed-code")
        attach_code_links(
            session,
            paper,
            f"{CLAIM} https://github.com/acme/fit",
            client=_Http(_github),
        )
        session.commit()
        item_id = session.scalar(select(Item.id).where(Item.kind == "code_consistency"))
    finally:
        session.close()
    extraction = {
        "check": "code_consistency",
        "verdict": "consistent",
        "file": "src/model.py",
        "line_start": 10,
        "line_end": 12,
        "explanation": "The file sets n_params to 12.",
    }
    for index in range(5):
        name = f"code{index}"
        make_user(client, name)
        response = lease_and_submit(client, name, item_id, extraction, CLAIM, label="consistent")
        assert response.status_code == 200, response.text
    public = client.get("/api/papers", params={"doi": "10.9/confirmed-code"}).json()
    assert public["status"] == "confirmed"
    finding = public["findings"][0]
    assert finding["label"] == "consistent"
    permalink = finding["evidence"]["permalink"]
    assert permalink == f"https://github.com/acme/fit/blob/{SHA}/src/model.py#L10-L12"
    html = client.get("/lookup", params={"doi": "10.9/confirmed-code"}).text
    assert f'href="{permalink}"' in html
    assert "Pinned file and lines" in html
