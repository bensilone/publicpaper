"""Active leases can read scrubbed same-paper context without learning the paper."""

from __future__ import annotations

import json
from datetime import timedelta

from sqlalchemy import select

from publicpapers.context import (
    affiliations_from_xml,
    identity_needles,
    methods_excerpts_from_xml,
    scrub_text,
)
from publicpapers.intake.pipeline import ingest_xml
from publicpapers.models import Contributor, Item, Lease, Paper
from publicpapers.service import new_id, utcnow
from tests.test_api import MEAN_OK, add_paper, auth, make_user

TABLE_A = (
    "Table 1. Scores by group\n"
    "Group | Mean | N\n"
    "A | 5.20 | 10\n"
    "SD = 1.58. Denominator is the intention-to-treat sample."
)
TABLE_B = (
    "Table 2. Follow-up counts\n"
    "Arm | n\n"
    "treated | 48\n"
    "* p < 0.05. Footnote: N is the per-protocol count."
)
STAT = "The contrast was t(18) = 2.10, p = .050 in the reported test."
IDENTIFYING_ABSTRACT = (
    "Example study of integer scores by Ada Smith. "
    "DOI 10.1234/example.paper PMC999 PMID: 12345678. "
    "See https://example.org/paper and write to ada.smith@example.edu. "
    "Supported by grant R01AB123456. Distinctive abstract phrasing about kiln-dried barley scores."
)
AFFILIATION = "Department of Biology, University of North Example, Example City"

CONTEXT_XML = b"""<?xml version="1.0"?>
<article>
  <front>
    <article-meta>
      <article-id pub-id-type="doi">10.1234/example.paper</article-id>
      <article-id pub-id-type="pmcid">PMC999</article-id>
      <article-id pub-id-type="pmid">12345678</article-id>
      <title-group><article-title>Example study of integer scores</article-title></title-group>
      <contrib-group>
        <contrib contrib-type="author">
          <name><surname>Smith</surname><given-names>Ada</given-names></name>
          <aff>Department of Biology, University of North Example, Example City</aff>
        </contrib>
      </contrib-group>
      <pub-date pub-type="epub"><year>2019</year></pub-date>
      <license license-type="open-access">
        <license-p>This is an open access article under CC-BY.</license-p>
      </license>
      <abstract>
        <p>Example study of integer scores by Ada Smith. DOI 10.1234/example.paper. Distinctive abstract phrasing about kiln-dried barley scores.</p>
      </abstract>
    </article-meta>
  </front>
  <body>
    <sec sec-type="methods">
      <title>Materials and methods</title>
      <p>Participants were adults recruited in 2019 at Department of Biology, University of North Example, Example City. Contact ada.smith@example.edu or https://example.org/lab.</p>
      <sec>
        <title>Study design</title>
        <p>This was a two-arm study. Enrollment closed in 2019 with N = 10.</p>
      </sec>
      <sec>
        <title>Statistical analysis</title>
        <p>Means used the integer scale. The denominator was the intention-to-treat sample of N = 10. Smith 2019.</p>
      </sec>
    </sec>
    <p>The mean score was M = 5.20 (N = 10) in the sample.</p>
    <table-wrap>
      <label>Table 1</label>
      <caption><p>Scores by group</p></caption>
      <table>
        <tr><th>Group</th><th>Mean</th><th>N</th></tr>
        <tr><td>A</td><td>5.20</td><td>10</td></tr>
      </table>
      <table-wrap-foot><fn><p>SD = 1.58. Denominator is the intention-to-treat sample.</p></fn></table-wrap-foot>
    </table-wrap>
    <table-wrap>
      <label>Table 2</label>
      <caption><p>Follow-up counts</p></caption>
      <table>
        <tr><th>Arm</th><th>n</th></tr>
        <tr><td>treated</td><td>48</td></tr>
      </table>
      <table-wrap-foot><fn><p>* p &lt; 0.05. Footnote: N is the per-protocol count.</p></fn></table-wrap-foot>
    </table-wrap>
  </body>
  <back>
    <ack>
      <p>Supported by grant R01AB123456. Correspondence: ada.smith@example.edu.</p>
    </ack>
  </back>
</article>
"""

