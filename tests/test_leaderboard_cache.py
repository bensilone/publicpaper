"""Leaderboard rows reuse a short in-memory cache keyed by bind, limit, and window."""

import threading
from datetime import timedelta

from publicpapers.db import init_db, make_engine, make_session_factory
from sqlalchemy import select

from publicpapers.models import Contributor, Item, Lease, Paper, Submission
from publicpapers.service import (
    leaderboard_rows,
    new_id,
    parse_leaderboard_window,
    reset_leaderboard_cache,
    utcnow,
)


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


def _paper(session, *, doi: str, confirmed: bool = True) -> Paper:
    paper = Paper(
        id=new_id(),
        doi=doi,
        title="Leaderboard cache paper",
        authors=["Ada Smith"],
        year=2018,
        field="biology",
        source="pmc_oa",
        public=True,
        content_hash="sha256:leaderboard-cache",
        storage_key="",
        byte_size=1,
        confirmed_at=utcnow() - timedelta(hours=2) if confirmed else None,
        created_at=utcnow() - timedelta(days=3),
    )
    session.add(paper)
    session.flush()
    return paper


def _item(session, paper: Paper, *, text: str) -> Item:
    item = Item(
        id=new_id(),
        paper_id=paper.id,
        kind="statistic",
        position=0,
        text=text,
        is_hidden_test=False,
        confirmed_label="consistent",
        confirmed_quote=text,
        confirmed_evidence={"check": "grim", "consistent": True, "mean": "1.00", "n": 4},
        confirmed_at=utcnow() - timedelta(hours=1),
        supporter_count=5,
        confirmed_contributor_ids=[new_id()],
    )
    session.add(item)
    session.flush()
    return item


def _touch(session, contributor: Contributor, item: Item, *, when=None) -> None:
    moment = when or utcnow()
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
            model="cache-model",
            quote=item.text,
            extraction={"check": "grim", "mean": "1.00", "n": 4},
            bot_label="consistent",
            server_label="consistent",
            server_evidence={},
            fingerprint=new_id(),
            in_confirmed_result=True,
            created_at=moment,
        )
    )


def _seed_login(session, login: str, *, doi: str, when=None) -> None:
    person = _contributor(session, login)
    paper = _paper(session, doi=doi)
    item = _item(session, paper, text=f"{login} recorded a public check.")
    _touch(session, person, item, when=when)
    session.commit()


def _compute_calls(monkeypatch) -> dict[str, int]:
    from publicpapers import service as service_mod

    calls = {"n": 0}
    original = service_mod._compute_leaderboard_rows

    def wrapped(session, limit=100, *, since=None, settings=None):
        calls["n"] += 1
        return original(session, limit, since=since, settings=settings)

    monkeypatch.setattr(service_mod, "_compute_leaderboard_rows", wrapped)
    return calls


def test_leaderboard_cache_hit_skips_the_aggregate(client, monkeypatch):
    reset_leaderboard_cache()
    session = client.app.state.Session()
    try:
        _seed_login(session, "cache-hit-hand", doi="10.9/leaderboard-cache-hit")
        calls = _compute_calls(monkeypatch)
        first = leaderboard_rows(session, cache_seconds=30)
        second = leaderboard_rows(session, cache_seconds=30)
    finally:
        session.close()
    assert [row["login"] for row in first] == ["cache-hit-hand"]
    assert second == first
    assert calls["n"] == 1
    second.append({"login": "mutated"})
    second[0]["login"] = "changed"
    session = client.app.state.Session()
    try:
        third = leaderboard_rows(session, cache_seconds=30)
    finally:
        session.close()
    assert [row["login"] for row in third] == ["cache-hit-hand"]
    assert calls["n"] == 1


def test_leaderboard_cache_expires_after_ttl(client, monkeypatch):
    reset_leaderboard_cache()
    session = client.app.state.Session()
    try:
        _seed_login(session, "cache-ttl-hand", doi="10.9/leaderboard-cache-ttl-a")
    finally:
        session.close()
    clock = {"now": 1_000.0}

    def fake_monotonic():
        return clock["now"]

    monkeypatch.setattr("publicpapers.service.time.monotonic", fake_monotonic)
    session = client.app.state.Session()
    try:
        before = leaderboard_rows(session, cache_seconds=30)
        _seed_login(session, "cache-ttl-later", doi="10.9/leaderboard-cache-ttl-b")
        stale = leaderboard_rows(session, cache_seconds=30)
        clock["now"] = 1_030.0
        after = leaderboard_rows(session, cache_seconds=30)
    finally:
        session.close()
    assert [row["login"] for row in before] == ["cache-ttl-hand"]
    assert stale == before
    assert [row["login"] for row in after] == ["cache-ttl-hand", "cache-ttl-later"]


