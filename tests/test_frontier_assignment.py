"""Finish-first assignment from the stored frontier table."""

from datetime import timedelta

from sqlalchemy import event, select, text

from publicpapers.config import CLEAN_PASS_WEIGHT, FLAG_WEIGHT, Settings
from publicpapers.frontier import (
    finish_band,
    frontier_table_ready,
    open_paper_cap_reached,
    refresh_assignment_frontier,
    refresh_assignment_frontier_safe,
)
from publicpapers.models import AssignmentFrontier, AssignmentFrontierState, Item, Paper
from publicpapers.service import utcnow
from tests.test_api import MEAN_OK, add_paper, auth, make_user
from tests.test_frontier import _draw, _paper_id, _seed_touch, _submit, refresh_frontier


def test_frontier_assignment_defaults(monkeypatch):
    monkeypatch.delenv("PUBLICPAPERS_FRONTIER_ASSIGNMENT", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_FRONTIER_RANDOM_SHARE", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_OPEN_PAPER_CAP", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_CLEAN_PASS_WEIGHT", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_FLAG_WEIGHT", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_MIN_MODEL_FAMILIES", raising=False)
    settings = Settings()
    assert settings.frontier_assignment is True
    assert settings.frontier_random_share == 0.20
    assert settings.open_paper_cap == 0
    assert settings.frontier_table_size == 2000
    assert settings.clean_pass_weight == CLEAN_PASS_WEIGHT == 3
    assert settings.flag_weight == FLAG_WEIGHT == 4
    assert settings.min_model_families == 2
    assert settings.test_item_rate == 0.1


def test_refresh_ranks_near_finish_and_second_family_papers(client):
    settings = client.app.state.settings
    close = add_paper(
        client,
        doi="10.9/frontier-close",
        field="biology",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_OK + " Close.")],
    )
    far = add_paper(
        client,
        doi="10.9/frontier-far",
        field="biology",
        texts=[("statistic", MEAN_OK)] + [("statistic", MEAN_OK + f" Far {index}.") for index in range(12)],
    )
    family = add_paper(
        client,
        doi="10.9/frontier-family",
        field="biology",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_OK + " Family.")],
    )
    make_user(client, "rank-seed")
    _submit(client, "rank-seed", close[0])
    session = client.app.state.Session()
    try:
        item = session.get(Item, close[0])
        item.confirmed_at = utcnow()
        session.commit()
    finally:
        session.close()
    _seed_touch(client, "rank-seed", far[0], model="grok-3")
    _seed_touch(client, "rank-seed", family[0], model="grok-3")
    session = client.app.state.Session()
    try:
        result = refresh_assignment_frontier(session, settings)
        session.commit()
        assert result["in_progress_count"] == 3
        rows = {
            row.paper_id: row
            for row in session.scalars(select(AssignmentFrontier))
        }
        close_id = _paper_id(client, close[0])
        far_id = _paper_id(client, far[0])
        family_id = _paper_id(client, family[0])
        assert rows[close_id].band == 0
        assert rows[family_id].needs_second_family is True
        assert rows[family_id].band == 0
        assert rows[far_id].band >= rows[close_id].band
        state = session.get(AssignmentFrontierState, "current")
        assert state is not None
        assert state.in_progress_count == 3
        assert state.paper_count == 3
    finally:
        session.close()