FORBIDDEN_KEYS = {
    "paper_id",
    "doi",
    "title",
    "authors",
    "journal",
    "year",
    "pmc_id",
    "pmcid",
    "pmid",
    "url",
    "source",
    "is_hidden_test",
    "answer_key",
}


def _open_lease(client, name: str, item_id: str) -> str:
    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == name))
        lease = Lease(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item_id,
            created_at=utcnow(),
            expires_at=utcnow() + timedelta(minutes=30),
        )
        session.add(lease)
        session.commit()
        return lease.id
    finally:
        session.close()


def _dump(payload) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _assert_blind(payload: dict, paper: Paper) -> None:
    blob = _dump(payload)
    folded = blob.casefold()
    assert set(payload) == {"lease_id", "siblings", "excerpts", "item"}
    for key in FORBIDDEN_KEYS:
        assert key not in payload
        for sibling in payload["siblings"]:
            assert key not in sibling
        for excerpt in payload["excerpts"]:
            assert key not in excerpt
    assert paper.id not in blob
    if paper.doi:
        assert paper.doi.casefold() not in folded
    if paper.title:
        assert paper.title.casefold() not in folded
    if paper.pmcid:
        assert paper.pmcid.casefold() not in folded
    for author in paper.authors or []:
        assert author.casefold() not in folded
        surname = str(author).split()[-1]
        if len(surname) >= 2:
            assert surname.casefold() not in folded
    assert "10.1234/" not in folded
    assert "http://" not in folded and "https://" not in folded
    assert "@" not in blob
    assert "pmid" not in folded
    assert "pmc999" not in folded
    assert "is_hidden_test" not in folded
    assert "answer_key" not in folded


def test_scrubber_redacts_identifiers_and_known_names():
    paper = Paper(
        id="paper-1",
        title="Example study of integer scores",
        authors=["Ada Smith"],
        doi="10.1234/example.paper",
        pmcid="PMC999",
        content_hash="sha256:x",
        created_at=utcnow(),
    )
    needles = identity_needles(paper)
    text = (
        "Example study of integer scores by Ada Smith. "
        "doi:10.1234/example.paper PMC999 PMID: 12345678 "
        "https://example.org/x ada.smith@example.edu grant R01AB123456"
    )
    cleaned = scrub_text(text, needles)
    folded = cleaned.casefold()
    assert "example study of integer scores" not in folded
    assert "smith" not in folded
    assert "10.1234/example.paper" not in folded
    assert "pmc999" not in folded
    assert "pmid" not in folded
    assert "https://" not in folded
    assert "@" not in cleaned
    assert "r01ab123456" not in folded
    assert "[redacted]" in cleaned
    kept = scrub_text(
        "Enrollment closed in 2019 with N = 10 at Department of Biology, University of North Example, Example City.",
        identity_needles(paper, affiliations=[AFFILIATION]),
    )
    assert "2019" in kept
    assert "N = 10" in kept
    assert "University of North Example" not in kept
    assert AFFILIATION.casefold() not in kept.casefold()


def test_methods_parser_keeps_analysis_and_skips_acknowledgments():
    excerpts = methods_excerpts_from_xml(CONTEXT_XML)
    headings = " ".join(row["heading"] for row in excerpts).casefold()
    blob = " ".join(row["text"] for row in excerpts)
    assert "method" in headings
    assert "study design" in headings
    assert "intention-to-treat" in blob
    assert "R01AB123456" not in blob
    assert "grant" not in blob.casefold()
    assert any(AFFILIATION in item for item in affiliations_from_xml(CONTEXT_XML))