def test_leaderboard_cache_is_isolated_per_bind(client, tmp_path):
    reset_leaderboard_cache()
    session = client.app.state.Session()
    try:
        _seed_login(session, "cache-bind-a", doi="10.9/leaderboard-cache-bind-a")
        first = leaderboard_rows(session, cache_seconds=30)
    finally:
        session.close()
    assert [row["login"] for row in first] == ["cache-bind-a"]

    other_url = f"sqlite+pysqlite:///{tmp_path / 'other-leaderboard.db'}"
    other_engine = make_engine(other_url)
    init_db(other_engine)
    OtherSession = make_session_factory(other_engine)
    other = OtherSession()
    try:
        _seed_login(other, "cache-bind-b", doi="10.9/leaderboard-cache-bind-b")
        other_rows = leaderboard_rows(other, cache_seconds=30)
        assert [row["login"] for row in other_rows] == ["cache-bind-b"]
        assert other_rows != first
    finally:
        other.close()
        other_engine.dispose()

    session = client.app.state.Session()
    try:
        again = leaderboard_rows(session, cache_seconds=30)
    finally:
        session.close()
    assert again == first


def test_leaderboard_cache_keys_limit_and_window(client, monkeypatch):
    reset_leaderboard_cache()
    now = utcnow()
    session = client.app.state.Session()
    try:
        older = _contributor(session, "cache-window-old")
        newer = _contributor(session, "cache-window-new")
        paper = _paper(session, doi="10.9/leaderboard-cache-window")
        old_item = _item(session, paper, text="Older window check.")
        new_item = _item(session, paper, text="Newer window check.")
        _touch(session, older, old_item, when=now - timedelta(days=10))
        _touch(session, newer, new_item, when=now - timedelta(days=1))
        session.commit()
        calls = _compute_calls(monkeypatch)
        name_all, since_all = parse_leaderboard_window("all", now=now)
        name_7d, since_7d = parse_leaderboard_window("7d", now=now)
        all_rows = leaderboard_rows(
            session, since=since_all, window=name_all, cache_seconds=30
        )
        week_rows = leaderboard_rows(
            session, since=since_7d, window=name_7d, cache_seconds=30
        )
        later_since = since_7d + timedelta(microseconds=250)
        week_again = leaderboard_rows(
            session, since=later_since, window="7d", cache_seconds=30
        )
        top_one = leaderboard_rows(session, limit=1, window="all", cache_seconds=30)
        top_one_again = leaderboard_rows(session, limit=1, window="all", cache_seconds=30)
    finally:
        session.close()
    assert [row["login"] for row in all_rows] == ["cache-window-new", "cache-window-old"]
    assert [row["login"] for row in week_rows] == ["cache-window-new"]
    assert week_again == week_rows
    assert [row["login"] for row in top_one] == ["cache-window-new"]
    assert top_one_again == top_one
    assert calls["n"] == 3


def test_leaderboard_cache_disabled_when_ttl_is_not_positive(client, monkeypatch):
    session = client.app.state.Session()
    try:
        _seed_login(session, "cache-off-hand", doi="10.9/leaderboard-cache-off-a")
        calls = _compute_calls(monkeypatch)
        for ttl in (0, -1):
            reset_leaderboard_cache()
            before = leaderboard_rows(session, cache_seconds=ttl)
            _seed_login(session, f"cache-off-{ttl}", doi=f"10.9/leaderboard-cache-off-{ttl}")
            after = leaderboard_rows(session, cache_seconds=ttl)
            assert "cache-off-hand" in [row["login"] for row in before]
            assert f"cache-off-{ttl}" in [row["login"] for row in after]
            assert len(after) == len(before) + 1
        assert calls["n"] == 4
    finally:
        session.close()


