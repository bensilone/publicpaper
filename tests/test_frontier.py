"""Active working cohort assignment and the lower corpus open rate."""

import threading
from datetime import datetime, timedelta, timezone

from sqlalchemy import event, select, text

from publicpapers.config import CLEAN_PASS_WEIGHT, FLAG_WEIGHT, Settings
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.discovery import AGREE_TO_QUEUE
from publicpapers.models import Contributor, Item, Lease, Paper, Submission
from publicpapers.scoring import touch_weight
from publicpapers.service import (
    _active_cohort_paper_ids,
    _choose_frontier_item,
    _effective_corpus_open_rate,
    new_id,
    reset_frontier_cache,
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
    monkeypatch.delenv("PUBLICPAPERS_FRONTIER_CACHE_TTL_SECONDS", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_MAX_OPEN_PAPERS", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_CLEAN_PASS_WEIGHT", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_FLAG_WEIGHT", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_MIN_MODEL_FAMILIES", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_DISCOVERY_RATE", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_CITATION_ASSIGNMENT_RATE", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_TEST_ITEM_RATE", raising=False)
    settings = Settings()
    assert settings.corpus_open_rate == 0.05
    assert settings.frontier_assignment_rate == 1.0
    assert settings.active_frontier_size == 25
    assert settings.frontier_cache_ttl_seconds == 60.0
    assert settings.max_open_papers == 2000
    assert settings.clean_pass_weight == CLEAN_PASS_WEIGHT == 3
    assert settings.flag_weight == FLAG_WEIGHT == 4
    assert settings.min_model_families == 2
    assert settings.discovery_rate == 0.30
    assert settings.citation_assignment_rate == 0.20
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
    settings.active_frontier_size = 100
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
        texts=[
            ("statistic", MEAN_OK),
            ("statistic", MEAN_OK + " Early."),
            ("statistic", MEAN_OK + " Early later."),
            ("statistic", MEAN_OK + " Early last."),
        ],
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


def test_ordinary_draws_stay_on_the_cohort_until_the_rate_is_lowered(client):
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
    still_open = {_draw(client, "mix-reader")["id"] for _ in range(6)}
    assert still_open == {touched}
    _submit(client, "mix-reader", touched)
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
    settings.frontier_assignment_rate = 1.0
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
    assert all("corpus_papers" not in statement.lower() for statement in seen)
    cohort_sql = [
        statement
        for statement in seen
        if "FROM submissions" in statement or "FROM items" in statement
    ]
    assert cohort_sql
    assert any("GROUP BY" in statement.upper() for statement in cohort_sql)
    # SQLAlchemy may emit OFFSET 0 with LIMIT. A pool walk would use a large offset.
    for statement in seen:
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


def _seed_touch(client, login: str, item_id: str, model: str = "cohort-seed") -> None:
    session = client.app.state.Session()
    try:
        person = _contributor(session, login)
        now = utcnow()
        lease = Lease(
            id=new_id(),
            contributor_id=person.id,
            item_id=item_id,
            created_at=now,
            expires_at=now + timedelta(minutes=30),
            submitted_at=now,
        )
        session.add(lease)
        session.flush()
        session.add(
            Submission(
                id=new_id(),
                contributor_id=person.id,
                item_id=item_id,
                lease_id=lease.id,
                model=model,
                quote=MEAN_OK,
                extraction={"check": "grim", "mean": "5.20", "n": 10},
                bot_label="consistent",
                server_label="consistent",
                server_evidence={},
                fingerprint=new_id(),
                in_confirmed_result=False,
                created_at=now,
                touched_at=now,
            )
        )
        session.commit()
    finally:
        session.close()


def _close_paper(client, item_id: str) -> None:
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        paper = session.get(Paper, item.paper_id)
        now = utcnow()
        paper.confirmed_at = now
        for row in session.scalars(select(Item).where(Item.paper_id == paper.id)):
            row.confirmed_at = now
        session.commit()
    finally:
        session.close()


def _confirm_item(client, item_id: str) -> None:
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        item.confirmed_at = utcnow()
        session.commit()
    finally:
        session.close()


def test_cohort_size_reads_the_environment(monkeypatch):
    monkeypatch.setenv("PUBLICPAPERS_ACTIVE_FRONTIER_SIZE", "140")
    monkeypatch.setenv("PUBLICPAPERS_FRONTIER_ASSIGNMENT_RATE", "1.0")
    settings = Settings()
    assert settings.active_frontier_size == 140
    assert settings.frontier_assignment_rate == 1.0


def test_ordinary_draws_stay_inside_the_hundred_paper_cohort(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    settings.active_frontier_size = 100
    make_user(client, "cohort-seed")
    cohort_items: list[str] = []
    for index in range(100):
        items = add_paper(
            client,
            doi=f"10.9/cohort-keep-{index}",
            field="biology",
            texts=[("statistic", MEAN_OK), ("statistic", MEAN_OK + " Follow-up.")],
        )
        _seed_touch(client, "cohort-seed", items[0])
        _confirm_item(client, items[0])
        cohort_items.extend(items)
    outside_items: list[str] = []
    for index in range(8):
        items = add_paper(
            client,
            doi=f"10.9/cohort-wait-{index}",
            field="biology",
            texts=[
                ("statistic", MEAN_OK),
                ("statistic", MEAN_OK + " Wait."),
                ("statistic", MEAN_OK + " Later."),
            ],
        )
        _seed_touch(client, "cohort-seed", items[0])
        outside_items.extend(items)
    make_user(client, "cohort-reader")
    session = client.app.state.Session()
    try:
        cohort_ids = set(_active_cohort_paper_ids(session, settings))
        assert len(cohort_ids) == 100
        outside_papers = {_paper_id(client, item_id) for item_id in outside_items}
        assert cohort_ids.isdisjoint(outside_papers)
    finally:
        session.close()
    drawn = [_draw(client, "cohort-reader") for _ in range(20)]
    drawn_ids = {item["id"] for item in drawn}
    assert drawn_ids <= set(cohort_items)
    assert drawn_ids.isdisjoint(set(outside_items))


def test_cohort_choice_is_random_across_eligible_papers(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    settings.active_frontier_size = 100
    make_user(client, "cohort-rand-seed")
    papers = []
    for index in range(6):
        item_id = add_paper(
            client,
            doi=f"10.9/cohort-rand-{index}",
            field="biology",
            texts=[("statistic", MEAN_OK)],
        )[0]
        _seed_touch(client, "cohort-rand-seed", item_id)
        papers.append(item_id)
    make_user(client, "cohort-rand-reader")
    seen = {_draw(client, "cohort-rand-reader")["id"] for _ in range(24)}
    assert len(seen) >= 2
    assert seen <= set(papers)


def test_exhausted_cohort_falls_back_instead_of_returning_no_items(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    settings.active_frontier_size = 1
    cohort = add_paper(
        client,
        doi="10.9/cohort-exhausted",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    outside = add_paper(
        client,
        doi="10.9/cohort-fallback-open",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "exhaust-seed")
    _seed_touch(client, "exhaust-seed", cohort)
    make_user(client, "exhaust-reader")
    first = _draw(client, "exhaust-reader")
    assert first["id"] == cohort
    _submit(client, "exhaust-reader", cohort)
    nxt = _draw(client, "exhaust-reader")
    assert nxt["id"] == outside


def test_cohort_falls_back_when_field_or_kind_preferences_miss(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    settings.active_frontier_size = 1
    bio = add_paper(
        client,
        doi="10.9/cohort-bio-only",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    math_ids = add_paper(
        client,
        doi="10.9/cohort-math-fallback",
        field="math",
        texts=[("statistic", MEAN_OK)],
    )
    ref_ids = add_paper(
        client,
        doi="10.9/cohort-ref-fallback",
        field="biology",
        texts=[("reference", "Jane Doe. Sleep study. 2014.")],
    )
    make_user(client, "pref-seed")
    _seed_touch(client, "pref-seed", bio)
    make_user(client, "math-cohort")
    client.put(
        "/api/me/preferences",
        headers=auth("math-cohort"),
        json={"fields": ["math"], "recency": "any", "kinds": ["statistic"]},
    )
    drawn = _draw(client, "math-cohort")
    assert drawn["id"] == math_ids[0]

    make_user(client, "ref-cohort")
    client.put(
        "/api/me/preferences",
        headers=auth("ref-cohort"),
        json={"fields": ["biology"], "recency": "any", "kinds": ["reference"]},
    )
    refs = _draw(client, "ref-cohort")
    assert refs["id"] == ref_ids[0]


def test_leased_cohort_items_fall_back_for_this_account(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    settings.active_frontier_size = 1
    settings.max_leases_per_item = 1
    cohort = add_paper(
        client,
        doi="10.9/cohort-leased",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    outside = add_paper(
        client,
        doi="10.9/cohort-lease-fallback",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "lease-seed")
    _seed_touch(client, "lease-seed", cohort)
    make_user(client, "lease-holder")
    held = client.post("/api/assignments", headers=auth("lease-holder"), json={})
    assert held.status_code == 200, held.text
    assert held.json()["item"]["id"] == cohort
    make_user(client, "lease-waiter")
    drawn = _draw(client, "lease-waiter")
    assert drawn["id"] == outside


def test_finished_cohort_paper_is_replaced_by_the_next_progressed_paper(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    settings.active_frontier_size = 2
    make_user(client, "replenish-seed")
    make_user(client, "replenish-seed-b")
    papers = []
    for index in range(3):
        items = add_paper(
            client,
            doi=f"10.9/cohort-replenish-{index}",
            field="biology",
            texts=[
                ("statistic", MEAN_OK),
                ("statistic", MEAN_OK + " Next."),
                ("statistic", MEAN_OK + " Later."),
                ("statistic", MEAN_OK + " Last."),
            ],
        )
        _seed_touch(client, "replenish-seed", items[0])
        papers.append(items)
    _confirm_item(client, papers[0][0])
    _confirm_item(client, papers[0][1])
    _confirm_item(client, papers[0][2])
    _confirm_item(client, papers[1][0])
    _confirm_item(client, papers[1][1])
    _seed_touch(client, "replenish-seed-b", papers[1][2])
    session = client.app.state.Session()
    try:
        before = _active_cohort_paper_ids(session, settings)
        assert _paper_id(client, papers[0][0]) in before
        assert len(before) == 2
        waiting = _paper_id(client, papers[2][0])
        assert waiting not in before
    finally:
        session.close()
    _close_paper(client, papers[0][0])
    session = client.app.state.Session()
    try:
        after = _active_cohort_paper_ids(session, settings)
        assert _paper_id(client, papers[0][0]) not in after
        assert _paper_id(client, papers[1][0]) in after
        assert _paper_id(client, papers[2][0]) in after
        assert len(after) == 2
    finally:
        session.close()
    make_user(client, "replenish-reader")
    drawn = {_draw(client, "replenish-reader")["id"] for _ in range(12)}
    assert drawn <= set(papers[1] + papers[2])
    assert drawn.isdisjoint(set(papers[0]))


def _seed_touches(client, item_id: str, count: int, *, prefix: str, model: str = "grok-3") -> None:
    for index in range(count):
        login = f"{prefix}-{index}"
        make_user(client, login)
        _seed_touch(client, login, item_id, model=model)


def test_frontier_prefers_three_touch_items_over_unchecked(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    items = add_paper(
        client,
        doi="10.9/frontier-three-touch",
        field="biology",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_OK + " Unchecked.")],
    )
    _seed_touches(client, items[0], 3, prefix="three-seed")
    make_user(client, "three-reader")
    drawn = [_draw(client, "three-reader")["id"] for _ in range(8)]
    assert drawn == [items[0]] * 8


def test_frontier_keeps_six_touch_items_ahead_of_unchecked(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    items = add_paper(
        client,
        doi="10.9/frontier-six-touch",
        field="biology",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_OK + " Unchecked.")],
    )
    _seed_touches(client, items[0], 6, prefix="six-seed")
    make_user(client, "six-reader")
    drawn = {_draw(client, "six-reader")["id"] for _ in range(6)}
    assert drawn == {items[0]}


def test_frontier_parks_heavily_touched_items_behind_unchecked(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    items = add_paper(
        client,
        doi="10.9/frontier-seven-touch",
        field="biology",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_OK + " Unchecked.")],
    )
    _seed_touches(client, items[0], 7, prefix="seven-seed")
    make_user(client, "seven-reader")
    drawn = {_draw(client, "seven-reader")["id"] for _ in range(6)}
    assert drawn == {items[1]}


def test_frontier_routes_missing_model_family_to_ready_items(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    grok_ready = add_paper(
        client,
        doi="10.9/frontier-grok-ready",
        field="biology",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_OK + " Unchecked.")],
    )
    already_claude = add_paper(
        client,
        doi="10.9/frontier-already-claude",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    warmup = add_paper(
        client,
        doi="10.9/frontier-claude-warmup",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    _seed_touches(client, grok_ready[0], 2, prefix="grok-ready", model="grok-3")
    make_user(client, "claude-seed")
    _seed_touch(client, "claude-seed", already_claude, model="claude-sonnet-4")
    make_user(client, "claude-reader")
    posted = lease_and_submit(
        client,
        "claude-reader",
        warmup,
        _extract(),
        MEAN_OK,
        model="claude-sonnet-4",
    )
    assert posted.status_code == 200, posted.text
    drawn = [_draw(client, "claude-reader")["id"] for _ in range(8)]
    assert drawn == [grok_ready[0]] * 8
    assert grok_ready[1] not in drawn
    assert already_claude not in drawn


def test_frontier_prefers_more_touches_when_family_is_missing(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    two_touch = add_paper(
        client,
        doi="10.9/frontier-missing-two",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    one_touch = add_paper(
        client,
        doi="10.9/frontier-missing-one",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    warmup = add_paper(
        client,
        doi="10.9/frontier-missing-warmup",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    _seed_touches(client, two_touch, 2, prefix="missing-two", model="grok-3")
    _seed_touches(client, one_touch, 1, prefix="missing-one", model="grok-3")
    make_user(client, "chatgpt-reader")
    posted = lease_and_submit(
        client,
        "chatgpt-reader",
        warmup,
        _extract(),
        MEAN_OK,
        model="gpt-5",
    )
    assert posted.status_code == 200, posted.text
    drawn = {_draw(client, "chatgpt-reader")["id"] for _ in range(8)}
    assert drawn == {two_touch}


def test_frontier_family_choice_stays_random_across_ready_items(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    warmup = add_paper(
        client,
        doi="10.9/frontier-family-rand-warmup",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    ready = []
    for index in range(6):
        item_id = add_paper(
            client,
            doi=f"10.9/frontier-family-rand-{index}",
            field="biology",
            texts=[("statistic", MEAN_OK)],
        )[0]
        _seed_touches(client, item_id, 2, prefix=f"family-rand-{index}", model="grok-3")
        ready.append(item_id)
    make_user(client, "family-rand-reader")
    posted = lease_and_submit(
        client,
        "family-rand-reader",
        warmup,
        _extract(),
        MEAN_OK,
        model="claude-opus-4",
    )
    assert posted.status_code == 200, posted.text
    seen = {_draw(client, "family-rand-reader")["id"] for _ in range(24)}
    assert len(seen) >= 2
    assert seen <= set(ready)


def test_frontier_family_lookup_stays_batched(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    item_id = add_paper(
        client,
        doi="10.9/frontier-family-bound",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    warmup = add_paper(
        client,
        doi="10.9/frontier-family-bound-warmup",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    _seed_touches(client, item_id, 2, prefix="family-bound", model="grok-3")
    make_user(client, "family-bound-reader")
    posted = lease_and_submit(
        client,
        "family-bound-reader",
        warmup,
        _extract(),
        MEAN_OK,
        model="claude-sonnet-4",
    )
    assert posted.status_code == 200, posted.text
    engine = client.app.state.engine
    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    try:
        drawn = _draw(client, "family-bound-reader")
    finally:
        event.remove(engine, "before_cursor_execute", before)
    assert drawn["id"] == item_id
    assert all("corpus_papers" not in statement.lower() for statement in seen)
    family_sql = [
        statement
        for statement in seen
        if "FROM submissions" in statement and "submissions.model" in statement
    ]
    assert family_sql
    assert all(" IN (" in statement.upper() or "contributor_id" in statement.lower() for statement in family_sql)
    item_family_sql = [
        statement
        for statement in family_sql
        if "item_id" in statement.lower() and " IN (" in statement.upper()
    ]
    assert item_family_sql
    assert len(item_family_sql) <= 2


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


def _enable_frontier_cache(client, ttl: float = 60.0) -> None:
    client.app.state.settings.frontier_cache_ttl_seconds = ttl
    reset_frontier_cache()


def _progress_calls(monkeypatch) -> list[int]:
    from publicpapers import service as service_mod

    calls = {"n": 0}
    original = service_mod._open_paper_progress

    def wrapped(session, settings=None):
        calls["n"] += 1
        return original(session, settings)

    monkeypatch.setattr(service_mod, "_open_paper_progress", wrapped)
    return calls


def test_frontier_cache_hit_skips_the_progress_aggregates(client, monkeypatch):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.active_frontier_size = 25
    _enable_frontier_cache(client, 60.0)
    item_id = add_paper(
        client,
        doi="10.9/frontier-cache-hit",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "cache-hit-seed")
    _seed_touch(client, "cache-hit-seed", item_id)
    calls = _progress_calls(monkeypatch)
    session = client.app.state.Session()
    try:
        first = _active_cohort_paper_ids(session, settings)
        second = _active_cohort_paper_ids(session, settings)
    finally:
        session.close()
    assert first
    assert second == first
    assert calls["n"] == 0
    second.append("mutated")
    session = client.app.state.Session()
    try:
        third = _active_cohort_paper_ids(session, settings)
    finally:
        session.close()
    assert third == first
    assert "mutated" not in third
    assert calls["n"] == 0


def test_frontier_cache_expires_after_ttl(client, monkeypatch):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.active_frontier_size = 25
    _enable_frontier_cache(client, 60.0)
    first_item = add_paper(
        client,
        doi="10.9/frontier-cache-ttl-a",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "cache-ttl-seed")
    _seed_touch(client, "cache-ttl-seed", first_item)
    clock = {"now": 1_000.0}

    def fake_monotonic():
        return clock["now"]

    monkeypatch.setattr("publicpapers.service.time.monotonic", fake_monotonic)
    session = client.app.state.Session()
    try:
        before = _active_cohort_paper_ids(session, settings)
    finally:
        session.close()
    second_item = add_paper(
        client,
        doi="10.9/frontier-cache-ttl-b",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    _seed_touch(client, "cache-ttl-seed", second_item)
    session = client.app.state.Session()
    try:
        stale = _active_cohort_paper_ids(session, settings)
    finally:
        session.close()
    assert stale == before
    clock["now"] = 1_060.0
    from publicpapers.service import refresh_assignment_cohort_cache

    session = client.app.state.Session()
    try:
        refresh_assignment_cohort_cache(session, settings)
        session.commit()
        after = _active_cohort_paper_ids(session, settings)
    finally:
        session.close()
    assert _paper_id(client, first_item) in after
    assert _paper_id(client, second_item) in after
    assert len(after) == 2


def test_frontier_cache_is_isolated_per_bind(client, tmp_path):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.active_frontier_size = 25
    _enable_frontier_cache(client, 60.0)
    item_id = add_paper(
        client,
        doi="10.9/frontier-cache-bind-a",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "cache-bind-seed")
    _seed_touch(client, "cache-bind-seed", item_id)
    session = client.app.state.Session()
    try:
        first = _active_cohort_paper_ids(session, settings)
    finally:
        session.close()
    assert first == [_paper_id(client, item_id)]

    other_url = f"sqlite+pysqlite:///{tmp_path / 'other-frontier.db'}"
    other_engine = make_engine(other_url)
    init_db(other_engine)
    OtherSession = make_session_factory(other_engine)
    other = OtherSession()
    try:
        paper = Paper(
            id=new_id(),
            pmcid=None,
            doi="10.9/frontier-cache-bind-b",
            title="Other bind paper",
            authors=["Ada Smith"],
            year=2019,
            field="biology",
            source="pmc_oa",
            public=True,
            content_hash="sha256:test",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        other.add(paper)
        other.flush()
        item = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="statistic",
            position=0,
            text=MEAN_OK,
            is_hidden_test=False,
        )
        other.add(item)
        other.flush()
        person = Contributor(
            id=new_id(),
            github_id="other-bind",
            github_login="other-bind",
            github_created_at=OLD,
            created_at=utcnow(),
        )
        other.add(person)
        other.flush()
        now = utcnow()
        lease = Lease(
            id=new_id(),
            contributor_id=person.id,
            item_id=item.id,
            created_at=now,
            expires_at=now + timedelta(minutes=30),
            submitted_at=now,
        )
        other.add(lease)
        other.flush()
        other.add(
            Submission(
                id=new_id(),
                contributor_id=person.id,
                item_id=item.id,
                lease_id=lease.id,
                model="cohort-seed",
                quote=MEAN_OK,
                extraction={"check": "grim", "mean": "5.20", "n": 10},
                bot_label="consistent",
                server_label="consistent",
                server_evidence={},
                fingerprint=new_id(),
                in_confirmed_result=False,
                created_at=now,
                touched_at=now,
            )
        )
        other.commit()
        other_ids = _active_cohort_paper_ids(other, settings)
        assert other_ids == [paper.id]
        assert other_ids != first
    finally:
        other.close()
        other_engine.dispose()

    session = client.app.state.Session()
    try:
        again = _active_cohort_paper_ids(session, settings)
    finally:
        session.close()
    assert again == first


def test_frontier_cache_disabled_when_ttl_is_not_positive(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.active_frontier_size = 25
    first_item = add_paper(
        client,
        doi="10.9/frontier-cache-off-a",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "cache-off-seed")
    _seed_touch(client, "cache-off-seed", first_item)
    for ttl in (0, -1):
        settings.frontier_cache_ttl_seconds = ttl
        reset_frontier_cache()
        session = client.app.state.Session()
        try:
            before = _active_cohort_paper_ids(session, settings)
        finally:
            session.close()
        extra = add_paper(
            client,
            doi=f"10.9/frontier-cache-off-{ttl}",
            field="biology",
            texts=[("statistic", MEAN_OK)],
        )[0]
        _seed_touch(client, "cache-off-seed", extra)
        session = client.app.state.Session()
        try:
            after = _active_cohort_paper_ids(session, settings)
        finally:
            session.close()
        assert _paper_id(client, extra) in after
        assert len(after) == len(before) + 1


def test_frontier_cache_single_flight_fills_once(client, monkeypatch):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.active_frontier_size = 25
    _enable_frontier_cache(client, 60.0)
    item_id = add_paper(
        client,
        doi="10.9/frontier-cache-flight",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "cache-flight-seed")
    _seed_touch(client, "cache-flight-seed", item_id)

    from publicpapers import service as service_mod

    started = threading.Event()
    release = threading.Event()
    calls = {"n": 0}
    original = service_mod._open_paper_progress

    def slow(session, settings=None):
        calls["n"] += 1
        started.set()
        assert release.wait(timeout=5)
        return original(session, settings)

    monkeypatch.setattr(service_mod, "_open_paper_progress", slow)
    results: list[list[str]] = []
    errors: list[BaseException] = []

    def worker():
        session = client.app.state.Session()
        try:
            results.append(_active_cohort_paper_ids(session, settings))
        except BaseException as exc:
            errors.append(exc)
        finally:
            session.close()

    first = threading.Thread(target=worker)
    second = threading.Thread(target=worker)
    first.start()
    second.start()
    first.join(timeout=5)
    second.join(timeout=5)
    assert errors == []
    assert len(results) == 2
    assert results[0] == results[1]
    assert calls["n"] == 0
    assert not started.is_set()
    release.set()


def test_frontier_cache_key_includes_frontier_size(client, monkeypatch):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    _enable_frontier_cache(client, 60.0)
    make_user(client, "cache-size-seed")
    for index in range(3):
        item_id = add_paper(
            client,
            doi=f"10.9/frontier-cache-size-{index}",
            field="biology",
            texts=[("statistic", MEAN_OK)],
        )[0]
        _seed_touch(client, "cache-size-seed", item_id)
    calls = _progress_calls(monkeypatch)
    settings.active_frontier_size = 1
    session = client.app.state.Session()
    try:
        small = _active_cohort_paper_ids(session, settings)
        settings.active_frontier_size = 3
        large = _active_cohort_paper_ids(session, settings)
        again = _active_cohort_paper_ids(session, settings)
    finally:
        session.close()
    assert len(small) == 1
    assert len(large) == 3
    assert again == large
    assert calls["n"] == 0