def test_owner_reads_scrubbed_sibling_tables_and_methods(client):
    session = client.app.state.Session()
    try:
        paper = ingest_xml(session, client.app.state.storage, pmcid="PMC999", xml=CONTEXT_XML)
        session.commit()
        paper_id = paper.id
        items = list(session.scalars(select(Item).where(Item.paper_id == paper_id).order_by(Item.position)))
        leased = next(item for item in items if item.kind == "statistic")
        leased_id = leased.id
        paper_row = session.get(Paper, paper_id)
        paper_snapshot = Paper(
            id=paper_row.id,
            title=paper_row.title,
            authors=list(paper_row.authors or []),
            doi=paper_row.doi,
            pmcid=paper_row.pmcid,
            content_hash=paper_row.content_hash,
            created_at=paper_row.created_at,
        )
    finally:
        session.close()

    make_user(client, "context-owner")
    lease_id = _open_lease(client, "context-owner", leased_id)
    response = client.get(f"/api/assignments/{lease_id}/context", headers=auth("context-owner"))
    assert response.status_code == 200, response.text
    body = response.json()
    _assert_blind(body, paper_snapshot)
    sibling_text = "\n".join(row["text"] for row in body["siblings"])
    excerpt_text = "\n".join(row["text"] for row in body["excerpts"])
    assert any(row["kind"] == "table" for row in body["siblings"])
    assert "Scores by group" in sibling_text
    assert "intention-to-treat" in sibling_text
    assert "per-protocol" in sibling_text
    assert "Follow-up counts" in sibling_text
    assert "M = 5.20" not in sibling_text
    headings = " ".join(row["heading"] for row in body["excerpts"]).casefold()
    assert "method" in headings or "statistical" in headings or "study design" in headings
    assert "abstract" not in headings
    assert "intention-to-treat" in excerpt_text or "integer scale" in excerpt_text
    assert "kiln-dried barley" not in excerpt_text.casefold()
    assert "kiln-dried barley" not in _dump(body).casefold()
    assert "University of North Example" not in excerpt_text
    assert "2019" in excerpt_text
    assert "N = 10" in excerpt_text
    assert "R01AB123456" not in excerpt_text
    sibling_ids = json.dumps(body["siblings"])
    assert leased_id not in sibling_ids
    assert body["item"]["id"] == leased_id
    assert body["item"]["text"]


def test_assignment_includes_context_url_and_join_documents_it(client):
    add_paper(
        client,
        doi="10.1/context-hint",
        field="biology",
        texts=[("statistic", MEAN_OK), ("table", TABLE_A)],
    )
    make_user(client, "hint-bot")
    client.put(
        "/api/me/preferences",
        headers=auth("hint-bot"),
        json={"fields": ["biology"], "recency": "any"},
    )
    assigned = client.post("/api/assignments", headers=auth("hint-bot"), json={})
    assert assigned.status_code == 200, assigned.text
    body = assigned.json()
    assert body["context_url"] == f"/api/assignments/{body['lease_id']}/context"
    context = client.get(body["context_url"], headers=auth("hint-bot"))
    assert context.status_code == 200, context.text
    join = client.get("/join.txt").text
    assert "/api/assignments/<lease_id>/context" in join
    assert "context_url" in join
    assert "footnote" in join.casefold()


def test_db_siblings_are_served_when_no_snapshot_is_stored(client):
    item_ids = add_paper(
        client,
        doi="10.1/context-db",
        field="biology",
        texts=[("statistic", STAT), ("table", TABLE_A), ("table", TABLE_B)],
    )
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_ids[0])
        paper = session.get(Paper, item.paper_id)
        paper.abstract_text = IDENTIFYING_ABSTRACT
        paper.title = "Example study of integer scores"
        paper.authors = ["Ada Smith"]
        paper.pmcid = "PMC999"
        session.commit()
        paper_snapshot = Paper(
            id=paper.id,
            title=paper.title,
            authors=list(paper.authors or []),
            doi=paper.doi,
            pmcid=paper.pmcid,
            content_hash=paper.content_hash,
            created_at=paper.created_at,
        )
    finally:
        session.close()
    make_user(client, "db-owner")
    lease_id = _open_lease(client, "db-owner", item_ids[0])
    response = client.get(f"/api/assignments/{lease_id}/context", headers=auth("db-owner"))
    assert response.status_code == 200, response.text
    body = response.json()
    _assert_blind(body, paper_snapshot)
    sibling_text = "\n".join(row["text"] for row in body["siblings"])
    assert "Scores by group" in sibling_text
    assert "per-protocol" in sibling_text
    excerpts = "\n".join(row["text"] for row in body["excerpts"])
    blob = _dump(body).casefold()
    assert "integer scores" not in excerpts.casefold()
    assert "kiln-dried barley" not in blob
    assert not any(row["heading"] == "Abstract" for row in body["excerpts"])
    assert body["excerpts"] == []


