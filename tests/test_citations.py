"""Two-hop citation webs, status labels, queueing, and the public pages."""

from sqlalchemy import select

from publicpapers.citations import (
    STATUS_CONFIRMED_INCONSISTENT,
    STATUS_CONSISTENT,
    STATUS_PRELIMINARY,
    STATUS_UNCHECKED,
    choose_citation_priority_item,
    citation_graph,
    expand_citation_web,
    find_expansion,
    looks_like_meta_analysis,
    paper_status_map,
    propagation_chains,
    queue_citing_papers,
)
from publicpapers.models import (
    CitationEdge,
    CitationQueue,
    CitationWork,
    CorpusPaper,
    Item,
    Lease,
    Paper,
    Submission,
)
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
    make_user(client, "site-admin")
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
    assert "Select a paper" in page.text
    assert page.text.index('id="citation-selected"') < page.text.index('id="citation-web"')
    explorer = client.get("/citations")
    assert explorer.status_code == 200
    pmc = client.get("/citations/PMC100", params={"preliminary": "1"})
    assert pmc.status_code == 200
    assert "Preliminary" in pmc.text


def test_citation_web_selected_paper_bar_sits_above_canvas(client):
    add_paper(client, doi="10.9/seed", field="biology", texts=[("statistic", "Mean 5.20 (N = 10).")])
    session = client.app.state.Session()
    try:
        seed = session.scalar(select(Paper).where(Paper.doi == "10.9/seed"))
        seed.pmcid = "PMC100"
        session.commit()
        expand_citation_web(
            session,
            FakeOpenAlex(),
            contact="test@example.org",
            doi="10.9/seed",
            hops=2,
            queue=False,
            showcase=True,
        )
        session.commit()
    finally:
        session.close()

    page = client.get("/citations/PMC100")
    assert page.status_code == 200
    html = page.text
    assert 'id="citation-selected"' in html
    assert "Select a paper" in html
    assert "Select a paper to view its title and details" in html
    assert 'id="citation-selected-clear"' in html
    assert "Clear selection" in html
    assert html.index('id="citation-selected"') < html.index('id="citation-web"')
    assert 'id="citation-graph-data"' in html
    assert '<script type="application/json"' not in html
    assert 'id="citation-detail"' not in html
    assert "citation-layout" not in html
    assert 'id="detail-title"' in html
    assert "tabindex=\"0\"" in html
    folded = html.casefold()
    assert "fraud" not in folded
    assert "prize" not in folded

    js = client.get("/static/citations.js").text
    assert "Select a paper" in js
    assert "clearSelection" in js
    assert "slice(0, 34)" not in js
    assert "fillText" not in js
    assert "Public Paper" in js
    assert "ncbi.nlm.nih.gov/pmc/articles" in js
    assert "showDetail(graph.seed)" not in js
    assert "fraud" not in js.casefold()
    assert "prize" not in js.casefold()

    css = client.get("/static/style.css").text
    assert ".citation-selected-title" in css
    assert "overflow-wrap: anywhere" in css
    assert ".citation-layout" not in css
    assert ".citation-detail" not in css
    selected_css = css.split(".citation-selected {", 1)[1].split("}", 1)[0]
    assert "position: sticky" not in selected_css