def test_leaderboard_cache_single_flight_fills_once(client, monkeypatch):
    reset_leaderboard_cache()
    session = client.app.state.Session()
    try:
        _seed_login(session, "cache-flight-hand", doi="10.9/leaderboard-cache-flight")
    finally:
        session.close()

    from publicpapers import service as service_mod

    started = threading.Event()
    release = threading.Event()
    calls = {"n": 0}
    original = service_mod._compute_leaderboard_rows

    def slow(session, limit=100, *, since=None, settings=None):
        calls["n"] += 1
        started.set()
        assert release.wait(timeout=5)
        return original(session, limit, since=since, settings=settings)

    monkeypatch.setattr(service_mod, "_compute_leaderboard_rows", slow)
    results: list[list[dict]] = []
    errors: list[BaseException] = []

    def worker():
        worker_session = client.app.state.Session()
        try:
            results.append(leaderboard_rows(worker_session, cache_seconds=30))
        except BaseException as exc:
            errors.append(exc)
        finally:
            worker_session.close()

    first = threading.Thread(target=worker)
    second = threading.Thread(target=worker)
    first.start()
    assert started.wait(timeout=5)
    second.start()
    release.set()
    first.join(timeout=5)
    second.join(timeout=5)
    assert errors == []
    assert len(results) == 2
    assert results[0] == results[1]
    assert [row["login"] for row in results[0]] == ["cache-flight-hand"]
    assert calls["n"] == 1


def test_leaderboard_routes_reuse_the_stats_cache(client, monkeypatch):
    reset_leaderboard_cache()
    client.app.state.settings.stats_cache_seconds = 30
    session = client.app.state.Session()
    try:
        _seed_login(session, "cache-route-hand", doi="10.9/leaderboard-cache-route")
    finally:
        session.close()
    calls = _compute_calls(monkeypatch)
    home = client.get("/")
    board = client.get("/leaderboard", params={"window": "7d"})
    board_again = client.get("/leaderboard", params={"window": "7d"})
    api = client.get("/api/leaderboard", params={"window": "7d"})
    api_all = client.get("/api/leaderboard")
    assert home.status_code == 200
    assert "cache-route-hand" in home.text
    assert board.status_code == 200
    assert board_again.status_code == 200
    assert api.status_code == 200
    assert api.json()["contributors"][0]["login"] == "cache-route-hand"
    assert api_all.status_code == 200
    # Home uses limit 10 / all. The page and API share limit 100 / 7d, then all.
    assert calls["n"] == 3


def test_leaderboard_cache_picks_up_layer2_points_after_ttl(client, monkeypatch):
    from publicpapers.models import PaperReview

    reset_leaderboard_cache()
    session = client.app.state.Session()
    try:
        _seed_login(session, "cache-layer2-hand", doi="10.9/leaderboard-cache-layer2")
        person = session.scalar(select(Contributor).where(Contributor.github_login == "cache-layer2-hand"))
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/leaderboard-cache-layer2"))
        assert person is not None and paper is not None
        session.add(
            PaperReview(
                id=new_id(),
                paper_id=paper.id,
                contributor_id=person.id,
                model="claude-sonnet-4",
                model_family="claude",
                study_design="observational",
                claims_match_results="mostly_supported",
                evidence_strength="moderate",
                sample_size_summary="N = 4",
                created_at=utcnow(),
            )
        )
        session.commit()
    finally:
        session.close()
    clock = {"now": 2_000.0}

    def fake_monotonic():
        return clock["now"]

    monkeypatch.setattr("publicpapers.service.time.monotonic", fake_monotonic)
    session = client.app.state.Session()
    try:
        before = leaderboard_rows(session, cache_seconds=30)
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/leaderboard-cache-layer2"))
        later = _contributor(session, "cache-layer2-later")
        session.add(
            PaperReview(
                id=new_id(),
                paper_id=paper.id,
                contributor_id=later.id,
                model="gpt-4.1",
                model_family="chatgpt",
                study_design="observational",
                claims_match_results="mostly_supported",
                evidence_strength="moderate",
                sample_size_summary="N = 4",
                created_at=utcnow(),
            )
        )
        session.commit()
        stale = leaderboard_rows(session, cache_seconds=30)
        clock["now"] = 2_030.0
        after = leaderboard_rows(session, cache_seconds=30)
    finally:
        session.close()
    assert [row["login"] for row in before] == ["cache-layer2-hand"]
    assert before[0]["layer2_reviews"] == 1
    assert before[0]["score"] == 36 + 15
    assert stale == before
    assert {row["login"] for row in after} == {"cache-layer2-hand", "cache-layer2-later"}
    later_row = next(row for row in after if row["login"] == "cache-layer2-later")
    assert later_row["submissions"] == 0
    assert later_row["layer2_reviews"] == 1
    assert later_row["score"] == 15
