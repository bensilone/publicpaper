"""Two-hop citation webs, status labels, queueing, and the public pages."""

from sqlalchemy import select

from publicpapers.citations import (
    STATUS_CONFIRMED_INCONSISTENT,
    STATUS_CONSISTENT,
    STATUS_PRELIMINARY,
    STATUS_UNCHECKED,
    expand_citation_web,
    looks_like_meta_analysis,
    paper_status_map,
    propagation_chains,
    queue_citing_papers,
)
from publicpapers.models import CitationEdge, CitationQueue, CitationWork, Item, Lease, Paper, Submission
from publicpapers.service import new_id, utcnow
from tests.test_api import add_paper, auth, make_user


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def _work(oid, *, title, doi=None, pmcid=None, cited=1, year=2020, kind="article", concepts=None):
    ids = {"openalex": f"https://openalex.org/{oid}"}
    if doi:
        ids["doi"] = f"https://doi.org/{doi}"
    if pmcid:
        ids["pmcid"] = f"https://www.ncbi.nlm.nih.gov/pmc/articles/{pmcid}"
    return {
        "id": f"https://openalex.org/{oid}",
        "doi": f"https://doi.org/{doi}" if doi else None,
        "display_name": title,
        "publication_year": year,
        "cited_by_count": cited,
        "type": kind,
        "ids": ids,
        "primary_location": {"source": {"display_name": "Journal of Examples"}},
        "authorships": [{"author": {"display_name": "Ada Smith"}}],
        "concepts": concepts or [],
        "topics": [],
    }


class FakeOpenAlex:
    def __init__(self):
        self.seed = _work("W1", title="Seed trial of a printed mean", doi="10.9/seed", pmcid="PMC100", cited=12)
        self.hop1 = [
            _work("W2", title="A replication of the seed trial", doi="10.9/cite-a", pmcid="PMC200", cited=40),
            _work(
                "W3",
                title="Systematic review and meta-analysis of the seed",
                doi="10.9/cite-meta",
                pmcid="PMC300",
                cited=80,
                kind="review",
            ),
            _work("W4", title="An external commentary", doi="10.9/external", cited=3),
        ]
        self.hop2 = {
            "W2": [
                _work("W5", title="Later study citing the replication", doi="10.9/hop2", pmcid="PMC500", cited=9),
            ],
            "W3": [
                _work("W6", title="Guideline citing the meta-analysis", doi="10.9/guide", cited=5),
            ],
            "W4": [],
        }
        self.calls = []

    def get(self, url, params=None):
        params = params or {}
        self.calls.append((url, dict(params)))
        if url.endswith("/works/W1") or url.endswith("/W1") or "doi.org/10.9/seed" in url:
            return FakeResponse(self.seed)
        if params.get("filter") == "ids.pmcid:PMC100":
            return FakeResponse({"results": [self.seed]})
        filt = str(params.get("filter") or "")
        if filt.startswith("cites:"):
            cited = filt.split(":", 1)[1]
            if cited == "W1":
                return FakeResponse({"results": self.hop1})
            return FakeResponse({"results": self.hop2.get(cited, [])})
        return FakeResponse({}, status_code=404)


def _confirm_flag(session, paper, label="inconsistent"):
    paper.confirmed_at = utcnow()
    item = session.scalar(select(Item).where(Item.paper_id == paper.id))
    item.confirmed_label = label
    item.confirmed_at = utcnow()
    item.confirmed_quote = item.text
    item.supporter_count = 8
    session.flush()


def _live_flag(session, paper, contributor_id, label="inconsistent"):
    item = session.scalar(select(Item).where(Item.paper_id == paper.id))
    lease = Lease(
        id=new_id(),
        contributor_id=contributor_id,
        item_id=item.id,
        created_at=utcnow(),
        expires_at=utcnow(),
        submitted_at=utcnow(),
    )
    session.add(lease)
    session.flush()
    session.add(
        Submission(
            id=new_id(),
            contributor_id=contributor_id,
            item_id=item.id,
            lease_id=lease.id,
            model="tester",
            quote=item.text,
            extraction={"n": 10},
            bot_label=label,
            server_label=label,
            server_evidence={"check": "grim"},
            fingerprint="abc",
            created_at=utcnow(),
            touched_at=utcnow(),
        )
    )
    session.flush()


def test_meta_analysis_from_title_and_type():
    assert looks_like_meta_analysis("A systematic review of sleep trials")
    assert looks_like_meta_analysis("Pooled effects", "review", [{"display_name": "Meta-analysis"}])
    assert not looks_like_meta_analysis("A randomized trial of sleep")


