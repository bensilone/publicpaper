"""Stats and leaderboard routes share the 30-minute public snapshot."""

import threading
import time
from datetime import timedelta

from publicpapers.db import init_db, upgrade_schema
from publicpapers.homepage import (
    LEADERBOARD_WINDOWS,
    SNAPSHOT_NAME,
    build_homepage_payload,
    drop_homepage_snapshot_memory,
    payload_is_complete,
    reset_homepage_snapshot_cache,
    wait_for_homepage_refresh,
)
from publicpapers.models import Contributor, HomepageSnapshot, Item, Lease, Paper, Submission
from publicpapers.service import new_id, utcnow


def _enable_snapshot(client, seconds: int = 1800) -> None:
    client.app.state.settings.homepage_snapshot_seconds = seconds
    reset_homepage_snapshot_cache()


def _contributor(session, login: str) -> Contributor:
    row = Contributor(
        id=new_id(),
        github_id=login,
        github_login=login,
        github_created_at=utcnow() - timedelta(days=800),
        created_at=utcnow() - timedelta(days=40),
        fields=[],
        kinds=[],
        recency="any",
        test_correct=3,
        test_total=3,
    )
    session.add(row)
    session.flush()
    return row


def _paper(session, *, doi: str, title: str, confirmed: bool = True) -> Paper:
    now = utcnow()
    paper = Paper(
        id=new_id(),
        doi=doi,
        title=title,
        authors=["Ada Smith"],
        year=2019,
        field="biology",
        source="pmc_oa",
        public=True,
        content_hash=f"sha256:{doi}",
        storage_key="",
        byte_size=1,
        confirmed_at=now - timedelta(hours=1) if confirmed else None,
        created_at=now - timedelta(days=2),
    )
    session.add(paper)
    session.flush()
    session.add(
        Item(
            id=new_id(),
            paper_id=paper.id,
            kind="statistic",
            position=0,
            text="The printed mean is 4.50.",
            is_hidden_test=False,
            confirmed_label="consistent" if confirmed else None,
            confirmed_quote="The printed mean is 4.50." if confirmed else None,
            confirmed_evidence={"check": "grim", "consistent": True, "mean": "4.50", "n": 10}
            if confirmed
            else None,
            confirmed_at=now - timedelta(hours=1) if confirmed else None,
            supporter_count=5 if confirmed else 0,
            confirmed_contributor_ids=[new_id()] if confirmed else None,
        )
    )
    session.flush()
    return paper


def _touch(session, contributor: Contributor, paper: Paper, *, when=None) -> None:
    moment = when or utcnow()
    item = session.query(Item).filter(Item.paper_id == paper.id).one()
    lease = Lease(
        id=new_id(),
        contributor_id=contributor.id,
        item_id=item.id,
        created_at=moment,
        expires_at=moment + timedelta(minutes=30),
        submitted_at=moment,
    )
    session.add(lease)
    session.flush()
    session.add(
        Submission(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item.id,
            lease_id=lease.id,
            model="snapshot-model",
            quote=item.text,
            extraction={"check": "grim", "mean": "4.50", "n": 10},
            bot_label="consistent",
            server_label="consistent",
            server_evidence={},
            fingerprint=new_id(),
            in_confirmed_result=True,
            created_at=moment,
        )
    )


def _seed_login(client, login: str, *, doi: str, title: str, when=None) -> None:
    session = client.app.state.Session()
    try:
        person = _contributor(session, login)
        paper = _paper(session, doi=doi, title=title)
        _touch(session, person, paper, when=when)
        session.commit()
    finally:
        session.close()


def _age_snapshot(client, *, seconds: int) -> None:
    session = client.app.state.Session()
    try:
        row = session.get(HomepageSnapshot, SNAPSHOT_NAME)
        assert row is not None
        row.captured_at = utcnow() - timedelta(seconds=seconds)
        row.refresh_started_at = None
        session.commit()
    finally:
        session.close()
    drop_homepage_snapshot_memory()


def _store_legacy_snapshot(client) -> None:
    session = client.app.state.Session()
    try:
        session.add(
            HomepageSnapshot(
                name=SNAPSHOT_NAME,
                payload={
                    "stats": {
                        "papers_indexed": 0,
                        "papers": 1,
                        "papers_unchecked": 0,
                        "papers_in_progress": 0,
                        "papers_confirmed": 1,
                        "items_checked": 1,
                        "items_confirmed": 1,
                        "touches": 1,
                        "touches_24h": 1,
                        "contributors": 1,
                        "findings_consistent": 1,
                        "findings_flagged": 0,
                        "fields_indexed": [],
                        "fields_opened": [],
                        "checks_by_model": [],
                        "recent_confirmed": [],
                    },
                    "findings": [],
                    "leaders": [{"login": "legacy-hand", "score": 36}],
                },
                captured_at=utcnow(),
                refresh_started_at=None,
            )
        )
        session.commit()
    finally:
        session.close()
    drop_homepage_snapshot_memory()