def test_citation_web_highlights_by_line_color_without_animation(client):
    add_paper(client, doi="10.9/seed", field="biology", texts=[("statistic", "Mean 5.20 (N = 10).")])
    session = client.app.state.Session()
    try:
        seed = session.scalar(select(Paper).where(Paper.doi == "10.9/seed"))
        seed.pmcid = "PMC100"
        session.commit()
        expand_citation_web(
            session,
            FakeOpenAlex(),
            contact="test@example.org",
            doi="10.9/seed",
            hops=2,
            queue=False,
            showcase=True,
        )
        session.commit()
    finally:
        session.close()

    page = client.get("/citations/PMC100", params={"preliminary": "1"})
    assert page.status_code == 200
    html = page.text
    assert 'class="citations-page"' in html
    assert "Highlight propagation paths" in html
    assert "Include preliminary (unconfirmed) checks" in html
    assert "Propagation path" in html
    assert 'id="citation-selected"' in html
    assert html.index('id="citation-selected"') < html.index('id="citation-web"')
    folded = html.casefold()
    assert "fraud" not in folded
    assert "prize" not in folded

    js = client.get("/static/citations.js").text
    assert "requestAnimationFrame" not in js
    assert "lineDashOffset" not in js
    assert "pulse" not in js
    assert "Math.sin(pulse" not in js
    assert "colors.propagate" in js
    assert "propagating ? colors.propagate : colors.line" in js
    assert "--cite-propagate" in js
    assert "--cite-consistent" in js
    assert "--cite-confirmed" in js
    assert "--cite-preliminary" in js
    assert "--pie-biology" not in js
    assert "clearSelection" in js
    assert "ArrowRight" in js
    assert "highlight-propagation" in js
    assert "include-preliminary" in js
    assert "fraud" not in js.casefold()
    assert "prize" not in js.casefold()

    css = client.get("/static/style.css").text
    assert "--cite-consistent: var(--pie-biology);" in css
    assert "--cite-confirmed: var(--pie-math);" in css
    assert "--cite-preliminary: var(--pie-chemistry);" in css
    assert "--cite-meta: var(--pie-medicine);" in css
    assert "--cite-select: var(--pie-physics);" in css
    assert "--cite-propagate: var(--pie-math);" in css
    assert "--pie-biology: #52b788;" in css
    assert "--pie-math: #e76f51;" in css
    assert "--pie-biology: #6fcf97;" in css
    assert ".swatch.seed { background: var(--cite-confirmed-fill); border-color: var(--cite-confirmed); }" in css
    assert ".swatch.consistent { background: var(--cite-consistent-fill); border-color: var(--cite-consistent); }" in css
    assert ".citations-page .chip-flagged" in css
    assert ".citation-selected.is-selected" in css
    assert "border-top-color: var(--pie-medicine);" in css
    assert "fraud" not in css.casefold()
    assert "prize" not in css.casefold()


def test_admin_expand_requires_admin_and_assignment_stays_anonymous(client):
    make_user(client, "ordinary")
    make_user(client, "site-admin")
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


def _corpus_row(**kwargs):
    from publicpapers.models import CorpusPaper
    from publicpapers.service import new_id, utcnow

    now = utcnow()
    values = {
        "id": new_id(),
        "title": "Corpus citing paper",
        "year": 2020,
        "field": "biology",
        "source": "europepmc",
        "source_url": "https://example.test/corpus",
        "redistributable": False,
        "status": "indexed",
        "sample_key": 1,
        "created_at": now,
        "updated_at": now,
    }
    values.update(kwargs)
    return CorpusPaper(**values)