def test_expand_is_capped_and_idempotent(client):
    add_paper(client, doi="10.9/seed", field="biology", texts=[("statistic", "Mean 5.20 (N = 10).")])
    add_paper(client, doi="10.9/cite-a", field="biology", texts=[("statistic", "Mean 4.10 (N = 12).")])
    add_paper(client, doi="10.9/cite-meta", field="biology", texts=[("statistic", "Mean 4.40 (N = 20).")])
    add_paper(client, doi="10.9/hop2", field="biology", texts=[("statistic", "Mean 3.10 (N = 8).")])
    session = client.app.state.Session()
    http = FakeOpenAlex()
    try:
        seed = session.scalar(select(Paper).where(Paper.doi == "10.9/seed"))
        seed.pmcid = "PMC100"
        session.commit()
        first = expand_citation_web(
            session,
            http,
            contact="test@example.org",
            doi="10.9/seed",
            hops=2,
            queue=True,
            showcase=True,
        )
        session.commit()
        assert first["summary"]["hop1_count"] == 3
        assert first["summary"]["hop2_count"] >= 1
        works = list(session.scalars(select(CitationWork)))
        edges = list(session.scalars(select(CitationEdge)))
        second = expand_citation_web(
            session,
            http,
            contact="test@example.org",
            pmcid="PMC100",
            hops=2,
            queue=True,
            showcase=True,
        )
        session.commit()
        assert second["summary"]["hop1_count"] == first["summary"]["hop1_count"]
        assert len(list(session.scalars(select(CitationWork)))) == len(works)
        assert len(list(session.scalars(select(CitationEdge)))) == len(edges)
        queued = list(session.scalars(select(CitationQueue)))
        assert queued
        assert any(row.priority >= 80 for row in queued)
        meta = session.scalar(select(CitationWork).where(CitationWork.doi == "10.9/cite-meta"))
        assert meta is not None and meta.is_meta_analysis
        citing = session.scalar(select(CitationWork).where(CitationWork.doi == "10.9/cite-a"))
        assert citing is not None and citing.paper_id
    finally:
        session.close()


def test_status_keeps_preliminary_apart_from_confirmed(client):
    make_user(client, "cite-checker")
    add_paper(client, doi="10.9/confirmed-flag", field="biology", texts=[("statistic", "Mean 5.23 (N = 10).")])
    add_paper(client, doi="10.9/prelim-flag", field="biology", texts=[("statistic", "Mean 5.23 (N = 10).")])
    add_paper(client, doi="10.9/clean", field="biology", texts=[("statistic", "Mean 5.20 (N = 10).")])
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        person = session.scalar(select(Contributor).where(Contributor.github_login == "cite-checker"))
        confirmed = session.scalar(select(Paper).where(Paper.doi == "10.9/confirmed-flag"))
        prelim = session.scalar(select(Paper).where(Paper.doi == "10.9/prelim-flag"))
        clean = session.scalar(select(Paper).where(Paper.doi == "10.9/clean"))
        _confirm_flag(session, confirmed)
        clean.confirmed_at = utcnow()
        item = session.scalar(select(Item).where(Item.paper_id == clean.id))
        item.confirmed_label = "consistent"
        item.confirmed_at = utcnow()
        _live_flag(session, prelim, person.id)
        session.commit()
        hidden = paper_status_map(
            session,
            [confirmed.id, prelim.id, clean.id],
            include_preliminary=False,
        )
        shown = paper_status_map(
            session,
            [confirmed.id, prelim.id, clean.id],
            include_preliminary=True,
        )
        assert hidden[confirmed.id] == STATUS_CONFIRMED_INCONSISTENT
        assert hidden[prelim.id] == STATUS_UNCHECKED
        assert hidden[clean.id] == STATUS_CONSISTENT
        assert shown[prelim.id] == STATUS_PRELIMINARY
        assert shown[confirmed.id] == STATUS_CONFIRMED_INCONSISTENT
    finally:
        session.close()


def test_propagation_chains_mark_compounding_hops():
    nodes = [
        {"id": "s", "status": "confirmed_inconsistent", "hop": 0, "is_meta_analysis": False, "seed": True},
        {"id": "a", "status": "confirmed_inconsistent", "hop": 1, "is_meta_analysis": False, "seed": False},
        {"id": "b", "status": "preliminary_inconsistent", "hop": 2, "is_meta_analysis": True, "seed": False},
        {"id": "c", "status": "consistent", "hop": 1, "is_meta_analysis": False, "seed": False},
    ]
    edges = [
        {"id": "e1", "citing_id": "a", "cited_id": "s"},
        {"id": "e2", "citing_id": "b", "cited_id": "a"},
        {"id": "e3", "citing_id": "c", "cited_id": "s"},
    ]
    confirmed_only = propagation_chains(nodes, edges, include_preliminary=False)
    assert "e1" in confirmed_only["edge_ids"]
    assert "e2" not in confirmed_only["edge_ids"]
    with_prelim = propagation_chains(nodes, edges, include_preliminary=True)
    assert "e2" in with_prelim["edge_ids"]
    assert with_prelim["compounding_count"] >= 1
    hidden_nodes = [
        {"id": "s", "status": "confirmed_inconsistent", "hop": 0, "is_meta_analysis": False, "seed": True},
        {"id": "a", "status": "unchecked", "hop": 1, "is_meta_analysis": False, "seed": False},
        {"id": "b", "status": "unchecked", "hop": 2, "is_meta_analysis": False, "seed": False},
    ]
    hidden = propagation_chains(hidden_nodes, edges, include_preliminary=False)
    assert hidden["edge_ids"] == []


