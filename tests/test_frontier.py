"""Active-frontier assignment weighting and the lower corpus open rate."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import event, select, text

from publicpapers.config import CLEAN_PASS_WEIGHT, FLAG_WEIGHT, Settings
from publicpapers.db import init_db
from publicpapers.discovery import AGREE_TO_QUEUE
from publicpapers.models import Contributor, Item, Lease, Paper
from publicpapers.scoring import touch_weight
from publicpapers.service import (
    _choose_frontier_item,
    _effective_corpus_open_rate,
    utcnow,
)
from tests.test_api import MEAN_OK, add_paper, auth, lease_and_submit, make_user

OLD = datetime(2018, 1, 1, tzinfo=timezone.utc)
NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)


def _extract():
    return {"check": "grim", "mean": "5.20", "n": 10}


def _submit(client, name, item_id):
    posted = lease_and_submit(client, name, item_id, _extract(), MEAN_OK)
    assert posted.status_code == 200, posted.text
    return posted


def _draw(client, name):
    response = client.post("/api/assignments", headers=auth(name), json={})
    assert response.status_code == 200, response.text
    body = response.json()
    released = client.post(
        f"/api/assignments/{body['lease_id']}/release",
        headers=auth(name),
        json={"reason": "skip"},
    )
    assert released.status_code == 200, released.text
    session = client.app.state.Session()
    try:
        lease = session.get(Lease, body["lease_id"])
        lease.released_at = utcnow() - timedelta(hours=2)
        session.commit()
    finally:
        session.close()
    return body["item"]


def _paper_id(client, item_id: str) -> str:
    session = client.app.state.Session()
    try:
        return session.get(Item, item_id).paper_id
    finally:
        session.close()


def _contributor(session, login: str) -> Contributor:
    return session.scalar(select(Contributor).where(Contributor.github_login == login))


def test_frontier_defaults_and_trust_thresholds_stay_put(monkeypatch):
    monkeypatch.delenv("PUBLICPAPERS_CORPUS_OPEN_RATE", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_FRONTIER_ASSIGNMENT_RATE", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_ACTIVE_FRONTIER_SIZE", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_CLEAN_PASS_WEIGHT", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_FLAG_WEIGHT", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_TEST_ITEM_RATE", raising=False)
    settings = Settings()
    assert settings.corpus_open_rate == 0.05
    assert settings.frontier_assignment_rate == 0.75
    assert settings.active_frontier_size == 75
    assert settings.clean_pass_weight == CLEAN_PASS_WEIGHT == 3
    assert settings.flag_weight == FLAG_WEIGHT == 5
    assert settings.test_item_rate == 0.1
    assert AGREE_TO_QUEUE == 3
    established = touch_weight(
        github_created_at=OLD,
        now=NOW,
        test_correct=3,
        test_total=3,
        clustered=False,
    )
    young = touch_weight(
        github_created_at=NOW - timedelta(days=2),
        now=NOW,
        test_correct=3,
        test_total=3,
        clustered=False,
    )
    assert established == 1.0
    assert young < established


def test_backlog_keeps_corpus_open_rate_low(client):
    add_paper(client, doi="10.9/backlog", field="biology", texts=[("statistic", MEAN_OK)])
    session = client.app.state.Session()
    try:
        client.app.state.settings.corpus_open_rate = 0.35
        assert _effective_corpus_open_rate(session, client.app.state.settings) == 0.05
        client.app.state.settings.corpus_open_rate = 0.05
        assert _effective_corpus_open_rate(session, client.app.state.settings) == 0.05
        client.app.state.settings.corpus_open_rate = 0
        assert _effective_corpus_open_rate(session, client.app.state.settings) == 0
    finally:
        session.close()


def test_frontier_prefers_touched_papers_and_overlapping_items(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    settings.active_frontier_size = 75
    touched = add_paper(
        client,
        doi="10.9/frontier-touched",
        field="biology",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_OK + " Follow-up.")],
    )
    untouched = add_paper(
        client,
        doi="10.9/frontier-untouched",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )
    make_user(client, "seed-touch")
    _submit(client, "seed-touch", touched[0])
    make_user(client, "frontier-reader")
    client.put(
        "/api/me/preferences",
        headers=auth("frontier-reader"),
        json={"fields": ["biology"], "recency": "any", "kinds": ["statistic"]},
    )
    drawn = [_draw(client, "frontier-reader") for _ in range(12)]
    assert {item["id"] for item in drawn} <= set(touched)
    assert all(item["id"] != untouched[0] for item in drawn)
    # The item with a prior touch from another account is preferred while it is open.
    assert drawn[0]["id"] == touched[0]


def test_frontier_falls_back_to_unchecked_items_on_the_same_paper(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    items = add_paper(
        client,
        doi="10.9/frontier-unchecked",
        field="biology",
        texts=[("statistic", MEAN_OK), ("reference", "Jane Doe. Sleep study. 2014.")],
    )
    make_user(client, "first-check")
    _submit(client, "first-check", items[0])
    make_user(client, "same-paper")
    drawn = _draw(client, "same-paper")
    assert drawn["id"] == items[0]
    _submit(client, "same-paper", items[0])
    nxt = _draw(client, "same-paper")
    assert nxt["id"] == items[1]


def test_contributor_never_receives_an_item_already_submitted(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    items = add_paper(
        client,
        doi="10.9/frontier-own",
        field="biology",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_OK + " Second.")],
    )
    make_user(client, "owner-check")
    _submit(client, "owner-check", items[0])
    drawn = {_draw(client, "owner-check")["id"] for _ in range(6)}
    assert items[0] not in drawn
    assert drawn == {items[1]}


def test_frontier_respects_field_kind_and_year_preferences(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    bio = add_paper(
        client,
        doi="10.9/frontier-bio",
        field="biology",
        texts=[("statistic", MEAN_OK), ("reference", "Jane Doe. Sleep study. 2014.")],
    )
    math_ids = add_paper(
        client,
        doi="10.9/frontier-math",
        field="math",
        texts=[("statistic", MEAN_OK)],
    )
    session = client.app.state.Session()
    try:
        paper = session.get(Paper, _paper_id(client, math_ids[0]))
        paper.year = 2010
        session.commit()
    finally:
        session.close()
    make_user(client, "bio-seed")
    make_user(client, "math-seed")
    _submit(client, "bio-seed", bio[0])
    _submit(client, "math-seed", math_ids[0])

    make_user(client, "bio-only")
    client.put(
        "/api/me/preferences",
        headers=auth("bio-only"),
        json={"fields": ["biology"], "recency": "newer", "kinds": ["statistic"]},
    )
    drawn = [_draw(client, "bio-only") for _ in range(6)]
    assert {item["id"] for item in drawn} == {bio[0]}
    assert all(item["field"] == "biology" and item["kind"] == "statistic" for item in drawn)

    make_user(client, "ref-only-frontier")
    client.put(
        "/api/me/preferences",
        headers=auth("ref-only-frontier"),
        json={"fields": ["biology"], "recency": "any", "kinds": ["reference"]},
    )
    refs = [_draw(client, "ref-only-frontier") for _ in range(4)]
    assert {item["id"] for item in refs} == {bio[1]}

    make_user(client, "older-math")
    client.put(
        "/api/me/preferences",
        headers=auth("older-math"),
        json={"fields": ["math"], "recency": "older", "kinds": ["statistic"]},
    )
    older = [_draw(client, "older-math") for _ in range(4)]
    assert {item["id"] for item in older} == {math_ids[0]}


def test_frontier_size_one_prefers_the_paper_closer_to_finishing(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    settings.active_frontier_size = 1
    early = add_paper(
        client,
        doi="10.9/frontier-early",
        field="biology",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_OK + " Early.")],
    )
    late = add_paper(
        client,
        doi="10.9/frontier-late",
        field="biology",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_OK + " Late.")],
    )
    make_user(client, "progress-seed")
    _submit(client, "progress-seed", early[0])
    _submit(client, "progress-seed", late[0])
    session = client.app.state.Session()
    try:
        item = session.get(Item, late[0])
        item.confirmed_at = utcnow()
        session.commit()
    finally:
        session.close()
    make_user(client, "progress-reader")
    drawn = {_draw(client, "progress-reader")["id"] for _ in range(6)}
    assert drawn <= set(late)
    assert drawn.isdisjoint(set(early))


def test_frontier_choice_is_random_across_papers(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    papers = []
    make_user(client, "multi-seed")
    for index in range(6):
        item_id = add_paper(
            client,
            doi=f"10.9/frontier-rand-{index}",
            field="biology",
            texts=[("statistic", MEAN_OK)],
        )[0]
        _submit(client, "multi-seed", item_id)
        papers.append(item_id)
    make_user(client, "rand-reader")
    seen = {_draw(client, "rand-reader")["id"] for _ in range(24)}
    assert len(seen) >= 2
    assert seen <= set(papers)


def test_quarter_of_draws_stay_on_the_general_pool(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    touched = add_paper(
        client,
        doi="10.9/frontier-mix-touched",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    untouched = [
        add_paper(
            client,
            doi=f"10.9/frontier-mix-open-{index}",
            field="biology",
            texts=[("statistic", MEAN_OK)],
        )[0]
        for index in range(4)
    ]
    make_user(client, "mix-seed")
    _submit(client, "mix-seed", touched)
    make_user(client, "mix-reader")

    settings.frontier_assignment_rate = 1.0
    frontier_seen = {_draw(client, "mix-reader")["id"] for _ in range(6)}
    assert frontier_seen == {touched}

    settings.frontier_assignment_rate = 0.0
    pool_seen = {_draw(client, "mix-reader")["id"] for _ in range(24)}
    assert pool_seen & set(untouched)


def test_exhausted_frontier_falls_back_to_the_general_pool(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    touched = add_paper(
        client,
        doi="10.9/frontier-done",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    other = add_paper(
        client,
        doi="10.9/frontier-other-field",
        field="math",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "done-seed")
    _submit(client, "done-seed", touched)
    make_user(client, "math-fallback")
    client.put(
        "/api/me/preferences",
        headers=auth("math-fallback"),
        json={"fields": ["math"], "recency": "any"},
    )
    drawn = _draw(client, "math-fallback")
    assert drawn["id"] == other

    make_user(client, "done-seed")
    session = client.app.state.Session()
    try:
        person = _contributor(session, "done-seed")
        item = _choose_frontier_item(session, person, settings, utcnow())
        assert item is None
    finally:
        session.close()


def test_empty_pool_still_opens_a_corpus_paper(client):
    from publicpapers.corpus.materialize import corpus_storage
    from publicpapers.models import CorpusPaper
    from tests.test_corpus import ARTICLE

    settings = client.app.state.settings
    settings.corpus_open_rate = 0.05
    settings.frontier_assignment_rate = 0.75
    storage = corpus_storage(settings)
    storage.put_bytes("corpus/xml/PMC4242.xml", ARTICLE, "application/xml")
    now = utcnow()
    session = client.app.state.Session()
    session.add(
        CorpusPaper(
            id="corpus-frontier-open",
            pmcid="PMC4242",
            doi="10.1000/example.frontier",
            title="Example study of a treated group",
            year=2020,
            field="biology",
            license="CC BY 4.0",
            license_code="cc-by",
            redistributable=True,
            source="europepmc",
            source_url="https://europepmc.org/articles/PMC4242",
            xml_url="https://www.ebi.ac.uk/europepmc/webservices/rest/PMC4242/fullTextXML",
            xml_key="corpus/xml/PMC4242.xml",
            has_tables=True,
            has_supplementary=True,
            has_statistics=True,
            n_refs=1,
            checkable=True,
            rich=True,
            priority=9,
            status="indexed",
            sample_key=10,
            era="newer",
            retracted=False,
            created_at=now,
            updated_at=now,
        )
    )
    session.commit()
    session.close()
    make_user(client, "corpus-frontier")
    assigned = client.post("/api/assignments", headers=auth("corpus-frontier"), json={})
    assert assigned.status_code == 200, assigned.text
    session = client.app.state.Session()
    try:
        stored = session.get(CorpusPaper, "corpus-frontier-open")
        assert stored.status == "parsed"
        assert stored.paper_id
    finally:
        session.close()


def test_frontier_queries_stay_bounded(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    item_id = add_paper(
        client,
        doi="10.9/frontier-bound",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "bound-seed")
    _submit(client, "bound-seed", item_id)
    make_user(client, "bound-reader")
    engine = client.app.state.engine
    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    try:
        drawn = _draw(client, "bound-reader")
    finally:
        event.remove(engine, "before_cursor_execute", before)
    assert drawn["id"] == item_id
    frontier_sql = [
        statement
        for statement in seen
        if "FROM submissions" in statement and "touched_at" in statement.lower()
    ]
    assert frontier_sql
    assert all("LIMIT" in statement.upper() for statement in frontier_sql)
    # SQLAlchemy may emit OFFSET 0 with LIMIT. A pool walk would use a large offset.
    for statement in frontier_sql:
        upper = statement.upper()
        if "OFFSET" in upper:
            assert "OFFSET ?" in upper or "OFFSET 0" in upper


def test_frontier_indexes_build_concurrently_without_blocking_writers(client):
    engine = client.app.state.engine
    init_db(engine)
    if engine.dialect.name != "postgresql":
        session = client.app.state.Session()
        try:
            names = {
                row[0]
                for row in session.execute(text("SELECT name FROM sqlite_master WHERE type = 'index'"))
            }
        finally:
            session.close()
        assert "ix_submissions_live_touched_at" in names
        assert "ix_items_paper_open" in names
        return

    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS ix_submissions_live_touched_at"))
        conn.execute(text("DROP INDEX IF EXISTS ix_items_paper_open"))
        conn.execute(
            text(
                """
                INSERT INTO papers (
                  id, title, authors, year, field, source, public, content_hash,
                  storage_key, byte_size, retracted, created_at
                )
                SELECT
                  lpad(i::text, 36, 'p'),
                  'Paper ' || i,
                  '[]'::json,
                  2020,
                  'biology',
                  'pmc_oa',
                  true,
                  'sha256:frontier',
                  '',
                  1,
                  false,
                  NOW()
                FROM generate_series(1, 200) AS s(i)
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO items (
                  id, paper_id, kind, position, text, is_hidden_test, supporter_count,
                  needs_text_repair, sample_key
                )
                SELECT
                  lpad(i::text, 36, 'i'),
                  lpad(((i % 200) + 1)::text, 36, 'p'),
                  'statistic',
                  i,
                  'mean 5.20 n 10',
                  false,
                  0,
                  false,
                  i
                FROM generate_series(1, 4000) AS s(i)
                """
            )
        )

    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    try:
        init_db(engine)
    finally:
        event.remove(engine, "before_cursor_execute", before)
    created = [
        statement
        for statement in seen
        if "CREATE INDEX" in statement.upper()
        and (
            "ix_submissions_live_touched_at" in statement
            or "ix_items_paper_open" in statement
        )
    ]
    assert created
    assert all("CONCURRENTLY" in statement.upper() for statement in created)
    with engine.connect() as conn:
        for name in ("ix_submissions_live_touched_at", "ix_items_paper_open"):
            valid = conn.execute(
                text(
                    """
                    SELECT idx.indisvalid
                    FROM pg_class AS rel
                    JOIN pg_index AS idx ON idx.indexrelid = rel.oid
                    WHERE rel.relname = :name
                    """
                ),
                {"name": name},
            ).scalar()
            assert valid is True


def test_second_boot_does_not_rebuild_frontier_indexes(client):
    engine = client.app.state.engine
    init_db(engine)
    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    try:
        init_db(engine)
    finally:
        event.remove(engine, "before_cursor_execute", before)
    created = [
        statement
        for statement in seen
        if "CREATE INDEX" in statement.upper()
        and (
            "ix_submissions_live_touched_at" in statement
            or "ix_items_paper_open" in statement
        )
    ]
    assert created == []