def _index_names(engine) -> set[str]:
    from sqlalchemy import text

    with engine.connect() as conn:
        if engine.dialect.name == "postgresql":
            rows = conn.execute(text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"))
        else:
            rows = conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'index'"))
        return {row[0] for row in rows}


def _run_corpus_openalex_migration(engine) -> None:
    """Apply the concurrent openalex_id index revision on this engine's database."""
    from pathlib import Path

    from alembic.config import Config
    from alembic.runtime.environment import EnvironmentContext
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    script = ScriptDirectory.from_config(cfg)

    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        current = context.get_current_revision()
        if current != "20261222_corpus_openalex":
            context.stamp(script, "20261222_citations")

    def upgrade(rev, context):
        return script._upgrade_revs("20261222_corpus_openalex", rev)

    with engine.connect() as connection:
        with EnvironmentContext(
            cfg,
            script,
            fn=upgrade,
            as_sql=False,
            destination_rev="20261222_corpus_openalex",
        ) as env:
            env.configure(connection=connection)
            with env.begin_transaction():
                env.run_migrations()
        connection.commit()


def test_corpus_match_uses_pmcid_and_doi_without_openalex_scan(client):
    from sqlalchemy import event

    from publicpapers.citations import _match_corpus, work_from_openalex
    from publicpapers.db import init_db

    engine = client.app.state.engine
    init_db(engine, corpus_indexes=False)
    with engine.begin() as conn:
        from sqlalchemy import text

        conn.execute(text("DROP INDEX IF EXISTS ix_corpus_papers_openalex_id"))

    session = client.app.state.Session()
    try:
        by_pmcid = _corpus_row(pmcid="PMC200", doi="10.9/other-doi", openalex_id="https://openalex.org/W999")
        by_doi = _corpus_row(pmcid="PMC777", doi="10.9/cite-meta", openalex_id="https://openalex.org/W998")
        session.add_all([by_pmcid, by_doi])
        session.commit()
        pmcid_id, doi_id = by_pmcid.id, by_doi.id
    finally:
        session.close()

    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    session = client.app.state.Session()
    try:
        pmcid_meta = work_from_openalex(
            _work("W2", title="A replication of the seed trial", doi="10.9/cite-a", pmcid="PMC200")
        )
        doi_meta = work_from_openalex(
            _work(
                "W3",
                title="Systematic review and meta-analysis of the seed",
                doi="10.9/cite-meta",
                pmcid="PMC300",
            )
        )
        _paper, pmcid_corpus = _match_corpus(session, pmcid_meta)
        _paper, doi_corpus = _match_corpus(session, doi_meta)
        assert pmcid_corpus is not None and pmcid_corpus.id == pmcid_id
        assert doi_corpus is not None and doi_corpus.id == doi_id
    finally:
        session.close()
        event.remove(engine, "before_cursor_execute", before)

    corpus_sql = [statement for statement in seen if "corpus_papers" in statement.lower()]
    assert corpus_sql
    for statement in corpus_sql:
        lowered = statement.lower()
        where = lowered.split("where", 1)[-1] if "where" in lowered else ""
        assert "openalex_id" not in where, statement


def test_corpus_openalex_fallback_runs_only_after_index(client):
    from publicpapers.citations import _match_corpus, work_from_openalex
    from publicpapers.db import init_db

    engine = client.app.state.engine
    init_db(engine, corpus_indexes=False)
    with engine.begin() as conn:
        from sqlalchemy import text

        conn.execute(text("DROP INDEX IF EXISTS ix_corpus_papers_openalex_id"))

    session = client.app.state.Session()
    try:
        row = _corpus_row(
            pmcid="PMC888",
            doi="10.9/corpus-only",
            openalex_id="https://openalex.org/W42",
        )
        session.add(row)
        session.commit()
        corpus_id = row.id
    finally:
        session.close()

    meta = work_from_openalex(_work("W42", title="OpenAlex only match", doi="10.9/unrelated", pmcid="PMC111"))
    session = client.app.state.Session()
    try:
        _paper, corpus = _match_corpus(session, meta)
        assert corpus is None
    finally:
        session.close()

    _run_corpus_openalex_migration(engine)
    assert "ix_corpus_papers_openalex_id" in _index_names(engine)

    session = client.app.state.Session()
    try:
        _paper, corpus = _match_corpus(session, meta)
        assert corpus is not None and corpus.id == corpus_id
    finally:
        session.close()


def test_corpus_openalex_migration_is_idempotent(client):
    from sqlalchemy import text

    from publicpapers.db import init_db

    engine = client.app.state.engine
    init_db(engine, corpus_indexes=False)
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS ix_corpus_papers_openalex_id"))
    assert "ix_corpus_papers_openalex_id" not in _index_names(engine)
    _run_corpus_openalex_migration(engine)
    assert "ix_corpus_papers_openalex_id" in _index_names(engine)
    # Stamp back so the revision runs again against an index that already exists.
    from pathlib import Path

    from alembic.config import Config
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    with engine.begin() as connection:
        MigrationContext.configure(connection).stamp(script, "20261222_citations")
    _run_corpus_openalex_migration(engine)
    assert "ix_corpus_papers_openalex_id" in _index_names(engine)
    if engine.dialect.name == "postgresql":
        with engine.connect() as conn:
            valid = conn.execute(
                text(
                    """
                    SELECT idx.indisvalid
                    FROM pg_class AS rel
                    JOIN pg_index AS idx ON idx.indexrelid = rel.oid
                    WHERE rel.relname = 'ix_corpus_papers_openalex_id'
                    """
                )
            ).scalar()
            definition = conn.execute(
                text(
                    "SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_corpus_papers_openalex_id'"
                )
            ).scalar()
        assert valid is True
        assert "openalex_id IS NOT NULL" in definition
        assert "CONCURRENTLY" not in (definition or "")


def test_web_boot_does_not_create_corpus_openalex_index(client):
    from sqlalchemy import event, text

    from publicpapers.db import init_db

    engine = client.app.state.engine
    init_db(engine, corpus_indexes=False)
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS ix_corpus_papers_openalex_id"))

    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    try:
        init_db(engine, corpus_indexes=False)
    finally:
        event.remove(engine, "before_cursor_execute", before)
    created = [
        statement
        for statement in seen
        if "CREATE INDEX" in statement.upper() and "corpus_papers" in statement.lower()
    ]
    assert created == []
    assert "ix_corpus_papers_openalex_id" not in _index_names(engine)


def test_postgres_corpus_match_avoids_seq_scan(client):
    import pytest
    from sqlalchemy import text
    from sqlalchemy.dialects import postgresql

    from publicpapers.citations import _match_corpus_many, work_from_openalex
    from publicpapers.db import init_db
    from publicpapers.models import CorpusPaper
    from sqlalchemy import select

    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("corpus match plans are a postgres check")
    init_db(engine)
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS ix_corpus_papers_openalex_id"))
        conn.execute(
            text(
                """
                INSERT INTO corpus_papers (
                  id, pmcid, doi, title, year, field, redistributable, source, source_url,
                  has_tables, has_supplementary, has_statistics, n_refs, checkable,
                  rich, priority, status, sample_key, era, retracted, enrichment_pending,
                  openalex_id, created_at, updated_at
                )
                SELECT
                  lpad(i::text, 36, '0'),
                  'PMC' || i,
                  '10.9/plan-' || i,
                  'Paper ' || i,
                  2020,
                  'biology',
                  false,
                  'europepmc',
                  'https://example.test/' || i,
                  false, false, false, 0, false,
                  false,
                  0,
                  'indexed',
                  i,
                  'newer',
                  false,
                  false,
                  'https://openalex.org/W' || i,
                  NOW(),
                  NOW()
                FROM generate_series(1, 20000) AS s(i)
                """
            )
        )
        conn.execute(text("ANALYZE corpus_papers"))

    pmcid_sql = str(
        select(CorpusPaper)
        .where(CorpusPaper.pmcid.in_(["PMC42", "PMC99"]))
        .compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    doi_sql = str(
        select(CorpusPaper)
        .where(CorpusPaper.doi.in_(["10.9/plan-42", "10.9/plan-99"]))
        .compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    with engine.connect() as conn:
        pmcid_plan = "\n".join(row[0] for row in conn.execute(text("EXPLAIN " + pmcid_sql)))
        doi_plan = "\n".join(row[0] for row in conn.execute(text("EXPLAIN " + doi_sql)))
    assert "Seq Scan on corpus_papers" not in pmcid_plan, pmcid_plan
    assert "Seq Scan on corpus_papers" not in doi_plan, doi_plan

    session = client.app.state.Session()
    try:
        meta = work_from_openalex(
            _work("W42", title="Indexed citing paper", doi="10.9/plan-42", pmcid="PMC42")
        )
        matched = _match_corpus_many(session, [meta])
        assert matched[0][1] is not None
        assert matched[0][1].pmcid == "PMC42"
    finally:
        session.close()

    _run_corpus_openalex_migration(engine)
    openalex_sql = str(
        select(CorpusPaper)
        .where(CorpusPaper.openalex_id.in_(["https://openalex.org/W42", "W42"]))
        .compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    with engine.begin() as conn:
        conn.execute(text("ANALYZE corpus_papers"))
        openalex_plan = "\n".join(row[0] for row in conn.execute(text("EXPLAIN " + openalex_sql)))
    assert "Seq Scan on corpus_papers" not in openalex_plan, openalex_plan
    assert "ix_corpus_papers_openalex_id" in openalex_plan, openalex_plan


def _opened_paper(session, *, doi, pmcid, texts):
    paper = Paper(
        id=new_id(),
        pmcid=pmcid,
        doi=doi,
        title=f"Paper {doi}",
        authors=["Ada Smith"],
        year=2020,
        field="biology",
        source="pmc_oa",
        public=True,
        content_hash="sha256:test",
        storage_key="",
        byte_size=1,
        created_at=utcnow(),
    )
    session.add(paper)
    session.flush()
    for position, (kind, text) in enumerate(texts):
        session.add(
            Item(
                id=new_id(),
                paper_id=paper.id,
                kind=kind,
                position=position,
                text=text,
                is_hidden_test=False,
            )
        )
    session.flush()
    return paper


def test_citation_graph_resolves_materialized_corpus_paper(client):
    """A citing paper opened after expand still shows checked status on the web."""
    make_user(client, "cite-materialize")
    add_paper(client, doi="10.9/seed", field="biology", texts=[("statistic", "Mean 5.23 (N = 10).")])
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        person = session.scalar(select(Contributor).where(Contributor.github_login == "cite-materialize"))
        seed = session.scalar(select(Paper).where(Paper.doi == "10.9/seed"))
        seed.pmcid = "PMC100"
        _confirm_flag(session, seed)
        corpus = _corpus_row(pmcid="PMC200", doi="10.9/cite-a", title="Corpus citing paper")
        session.add(corpus)
        session.commit()
        expand_citation_web(
            session,
            FakeOpenAlex(),
            contact="test@example.org",
            doi="10.9/seed",
            hops=2,
            queue=True,
            showcase=True,
        )
        session.commit()
        citing = session.scalar(select(CitationWork).where(CitationWork.doi == "10.9/cite-a"))
        queued = session.scalar(select(CitationQueue).where(CitationQueue.work_id == citing.id))
        assert citing is not None
        assert citing.paper_id is None
        assert citing.corpus_id == corpus.id
        assert queued is not None and queued.paper_id is None

        paper = _opened_paper(
            session,
            doi="10.9/cite-a",
            pmcid="PMC200",
            texts=[("statistic", "Mean 5.23 (N = 10).")],
        )
        corpus = session.get(CorpusPaper, corpus.id)
        corpus.status = "parsed"
        corpus.paper_id = paper.id
        _live_flag(session, paper, person.id)
        session.commit()

        expansion = find_expansion(session, doi="10.9/seed")
        graph = citation_graph(session, expansion, include_preliminary=True)
        citing_node = next(node for node in graph["nodes"] if node["doi"] == "10.9/cite-a")
        assert citing_node["paper_id"] == paper.id
        assert citing_node["pmcid"] == "PMC200"
        assert citing_node["status"] == STATUS_PRELIMINARY
        assert citing_node["citations_href"] == f"/papers/{paper.id}/citations"
        assert graph["summary"]["checked_count"] >= 2
        assert graph["summary"]["propagation_chains"] >= 1
        citing_id = citing.id
        paper_id = paper.id
        session.refresh(citing)
        assert citing.paper_id is None
    finally:
        session.close()

    shown = client.get("/api/citations", params={"doi": "10.9/seed", "preliminary": "1"})
    assert shown.status_code == 200
    body = shown.json()
    node = next(item for item in body["nodes"] if item.get("doi") == "10.9/cite-a")
    assert node["paper_id"] == paper_id
    assert node["status"] == "preliminary_inconsistent"
    session = client.app.state.Session()
    try:
        stored = session.get(CitationWork, citing_id)
        assert stored is not None and stored.paper_id is None
    finally:
        session.close()


def test_choose_citation_priority_syncs_paper_id_after_materialize(client, monkeypatch):
    make_user(client, "cite-sync")
    add_paper(client, doi="10.9/seed", field="biology", texts=[("statistic", "Mean 5.20 (N = 10).")])
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        person = session.scalar(select(Contributor).where(Contributor.github_login == "cite-sync"))
        seed = session.scalar(select(Paper).where(Paper.doi == "10.9/seed"))
        seed.pmcid = "PMC100"
        corpus = _corpus_row(pmcid="PMC200", doi="10.9/cite-a")
        session.add(corpus)
        session.commit()
        expand_citation_web(
            session,
            FakeOpenAlex(),
            contact="test@example.org",
            doi="10.9/seed",
            hops=1,
            queue=True,
        )
        session.commit()
        corpus_id = corpus.id
        citing = session.scalar(select(CitationWork).where(CitationWork.doi == "10.9/cite-a"))
        assert citing.paper_id is None
        citing_id = citing.id
        contributor_id = person.id
    finally:
        session.close()

    def fake_materialize(session, row, settings, fetch_timeout=5.0):
        paper = _opened_paper(
            session,
            doi=row.doi,
            pmcid=row.pmcid,
            texts=[("statistic", "Citing paper mean 4.10 (N = 12).")],
        )
        row.status = "parsed"
        row.paper_id = paper.id
        row.updated_at = utcnow()
        session.flush()
        return paper

    monkeypatch.setattr("publicpapers.corpus.materialize.materialize_row", fake_materialize)

    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        person = session.get(Contributor, contributor_id)
        item = choose_citation_priority_item(
            session,
            person,
            client.app.state.settings,
            utcnow(),
        )
        session.commit()
        assert item is not None
        queued = session.scalar(select(CitationQueue).where(CitationQueue.corpus_id == corpus_id))
        work = session.get(CitationWork, citing_id)
        corpus = session.get(CorpusPaper, corpus_id)
        assert corpus.paper_id
        assert queued.paper_id == corpus.paper_id
        assert work.paper_id == corpus.paper_id
        paper = session.get(Paper, corpus.paper_id)
        _live_flag(session, paper, contributor_id)
        session.commit()
        expansion = find_expansion(session, doi="10.9/seed")
        graph = citation_graph(session, expansion, include_preliminary=True)
        node = next(entry for entry in graph["nodes"] if entry["doi"] == "10.9/cite-a")
        assert node["paper_id"] == paper.id
        assert node["status"] == STATUS_PRELIMINARY
    finally:
        session.close()


def test_choose_citation_priority_skips_empty_materialized_papers(client, monkeypatch):
    make_user(client, "cite-empty")
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        person = session.scalar(select(Contributor).where(Contributor.github_login == "cite-empty"))
        now = utcnow()
        works = []
        corpora = []
        for index in range(4):
            corpus = _corpus_row(
                pmcid=f"PMC90{index}",
                doi=f"10.9/empty-{index}",
                title=f"Queued citing {index}",
            )
            session.add(corpus)
            session.flush()
            work = CitationWork(
                id=new_id(),
                openalex_id=f"https://openalex.org/W90{index}",
                doi=corpus.doi,
                pmcid=corpus.pmcid,
                title=corpus.title,
                authors=[],
                cited_by_count=1,
                paper_id=None,
                corpus_id=corpus.id,
                updated_at=now,
            )
            session.add(work)
            session.flush()
            session.add(
                CitationQueue(
                    id=new_id(),
                    seed_work_id=work.id,
                    work_id=work.id,
                    paper_id=None,
                    corpus_id=corpus.id,
                    hop=1,
                    priority=100 - index,
                    reason="confirmed",
                    created_at=now,
                )
            )
            works.append(work)
            corpora.append(corpus)
        session.commit()
        contributor_id = person.id
        corpus_ids = [row.id for row in corpora]
        work_ids = [row.id for row in works]
    finally:
        session.close()

    opened = {"count": 0}

    def fake_materialize(session, row, settings, fetch_timeout=5.0):
        opened["count"] += 1
        texts = []
        if row.doi == "10.9/empty-3":
            texts = [("statistic", "Later citing mean 4.10 (N = 12).")]
        paper = _opened_paper(session, doi=row.doi, pmcid=row.pmcid, texts=texts)
        row.status = "parsed"
        row.paper_id = paper.id
        row.updated_at = utcnow()
        session.flush()
        return paper

    monkeypatch.setattr("publicpapers.corpus.materialize.materialize_row", fake_materialize)

    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        person = session.get(Contributor, contributor_id)
        first = choose_citation_priority_item(
            session, person, client.app.state.settings, utcnow()
        )
        session.commit()
        assert first is None
        assert opened["count"] == 3
        for corpus_id, work_id in zip(corpus_ids[:3], work_ids[:3]):
            corpus = session.get(CorpusPaper, corpus_id)
            work = session.get(CitationWork, work_id)
            queued = session.scalar(select(CitationQueue).where(CitationQueue.work_id == work_id))
            assert corpus.paper_id
            assert work.paper_id == corpus.paper_id
            assert queued.paper_id == corpus.paper_id
        second = choose_citation_priority_item(
            session, person, client.app.state.settings, utcnow()
        )
        session.commit()
        assert second is not None
        last = session.get(CorpusPaper, corpus_ids[3])
        assert last.paper_id
        assert second.paper_id == last.paper_id
        work = session.get(CitationWork, work_ids[3])
        assert work.paper_id == last.paper_id
    finally:
        session.close()


def test_choose_citation_priority_retries_indexed_fetch_miss(client, monkeypatch):
    make_user(client, "cite-fetch-miss")
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        person = session.scalar(select(Contributor).where(Contributor.github_login == "cite-fetch-miss"))
        now = utcnow()
        corpus_ids = []
        for index in range(4):
            corpus = _corpus_row(
                pmcid=f"PMC80{index}",
                doi=f"10.9/miss-{index}",
                title=f"Fetch miss {index}",
            )
            session.add(corpus)
            session.flush()
            work = CitationWork(
                id=new_id(),
                openalex_id=f"https://openalex.org/W80{index}",
                doi=corpus.doi,
                pmcid=corpus.pmcid,
                title=corpus.title,
                authors=[],
                cited_by_count=1,
                corpus_id=corpus.id,
                updated_at=now,
            )
            session.add(work)
            session.flush()
            session.add(
                CitationQueue(
                    id=new_id(),
                    seed_work_id=work.id,
                    work_id=work.id,
                    corpus_id=corpus.id,
                    hop=1,
                    priority=100 - index,
                    reason="confirmed",
                    created_at=now,
                )
            )
            corpus_ids.append(corpus.id)
        session.commit()
        contributor_id = person.id
    finally:
        session.close()

    attempts = []

    def fake_materialize(session, row, settings, fetch_timeout=5.0):
        attempts.append(row.doi)
        if row.doi != "10.9/miss-3":
            return None
        paper = _opened_paper(
            session,
            doi=row.doi,
            pmcid=row.pmcid,
            texts=[("statistic", "Recovered citing mean 4.10 (N = 12).")],
        )
        row.status = "parsed"
        row.paper_id = paper.id
        session.flush()
        return paper

    monkeypatch.setattr("publicpapers.corpus.materialize.materialize_row", fake_materialize)

    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        person = session.get(Contributor, contributor_id)
        item = choose_citation_priority_item(
            session, person, client.app.state.settings, utcnow()
        )
        session.commit()
        # Fetch misses leave corpus.status == "indexed". The probe still stops
        # after three materialize attempts, so a later queued row waits.
        assert item is None
        assert attempts == ["10.9/miss-0", "10.9/miss-1", "10.9/miss-2"]
        for corpus_id in corpus_ids[:3]:
            corpus = session.get(CorpusPaper, corpus_id)
            assert corpus.status == "indexed"
            assert corpus.paper_id is None
            assert corpus.error == "fetch_miss"
        later = choose_citation_priority_item(
            session, person, client.app.state.settings, utcnow()
        )
        session.commit()
        assert later is not None
        recovered = session.get(CorpusPaper, corpus_ids[3])
        assert recovered.paper_id
        assert later.paper_id == recovered.paper_id
        assert attempts[-1] == "10.9/miss-3"
    finally:
        session.close()