def test_public_graph_hides_preliminary_until_showcase_toggle(client):
    make_user(client, "bensilone")
    make_user(client, "prelim-author")
    add_paper(client, doi="10.9/seed", field="biology", texts=[("statistic", "Mean 5.23 (N = 10).")])
    add_paper(client, doi="10.9/cite-a", field="biology", texts=[("statistic", "Mean 5.23 (N = 10).")])
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        person = session.scalar(select(Contributor).where(Contributor.github_login == "prelim-author"))
        seed = session.scalar(select(Paper).where(Paper.doi == "10.9/seed"))
        citing = session.scalar(select(Paper).where(Paper.doi == "10.9/cite-a"))
        seed.pmcid = "PMC100"
        citing.pmcid = "PMC200"
        _live_flag(session, seed, person.id)
        _live_flag(session, citing, person.id)
        session.commit()
        expand_citation_web(
            session,
            FakeOpenAlex(),
            contact="test@example.org",
            doi="10.9/seed",
            hops=2,
            queue=True,
            showcase=True,
            preliminary=True,
        )
        session.commit()
        seed_id = seed.id
    finally:
        session.close()

    public = client.get("/api/citations", params={"doi": "10.9/seed"})
    assert public.status_code == 200
    body = public.json()
    statuses = {node["doi"]: node["status"] for node in body["nodes"] if node.get("doi")}
    assert statuses["10.9/seed"] != "preliminary_inconsistent"
    assert statuses["10.9/cite-a"] != "confirmed_inconsistent"

    shown = client.get("/api/citations", params={"doi": "10.9/seed", "preliminary": "1"})
    assert shown.status_code == 200
    shown_body = shown.json()
    shown_status = {node["doi"]: node["status"] for node in shown_body["nodes"] if node.get("doi")}
    assert shown_status["10.9/seed"] == "preliminary_inconsistent"
    assert shown_body["banner"]
    assert "Preliminary" in shown_body["banner"]
    assert "unconfirmed" in shown_body["banner"].casefold()

    page = client.get(f"/papers/{seed_id}/citations")
    assert page.status_code == 200
    assert "Citation web" in page.text
    assert "Highlight propagation paths" in page.text
    explorer = client.get("/citations")
    assert explorer.status_code == 200
    pmc = client.get("/citations/PMC100", params={"preliminary": "1"})
    assert pmc.status_code == 200
    assert "Preliminary" in pmc.text


def test_admin_expand_requires_admin_and_assignment_stays_anonymous(client):
    make_user(client, "ordinary")
    make_user(client, "bensilone")
    add_paper(client, doi="10.9/seed", field="biology", texts=[("statistic", "Mean 5.20 (N = 10).")])
    denied = client.post(
        "/api/admin/citations/expand",
        headers=auth("ordinary"),
        json={"doi": "10.9/seed", "queue": True},
    )
    assert denied.status_code == 403
    missing = client.post("/api/admin/citations/expand", json={"doi": "10.9/seed"})
    assert missing.status_code == 401

    session = client.app.state.Session()
    try:
        expand_citation_web(
            session,
            FakeOpenAlex(),
            contact="test@example.org",
            doi="10.9/seed",
            queue=True,
            showcase=True,
        )
        session.commit()
        queued = queue_citing_papers(
            session,
            __import__("publicpapers.citations", fromlist=["find_expansion"]).find_expansion(
                session, doi="10.9/seed"
            ),
            reason="preliminary",
        )
        session.commit()
        assert queued["queued"] >= 0
    finally:
        session.close()

    assigned = client.post("/api/assignments", headers=auth("ordinary"), json={})
    assert assigned.status_code in {200, 404}
    if assigned.status_code == 200:
        payload = assigned.json()
        assert "paper_id" not in payload
        assert "doi" not in payload


def test_citation_priority_prefers_queued_citing_paper(client):
    make_user(client, "priority-reader")
    add_paper(client, doi="10.9/other", field="biology", texts=[("statistic", "Other paper mean 1.00 (N = 8).")])
    add_paper(client, doi="10.9/seed", field="biology", texts=[("statistic", "Mean 5.20 (N = 10).")])
    citing_ids = add_paper(
        client,
        doi="10.9/cite-a",
        field="biology",
        texts=[("statistic", "Citing paper mean 4.10 (N = 12).")],
    )
    session = client.app.state.Session()
    try:
        expand_citation_web(
            session,
            FakeOpenAlex(),
            contact="test@example.org",
            doi="10.9/seed",
            queue=True,
        )
        session.commit()
    finally:
        session.close()

    client.app.state.settings.citation_assignment_rate = 1
    client.app.state.settings.frontier_assignment_rate = 0
    client.app.state.settings.corpus_open_rate = 0
    seen = []
    for _ in range(6):
        response = client.post("/api/assignments", headers=auth("priority-reader"), json={})
        if response.status_code != 200:
            break
        item_id = response.json()["item"]["id"]
        seen.append(item_id)
        client.post(
            f"/api/assignments/{response.json()['lease_id']}/release",
            headers=auth("priority-reader"),
            json={"reason": "skip"},
        )
    assert citing_ids[0] in seen
