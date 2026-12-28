"""Homepage snapshot keeps GET / off the live corpus queries."""

import threading
import time
from datetime import timedelta

from publicpapers.config import Settings
from publicpapers.homepage import (
    SNAPSHOT_NAME,
    build_homepage_payload,
    drop_homepage_snapshot_memory,
    homepage_data,
    reset_homepage_snapshot_cache,
    wait_for_homepage_refresh,
)
from publicpapers.models import HomepageSnapshot, Item, Paper
from publicpapers.service import new_id, utcnow


def _enable_snapshot(client, seconds: int = 1800) -> None:
    client.app.state.settings.homepage_snapshot_seconds = seconds
    reset_homepage_snapshot_cache()


def _confirm_paper(client, *, doi: str, title: str) -> None:
    session = client.app.state.Session()
    try:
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
            confirmed_at=now - timedelta(hours=1),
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
                confirmed_label="consistent",
                confirmed_quote="The printed mean is 4.50.",
                confirmed_evidence={"check": "grim", "consistent": True, "mean": "4.50", "n": 10},
                confirmed_at=now - timedelta(hours=1),
                supporter_count=5,
                confirmed_contributor_ids=[new_id()],
            )
        )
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


def test_homepage_snapshot_default_is_thirty_minutes():
    settings = Settings()
    assert settings.homepage_snapshot_seconds == 1800
    assert settings.stats_cache_seconds == 30


def test_homepage_snapshot_reuses_payload_within_the_cadence(client, monkeypatch):
    _enable_snapshot(client)
    _confirm_paper(client, doi="10.9/snap-first", title="SNAPSHOT-FIRST confirmed study")
    first = client.get("/")
    assert first.status_code == 200
    assert "SNAPSHOT-FIRST confirmed study" in first.text

    calls = {"n": 0}
    original = build_homepage_payload

    def wrapped(session):
        calls["n"] += 1
        return original(session)

    monkeypatch.setattr("publicpapers.homepage.build_homepage_payload", wrapped)
    _confirm_paper(client, doi="10.9/snap-later", title="SNAPSHOT-LATER confirmed study")
    second = client.get("/")
    assert second.status_code == 200
    assert "SNAPSHOT-FIRST confirmed study" in second.text
    assert "SNAPSHOT-LATER confirmed study" not in second.text
    assert calls["n"] == 0

    session = client.app.state.Session()
    try:
        row = session.get(HomepageSnapshot, SNAPSHOT_NAME)
        assert row is not None
        titles = [paper["title"] for paper in row.payload["findings"]]
        assert "SNAPSHOT-FIRST confirmed study" in titles
        assert "SNAPSHOT-LATER confirmed study" not in titles
    finally:
        session.close()


def test_homepage_snapshot_disabled_reads_live_rows(client):
    client.app.state.settings.homepage_snapshot_seconds = 0
    _confirm_paper(client, doi="10.9/snap-live-a", title="SNAPSHOT-LIVE-A confirmed study")
    first = client.get("/")
    assert "SNAPSHOT-LIVE-A confirmed study" in first.text
    _confirm_paper(client, doi="10.9/snap-live-b", title="SNAPSHOT-LIVE-B confirmed study")
    second = client.get("/")
    assert "SNAPSHOT-LIVE-B confirmed study" in second.text
    session = client.app.state.Session()
    try:
        assert session.get(HomepageSnapshot, SNAPSHOT_NAME) is None
    finally:
        session.close()


def test_stale_homepage_snapshot_returns_before_refresh_finishes(client, monkeypatch):
    _enable_snapshot(client)
    _confirm_paper(client, doi="10.9/snap-stale-a", title="SNAPSHOT-STALE-A confirmed study")
    first = client.get("/")
    assert "SNAPSHOT-STALE-A confirmed study" in first.text
    _confirm_paper(client, doi="10.9/snap-stale-b", title="SNAPSHOT-STALE-B confirmed study")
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
    stale = client.get("/")
    elapsed = time.monotonic() - began
    assert stale.status_code == 200
    assert elapsed < 1.0
    assert "SNAPSHOT-STALE-A confirmed study" in stale.text
    assert "SNAPSHOT-STALE-B confirmed study" not in stale.text
    assert started.wait(timeout=2)
    release.set()
    wait_for_homepage_refresh(timeout=5)
    fresh = client.get("/")
    assert "SNAPSHOT-STALE-B confirmed study" in fresh.text


def test_homepage_snapshot_refresh_error_keeps_the_last_good_payload(client, monkeypatch):
    _enable_snapshot(client)
    _confirm_paper(client, doi="10.9/snap-keep", title="SNAPSHOT-KEEP confirmed study")
    first = client.get("/")
    assert "SNAPSHOT-KEEP confirmed study" in first.text
    _age_snapshot(client, seconds=1801)

    def boom(session):
        raise RuntimeError("temporary database error")

    monkeypatch.setattr("publicpapers.homepage.build_homepage_payload", boom)
    stale = client.get("/")
    assert stale.status_code == 200
    assert "SNAPSHOT-KEEP confirmed study" in stale.text
    wait_for_homepage_refresh(timeout=5)
    again = client.get("/")
    assert again.status_code == 200
    assert "SNAPSHOT-KEEP confirmed study" in again.text
    session = client.app.state.Session()
    try:
        row = session.get(HomepageSnapshot, SNAPSHOT_NAME)
        assert row is not None
        titles = [paper["title"] for paper in row.payload["findings"]]
        assert titles == ["SNAPSHOT-KEEP confirmed study"]
        assert row.refresh_started_at is None
    finally:
        session.close()