def test_api_stats_and_leaderboard_reuse_the_shared_snapshot(client, monkeypatch):
    _enable_snapshot(client)
    _seed_login(client, "snap-first-hand", doi="10.9/public-snap-first", title="SNAP-FIRST study")
    first_stats = client.get("/api/stats")
    first_board = client.get("/leaderboard")
    first_api = client.get("/api/leaderboard")
    assert first_stats.status_code == 200
    assert first_board.status_code == 200
    assert first_api.status_code == 200
    assert first_stats.json()["papers"] == 1
    assert "snap-first-hand" in first_board.text
    assert first_api.json()["contributors"][0]["login"] == "snap-first-hand"

    calls = {"n": 0}
    original = build_homepage_payload

    def wrapped(session):
        calls["n"] += 1
        return original(session)

    monkeypatch.setattr("publicpapers.homepage.build_homepage_payload", wrapped)
    _seed_login(client, "snap-later-hand", doi="10.9/public-snap-later", title="SNAP-LATER study")
    stats = client.get("/api/stats")
    board = client.get("/leaderboard")
    week = client.get("/leaderboard", params={"window": "7d"})
    month = client.get("/leaderboard", params={"window": "30d"})
    api_all = client.get("/api/leaderboard")
    api_week = client.get("/api/leaderboard", params={"window": "7d"})
    api_month = client.get("/api/leaderboard", params={"window": "30d"})
    assert stats.json()["papers"] == 1
    assert "snap-first-hand" in board.text
    assert "snap-later-hand" not in board.text
    assert week.status_code == 200
    assert month.status_code == 200
    assert [row["login"] for row in api_all.json()["contributors"]] == ["snap-first-hand"]
    assert [row["login"] for row in api_week.json()["contributors"]] == ["snap-first-hand"]
    assert [row["login"] for row in api_month.json()["contributors"]] == ["snap-first-hand"]
    assert calls["n"] == 0

    session = client.app.state.Session()
    try:
        row = session.get(HomepageSnapshot, SNAPSHOT_NAME)
        assert row is not None
        assert payload_is_complete(row.payload)
        assert set(row.payload["leaderboards"]) == set(LEADERBOARD_WINDOWS)
        assert row.payload["stats"]["papers"] == 1
    finally:
        session.close()


def test_snapshot_disabled_stats_and_leaderboard_read_live_rows(client):
    client.app.state.settings.homepage_snapshot_seconds = 0
    _seed_login(client, "live-a-hand", doi="10.9/public-snap-live-a", title="LIVE-A study")
    first = client.get("/api/stats")
    assert first.json()["papers"] == 1
    _seed_login(client, "live-b-hand", doi="10.9/public-snap-live-b", title="LIVE-B study")
    second = client.get("/api/stats")
    board = client.get("/leaderboard")
    api = client.get("/api/leaderboard")
    assert second.json()["papers"] == 2
    assert "live-b-hand" in board.text
    assert {row["login"] for row in api.json()["contributors"]} == {"live-a-hand", "live-b-hand"}
    session = client.app.state.Session()
    try:
        assert session.get(HomepageSnapshot, SNAPSHOT_NAME) is None
    finally:
        session.close()


def test_stale_stats_and_leaderboard_return_before_refresh_finishes(client, monkeypatch):
    _enable_snapshot(client)
    _seed_login(client, "stale-a-hand", doi="10.9/public-snap-stale-a", title="STALE-A study")
    assert client.get("/api/stats").json()["papers"] == 1
    _seed_login(client, "stale-b-hand", doi="10.9/public-snap-stale-b", title="STALE-B study")
    _age_snapshot(client, seconds=1801)

    started = threading.Event()
    release = threading.Event()
    original = build_homepage_payload

    def slow(session):
        started.set()
        assert release.wait(timeout=5)
        return original(session)

    monkeypatch.setattr("publicpapers.homepage.build_homepage_payload", slow)
    began = time.monotonic()
    stats = client.get("/api/stats")
    board = client.get("/leaderboard", params={"window": "7d"})
    api = client.get("/api/leaderboard", params={"window": "30d"})
    elapsed = time.monotonic() - began
    assert stats.status_code == 200
    assert board.status_code == 200
    assert api.status_code == 200
    assert elapsed < 1.0
    assert stats.json()["papers"] == 1
    assert "stale-a-hand" in board.text
    assert "stale-b-hand" not in board.text
    assert [row["login"] for row in api.json()["contributors"]] == ["stale-a-hand"]
    assert started.wait(timeout=2)
    release.set()
    wait_for_homepage_refresh(timeout=5)
    fresh_stats = client.get("/api/stats")
    fresh_board = client.get("/leaderboard")
    assert fresh_stats.json()["papers"] == 2
    assert "stale-b-hand" in fresh_board.text