def test_refresh_skips_private_calibration_and_confirmed_papers(client):
    settings = client.app.state.settings
    public_item = add_paper(
        client,
        doi="10.9/frontier-public",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    hidden = add_paper(
        client,
        doi="10.9/frontier-hidden-paper",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    calib = add_paper(
        client,
        doi="10.9/frontier-calib",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    done = add_paper(
        client,
        doi="10.9/frontier-done-paper",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "elig-seed")
    for item_id in (public_item, hidden, calib, done):
        _seed_touch(client, "elig-seed", item_id)
    session = client.app.state.Session()
    try:
        session.get(Paper, _paper_id(client, hidden)).public = False
        session.get(Paper, _paper_id(client, calib)).source = "calibration"
        session.get(Paper, _paper_id(client, done)).confirmed_at = utcnow()
        session.commit()
        refresh_assignment_frontier(session, settings)
        session.commit()
        ids = {row.paper_id for row in session.scalars(select(AssignmentFrontier))}
        assert ids == {_paper_id(client, public_item)}
    finally:
        session.close()


def test_failed_refresh_keeps_the_previous_table(client, monkeypatch):
    settings = client.app.state.settings
    item_id = add_paper(
        client,
        doi="10.9/frontier-keep",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "keep-seed")
    _seed_touch(client, "keep-seed", item_id)
    session = client.app.state.Session()
    try:
        refresh_assignment_frontier(session, settings)
        session.commit()
        before = session.get(AssignmentFrontierState, "current")
        generation = before.generation
        paper_ids = {row.paper_id for row in session.scalars(select(AssignmentFrontier))}
    finally:
        session.close()

    def boom(*_args, **_kwargs):
        raise RuntimeError("refresh failed")

    monkeypatch.setattr("publicpapers.frontier._in_progress_paper_ids", boom)
    session = client.app.state.Session()
    try:
        assert refresh_assignment_frontier_safe(session, settings) is None
        state = session.get(AssignmentFrontierState, "current")
        assert state.generation == generation
        assert {row.paper_id for row in session.scalars(select(AssignmentFrontier))} == paper_ids
    finally:
        session.close()


def test_band_selection_prefers_the_closest_band(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    settings.active_frontier_size = 25
    close = add_paper(
        client,
        doi="10.9/band-close",
        field="biology",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_OK + " Left.")],
    )
    far = add_paper(
        client,
        doi="10.9/band-far",
        field="biology",
        texts=[("statistic", MEAN_OK)] + [("reference", f"Ref {index}. Title. 2014.") for index in range(20)],
    )
    make_user(client, "band-seed")
    _submit(client, "band-seed", close[0])
    session = client.app.state.Session()
    try:
        session.get(Item, close[0]).confirmed_at = utcnow()
        session.commit()
    finally:
        session.close()
    _seed_touch(client, "band-seed", far[0])
    make_user(client, "band-reader")
    drawn = {_draw(client, "band-reader")["id"] for _ in range(8)}
    assert drawn <= set(close)
    assert drawn.isdisjoint(set(far))


def test_choice_inside_a_band_stays_random(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    make_user(client, "band-rand-seed")
    items = []
    for index in range(6):
        item_id = add_paper(
            client,
            doi=f"10.9/band-rand-{index}",
            field="biology",
            texts=[("statistic", MEAN_OK)],
        )[0]
        _seed_touch(client, "band-rand-seed", item_id)
        items.append(item_id)
    make_user(client, "band-rand-reader")
    seen = {_draw(client, "band-rand-reader")["id"] for _ in range(24)}
    assert len(seen) >= 2
    assert seen <= set(items)


def test_empty_or_stale_frontier_falls_back_to_the_random_path(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    touched = add_paper(
        client,
        doi="10.9/fallback-touched",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    untouched = add_paper(
        client,
        doi="10.9/fallback-untouched",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "fallback-seed")
    _seed_touch(client, "fallback-seed", touched)
    make_user(client, "fallback-reader")
    session = client.app.state.Session()
    try:
        assert frontier_table_ready(session, settings) is False
    finally:
        session.close()
    seen = set()
    for _ in range(16):
        response = client.post("/api/assignments", headers=auth("fallback-reader"), json={})
        assert response.status_code == 200, response.text
        seen.add(response.json()["item"]["id"])
        released = client.post(
            f"/api/assignments/{response.json()['lease_id']}/release",
            headers=auth("fallback-reader"),
            json={"reason": "skip"},
        )
        assert released.status_code == 200
        session = client.app.state.Session()
        try:
            from publicpapers.models import Lease

            lease = session.get(Lease, response.json()["lease_id"])
            lease.released_at = utcnow() - timedelta(hours=2)
            session.commit()
        finally:
            session.close()
    assert untouched in seen

    refresh_frontier(client)
    session = client.app.state.Session()
    try:
        state = session.get(AssignmentFrontierState, "current")
        state.captured_at = utcnow() - timedelta(hours=5)
        session.commit()
        settings.frontier_max_age_seconds = 60
        assert frontier_table_ready(session, settings) is False
    finally:
        session.close()
    stale_seen = set()
    for _ in range(16):
        response = client.post("/api/assignments", headers=auth("fallback-reader"), json={})
        assert response.status_code == 200, response.text
        stale_seen.add(response.json()["item"]["id"])
        released = client.post(
            f"/api/assignments/{response.json()['lease_id']}/release",
            headers=auth("fallback-reader"),
            json={"reason": "skip"},
        )
        assert released.status_code == 200
        session = client.app.state.Session()
        try:
            from publicpapers.models import Lease

            lease = session.get(Lease, response.json()["lease_id"])
            lease.released_at = utcnow() - timedelta(hours=2)
            session.commit()
        finally:
            session.close()
    assert untouched in stale_seen


def test_random_share_can_leave_the_frontier(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    settings.frontier_random_share = 1.0
    touched = add_paper(
        client,
        doi="10.9/share-touched",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    untouched = add_paper(
        client,
        doi="10.9/share-untouched",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "share-seed")
    _seed_touch(client, "share-seed", touched)
    refresh_frontier(client)
    make_user(client, "share-reader")
    seen = set()
    for _ in range(16):
        response = client.post("/api/assignments", headers=auth("share-reader"), json={})
        assert response.status_code == 200, response.text
        seen.add(response.json()["item"]["id"])
        released = client.post(
            f"/api/assignments/{response.json()['lease_id']}/release",
            headers=auth("share-reader"),
            json={"reason": "skip"},
        )
        assert released.status_code == 200
        session = client.app.state.Session()
        try:
            from publicpapers.models import Lease

            lease = session.get(Lease, response.json()["lease_id"])
            lease.released_at = utcnow() - timedelta(hours=2)
            session.commit()
        finally:
            session.close()
    assert untouched in seen


def test_open_paper_cap_off_and_on(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    touched = add_paper(
        client,
        doi="10.9/cap-touched",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    untouched = add_paper(
        client,
        doi="10.9/cap-untouched",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "cap-seed")
    _seed_touch(client, "cap-seed", touched)
    refresh_frontier(client)
    session = client.app.state.Session()
    try:
        settings.open_paper_cap = 0
        assert open_paper_cap_reached(session, settings) is False
        settings.open_paper_cap = 1
        assert open_paper_cap_reached(session, settings) is True
    finally:
        session.close()

    settings.open_paper_cap = 0
    settings.frontier_assignment_rate = 0.0
    make_user(client, "cap-off-reader")
    off_seen = set()
    for _ in range(16):
        response = client.post("/api/assignments", headers=auth("cap-off-reader"), json={})
        assert response.status_code == 200, response.text
        off_seen.add(response.json()["item"]["id"])
        released = client.post(
            f"/api/assignments/{response.json()['lease_id']}/release",
            headers=auth("cap-off-reader"),
            json={"reason": "skip"},
        )
        assert released.status_code == 200
        session = client.app.state.Session()
        try:
            from publicpapers.models import Lease

            lease = session.get(Lease, response.json()["lease_id"])
            lease.released_at = utcnow() - timedelta(hours=2)
            session.commit()
        finally:
            session.close()
    assert untouched in off_seen

    settings.open_paper_cap = 1
    settings.frontier_assignment_rate = 1.0
    make_user(client, "cap-on-reader")
    on_seen = {_draw(client, "cap-on-reader")["id"] for _ in range(8)}
    assert on_seen == {touched}
    assert untouched not in on_seen


def test_anti_gaming_rules_still_hold_on_the_frontier(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    items = add_paper(
        client,
        doi="10.9/frontier-gaming",
        field="biology",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_OK + " Second.")],
    )
    make_user(client, "gaming-owner")
    _submit(client, "gaming-owner", items[0])
    drawn = {_draw(client, "gaming-owner")["id"] for _ in range(6)}
    assert items[0] not in drawn
    assert drawn == {items[1]}

    make_user(client, "gaming-other")
    refresh_frontier(client)
    first = client.post("/api/assignments", headers=auth("gaming-other"), json={})
    assert first.status_code == 200, first.text
    held = first.json()["item"]["id"]
    second = client.post("/api/assignments", headers=auth("gaming-other"), json={})
    assert second.status_code == 200, second.text
    assert second.json()["item"]["id"] != held


def test_assignment_sql_does_not_rank_or_count_open_papers(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    item_id = add_paper(
        client,
        doi="10.9/frontier-sql",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "sql-seed")
    _seed_touch(client, "sql-seed", item_id)
    refresh_frontier(client)
    make_user(client, "sql-reader")
    engine = client.app.state.engine
    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    try:
        response = client.post("/api/assignments", headers=auth("sql-reader"), json={})
        assert response.status_code == 200, response.text
        drawn = response.json()["item"]
    finally:
        event.remove(engine, "before_cursor_execute", before)
    assert drawn["id"] == item_id
    lowered = [statement.lower() for statement in seen]
    assert any("assignment_frontier" in statement for statement in lowered)
    assert all("assignment_cohort_cache" not in statement for statement in lowered)
    ranking = [
        statement
        for statement in lowered
        if "group by items.paper_id" in statement.replace('"', "") or "group by papers.id" in statement.replace('"', "")
    ]
    assert ranking == []


def test_finish_band_edges():
    assert finish_band(1.0, False) == 0
    assert finish_band(8.0, True) == 0
    assert finish_band(8.0, False) == 1
    assert finish_band(20.0, False) == 2
    assert finish_band(20.0, True) == 1
    assert finish_band(40.0, False) == 3
    assert finish_band(40.0, True) == 2


def test_frontier_tables_are_created_idempotently(client):
    engine = client.app.state.engine
    from publicpapers.db import init_db

    init_db(engine)
    init_db(engine)
    session = client.app.state.Session()
    try:
        if engine.dialect.name == "sqlite":
            names = {
                row[0]
                for row in session.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))
            }
        else:
            names = {
                row[0]
                for row in session.execute(
                    text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
                )
            }
        assert "assignment_frontier" in names
        assert "assignment_frontier_state" in names
    finally:
        session.close()