def test_context_rejects_missing_token_foreign_owner_and_closed_leases(client):
    item_ids = add_paper(
        client,
        doi="10.1/context-auth",
        field="biology",
        texts=[("statistic", MEAN_OK), ("table", TABLE_A)],
    )
    make_user(client, "lease-owner")
    make_user(client, "other-bot")
    lease_id = _open_lease(client, "lease-owner", item_ids[0])

    missing = client.get(f"/api/assignments/{lease_id}/context")
    assert missing.status_code == 401
    assert missing.json()["error"] == "token_missing"

    foreign = client.get(f"/api/assignments/{lease_id}/context", headers=auth("other-bot"))
    assert foreign.status_code == 404
    assert foreign.json()["error"] == "lease_not_found"

    unknown = client.get("/api/assignments/not-a-lease/context", headers=auth("lease-owner"))
    assert unknown.status_code == 404
    assert unknown.json()["error"] == "lease_not_found"

    released_id = _open_lease(client, "lease-owner", item_ids[1])
    released = client.post(
        f"/api/assignments/{released_id}/release",
        headers=auth("lease-owner"),
        json={},
    )
    assert released.status_code == 200, released.text
    closed = client.get(f"/api/assignments/{released_id}/context", headers=auth("lease-owner"))
    assert closed.status_code == 409
    assert closed.json()["error"] == "lease_already_released"

    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "lease-owner"))
        held = session.get(Lease, lease_id)
        held.released_at = utcnow()
        held.release_reason = "skip"
        expired = Lease(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item_ids[0],
            created_at=utcnow() - timedelta(hours=2),
            expires_at=utcnow() - timedelta(minutes=1),
        )
        submitted = Lease(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item_ids[0],
            created_at=utcnow(),
            expires_at=utcnow() + timedelta(minutes=30),
            submitted_at=utcnow(),
        )
        session.add_all([expired, submitted])
        session.commit()
        expired_id = expired.id
        submitted_id = submitted.id
    finally:
        session.close()

    late = client.get(f"/api/assignments/{expired_id}/context", headers=auth("lease-owner"))
    assert late.status_code == 409
    assert late.json()["error"] == "lease_expired"

    done = client.get(f"/api/assignments/{submitted_id}/context", headers=auth("lease-owner"))
    assert done.status_code == 409
    assert done.json()["error"] == "lease_already_submitted"


def test_hidden_test_context_matches_the_public_shape(client):
    make_user(client, "hidden-reader", calibrated=False)
    assigned = client.post("/api/assignments", headers=auth("hidden-reader"), json={})
    assert assigned.status_code == 200, assigned.text
    lease_id = assigned.json()["lease_id"]
    assert assigned.json()["context_url"] == f"/api/assignments/{lease_id}/context"
    session = client.app.state.Session()
    try:
        lease = session.get(Lease, lease_id)
        item = session.get(Item, lease.item_id)
        assert item.is_hidden_test is True
        paper = session.get(Paper, item.paper_id)
        sibling_count = len(
            list(session.scalars(select(Item).where(Item.paper_id == paper.id, Item.id != item.id)))
        )
        assert sibling_count >= 1
        paper_snapshot = Paper(
            id=paper.id,
            title=paper.title,
            authors=list(paper.authors or []),
            doi=paper.doi,
            pmcid=paper.pmcid,
            content_hash=paper.content_hash,
            created_at=paper.created_at,
        )
        hidden_texts = [
            row.text
            for row in session.scalars(select(Item).where(Item.paper_id == paper.id, Item.id != item.id))
        ]
    finally:
        session.close()

    response = client.get(f"/api/assignments/{lease_id}/context", headers=auth("hidden-reader"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"lease_id", "siblings", "excerpts", "item"}
    assert body["lease_id"] == lease_id
    assert body["siblings"] == []
    assert body["excerpts"] == []
    _assert_blind(body, paper_snapshot)
    blob = _dump(body)
    for text in hidden_texts:
        assert text not in blob
    assert "hidden" not in blob.casefold()
    assert "calibration" not in blob.casefold()