def test_snapshot_refresh_error_keeps_last_good_stats_and_leaderboard(client, monkeypatch):
    _enable_snapshot(client)
    _seed_login(client, "keep-hand", doi="10.9/public-snap-keep", title="KEEP study")
    assert client.get("/api/stats").json()["papers"] == 1
    _age_snapshot(client, seconds=1801)

    def boom(session):
        raise RuntimeError("temporary database error")

    monkeypatch.setattr("publicpapers.homepage.build_homepage_payload", boom)
    stats = client.get("/api/stats")
    board = client.get("/leaderboard")
    api = client.get("/api/leaderboard", params={"window": "7d"})
    assert stats.status_code == 200
    assert board.status_code == 200
    assert api.status_code == 200
    assert stats.json()["papers"] == 1
    assert "keep-hand" in board.text
    assert api.json()["contributors"][0]["login"] == "keep-hand"
    wait_for_homepage_refresh(timeout=5)
    again = client.get("/api/stats")
    again_board = client.get("/api/leaderboard")
    assert again.json()["papers"] == 1
    assert again_board.json()["contributors"][0]["login"] == "keep-hand"
    session = client.app.state.Session()
    try:
        row = session.get(HomepageSnapshot, SNAPSHOT_NAME)
        assert row is not None
        assert row.payload["stats"]["papers"] == 1
        assert row.refresh_started_at is None
    finally:
        session.close()


def test_leaderboard_html_cache_headers_stay_private(client):
    _enable_snapshot(client)
    signed_out = client.get("/leaderboard")
    signed_in = client.get("/leaderboard", headers={"Authorization": "Bearer dev:snap-reader"})
    week = client.get("/leaderboard", params={"window": "7d"})
    assert signed_out.status_code == 200
    assert signed_in.status_code == 200
    cache = signed_out.headers.get("cache-control", "").lower()
    assert "private" in cache
    assert "max-age=60" in cache
    assert "stale-while-revalidate=1740" in cache
    vary = signed_out.headers.get("vary", "").lower()
    assert "cookie" in vary
    assert "authorization" in vary
    assert ">Sign in</a>" in signed_out.text
    assert ">Account</a>" in signed_in.text
    assert signed_in.headers.get("cache-control", "").lower() == cache
    assert week.headers.get("cache-control", "").lower() == cache
    assert "cookie" in week.headers.get("vary", "").lower()


def test_public_json_cache_headers_follow_the_snapshot(client):
    live_stats = client.get("/api/stats")
    live_board = client.get("/api/leaderboard")
    assert live_stats.headers.get("cache-control", "").lower() == "no-store"
    assert live_board.headers.get("cache-control", "").lower() == "no-store"

    _enable_snapshot(client)
    stats = client.get("/api/stats")
    board = client.get("/api/leaderboard", params={"window": "30d"})
    assert stats.status_code == 200
    assert board.status_code == 200
    for response in (stats, board):
        cache = response.headers.get("cache-control", "").lower()
        assert "public" in cache
        assert "max-age=60" in cache
        assert "stale-while-revalidate=1740" in cache
        assert "private" not in cache


def test_leaderboard_windows_and_invalid_window_keep_existing_behavior(client):
    _enable_snapshot(client)
    now = utcnow()
    _seed_login(
        client,
        "old-hand",
        doi="10.9/public-snap-old",
        title="OLD study",
        when=now - timedelta(days=10),
    )
    _seed_login(
        client,
        "new-hand",
        doi="10.9/public-snap-new",
        title="NEW study",
        when=now - timedelta(days=1),
    )
    week = client.get("/api/leaderboard", params={"window": "7d"}).json()
    month = client.get("/api/leaderboard", params={"window": "30d"}).json()
    all_time = client.get("/api/leaderboard").json()
    assert week["window"] == "7d"
    assert [row["login"] for row in week["contributors"]] == ["new-hand"]
    assert {row["login"] for row in month["contributors"]} == {"old-hand", "new-hand"}
    assert {row["login"] for row in all_time["contributors"]} == {"old-hand", "new-hand"}
    page = client.get("/leaderboard", params={"window": "7d"})
    assert "new-hand" in page.text
    assert "old-hand" not in page.text
    fallback = client.get("/leaderboard", params={"window": "yesterday"})
    assert fallback.status_code == 200
    assert "old-hand" in fallback.text
    bad = client.get("/api/leaderboard", params={"window": "yesterday"})
    assert bad.status_code == 422
    assert bad.json()["error"] == "bad_window"