def test_homepage_snapshot_fill_is_single_flight(client, monkeypatch):
    reset_homepage_snapshot_cache()
    _confirm_paper(client, doi="10.9/snap-flight", title="SNAPSHOT-FLIGHT confirmed study")
    started = threading.Event()
    release = threading.Event()
    calls = {"n": 0}
    original = build_homepage_payload

    def slow(session):
        calls["n"] += 1
        started.set()
        assert release.wait(timeout=5)
        return original(session)

    monkeypatch.setattr("publicpapers.homepage.build_homepage_payload", slow)
    results: list[dict] = []
    errors: list[BaseException] = []

    def worker():
        session = client.app.state.Session()
        try:
            results.append(
                homepage_data(
                    session,
                    cache_seconds=1800,
                    session_factory=client.app.state.Session,
                )
            )
        except BaseException as exc:
            errors.append(exc)
        finally:
            session.close()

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
    assert results[0]["findings"][0]["title"] == "SNAPSHOT-FLIGHT confirmed study"
    assert results[0] == results[1]
    assert calls["n"] == 1


def test_concurrent_stale_homepage_reads_refresh_once(client, monkeypatch):
    _enable_snapshot(client)
    _confirm_paper(client, doi="10.9/snap-once", title="SNAPSHOT-ONCE confirmed study")
    assert client.get("/").status_code == 200
    _age_snapshot(client, seconds=1801)

    started = threading.Event()
    release = threading.Event()
    calls = {"n": 0}
    original = build_homepage_payload

    def slow(session):
        calls["n"] += 1
        started.set()
        assert release.wait(timeout=5)
        return original(session)

    monkeypatch.setattr("publicpapers.homepage.build_homepage_payload", slow)
    results: list[int] = []
    errors: list[BaseException] = []

    def worker():
        try:
            response = client.get("/")
            results.append(response.status_code)
            assert "SNAPSHOT-ONCE confirmed study" in response.text
        except BaseException as exc:
            errors.append(exc)

    first = threading.Thread(target=worker)
    second = threading.Thread(target=worker)
    first.start()
    second.start()
    assert started.wait(timeout=3)
    release.set()
    first.join(timeout=5)
    second.join(timeout=5)
    wait_for_homepage_refresh(timeout=5)
    assert errors == []
    assert results == [200, 200]
    assert calls["n"] == 1


def test_homepage_cache_headers_keep_signed_in_html_private(client):
    _enable_snapshot(client)
    signed_out = client.get("/")
    signed_in = client.get("/", headers={"Authorization": "Bearer dev:snap-reader"})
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
    assert ">My submissions</a>" not in signed_out.text
    assert ">Account</a>" in signed_in.text
    assert ">My submissions</a>" in signed_in.text
    assert ">Sign in</a>" not in signed_in.text
    assert signed_in.headers.get("cache-control", "").lower() == cache


def test_api_stats_cache_control_follows_stats_ttl(client):
    live = client.get("/api/stats")
    assert live.status_code == 200
    assert live.headers.get("cache-control", "").lower() == "no-store"
    client.app.state.settings.stats_cache_seconds = 30
    cached = client.get("/api/stats")
    assert cached.status_code == 200
    cache = cached.headers.get("cache-control", "").lower()
    assert "public" in cache
    assert "max-age=30" in cache
    assert "papers_indexed" in cached.json()


def test_homepage_snapshot_survives_a_memory_reset(client):
    _enable_snapshot(client)
    _confirm_paper(client, doi="10.9/snap-shared", title="SNAPSHOT-SHARED confirmed study")
    first = client.get("/")
    assert "SNAPSHOT-SHARED confirmed study" in first.text
    drop_homepage_snapshot_memory()
    _confirm_paper(client, doi="10.9/snap-shared-later", title="SNAPSHOT-SHARED-LATER confirmed study")
    second = client.get("/")
    assert "SNAPSHOT-SHARED confirmed study" in second.text
    assert "SNAPSHOT-SHARED-LATER confirmed study" not in second.text


def test_empty_database_homepage_snapshot_is_safe(client):
    _enable_snapshot(client)
    page = client.get("/")
    assert page.status_code == 200
    assert "No confirmed findings yet." in page.text
    assert "Studies indexed" in page.text
    session = client.app.state.Session()
    try:
        row = session.get(HomepageSnapshot, SNAPSHOT_NAME)
        assert row is not None
        assert row.payload["findings"] == []
        assert row.payload["leaders"] == []
        assert row.payload["stats"]["papers"] == 0
        assert row.payload["leaderboards"]["all"] == []
        assert row.payload["leaderboards"]["7d"] == []
        assert row.payload["leaderboards"]["30d"] == []
    finally:
        session.close()


def test_homepage_snapshot_round_trip_on_this_database(client):
    _enable_snapshot(client)
    _confirm_paper(client, doi="10.9/snap-round", title="SNAPSHOT-ROUND confirmed study")
    first = client.get("/")
    assert "SNAPSHOT-ROUND confirmed study" in first.text
    session = client.app.state.Session()
    try:
        row = session.get(HomepageSnapshot, SNAPSHOT_NAME)
        assert row is not None
        dialect = session.get_bind().dialect.name
        assert dialect in {"sqlite", "postgresql"}
        payload = dict(row.payload)
        findings = [dict(paper) for paper in payload["findings"]]
        findings[0]["title"] = "Stored snapshot study"
        payload["findings"] = findings
        row.payload = payload
        session.commit()
        stored = session.get(HomepageSnapshot, SNAPSHOT_NAME)
        assert stored is not None
        assert stored.payload["findings"][0]["title"] == "Stored snapshot study"
    finally:
        session.close()
    drop_homepage_snapshot_memory()
    page = client.get("/")
    assert page.status_code == 200
    assert "Stored snapshot study" in page.text
    assert "SNAPSHOT-ROUND confirmed study" not in page.text