def test_empty_database_stats_and_leaderboard_snapshot_is_safe(client):
    _enable_snapshot(client)
    stats = client.get("/api/stats")
    board = client.get("/leaderboard")
    api = client.get("/api/leaderboard", params={"window": "7d"})
    assert stats.status_code == 200
    assert stats.json()["papers"] == 0
    assert board.status_code == 200
    assert "No recorded contributions yet." in board.text
    assert api.status_code == 200
    assert api.json() == {"window": "7d", "contributors": []}
    session = client.app.state.Session()
    try:
        row = session.get(HomepageSnapshot, SNAPSHOT_NAME)
        assert row is not None
        assert payload_is_complete(row.payload)
        assert row.payload["leaderboards"]["all"] == []
        assert row.payload["leaderboards"]["7d"] == []
        assert row.payload["leaderboards"]["30d"] == []
    finally:
        session.close()


def test_legacy_homepage_snapshot_still_serves_stats_and_upgrades_leaderboard(client):
    engine = client.app.state.engine
    _store_legacy_snapshot(client)
    init_db(engine, corpus_indexes=False)
    upgrade_schema(engine, corpus_indexes=False)
    upgrade_schema(engine, corpus_indexes=False)
    session = client.app.state.Session()
    try:
        row = session.get(HomepageSnapshot, SNAPSHOT_NAME)
        assert row is not None
        assert row.payload["stats"]["papers"] == 1
        assert "leaderboards" not in row.payload
        assert "papers_queued" not in row.payload["stats"]
        dialect = session.get_bind().dialect.name
        assert dialect in {"sqlite", "postgresql"}
    finally:
        session.close()

    _seed_login(client, "upgrade-hand", doi="10.9/public-snap-upgrade", title="UPGRADE study")
    _enable_snapshot(client)
    stats = client.get("/api/stats")
    assert stats.status_code == 200
    assert stats.json()["papers"] == 1
    assert stats.json()["papers_queued"] == 0
    home = client.get("/")
    assert home.status_code == 200
    assert 'aria-label="Stats"' in home.text
    board = client.get("/leaderboard")
    api = client.get("/api/leaderboard", params={"window": "30d"})
    assert board.status_code == 200
    assert "upgrade-hand" in board.text
    assert api.json()["contributors"][0]["login"] == "upgrade-hand"
    wait_for_homepage_refresh(timeout=5)
    session = client.app.state.Session()
    try:
        row = session.get(HomepageSnapshot, SNAPSHOT_NAME)
        assert row is not None
        assert payload_is_complete(row.payload)
        assert row.payload["leaderboards"]["all"][0]["login"] == "upgrade-hand"
        assert "papers_fully_confirmed" in row.payload["stats"]
    finally:
        session.close()


def test_snapshot_round_trip_on_this_database_includes_leaderboards(client):
    _enable_snapshot(client)
    _seed_login(client, "round-hand", doi="10.9/public-snap-round", title="ROUND study")
    assert client.get("/api/leaderboard").json()["contributors"][0]["login"] == "round-hand"
    session = client.app.state.Session()
    try:
        row = session.get(HomepageSnapshot, SNAPSHOT_NAME)
        assert row is not None
        payload = dict(row.payload)
        boards = {window: [dict(item) for item in rows] for window, rows in payload["leaderboards"].items()}
        boards["all"][0]["login"] = "stored-hand"
        boards["all"][0]["profile_url"] = "https://github.com/stored-hand"
        boards["all"][0]["avatar_url"] = "https://github.com/stored-hand.png?size=64"
        payload["leaderboards"] = boards
        payload["leaders"] = [dict(boards["all"][0])]
        stats = dict(payload["stats"])
        stats["papers"] = 9
        payload["stats"] = stats
        row.payload = payload
        session.commit()
    finally:
        session.close()
    drop_homepage_snapshot_memory()
    stats = client.get("/api/stats")
    board = client.get("/leaderboard")
    api = client.get("/api/leaderboard")
    assert stats.json()["papers"] == 9
    assert "stored-hand" in board.text
    assert "round-hand" not in board.text
    assert api.json()["contributors"][0]["login"] == "stored-hand"
