"""Request timeouts, lock order, and fetches that must not stall the instance."""

from __future__ import annotations

import asyncio
import threading
import time

import httpx
import pytest
from sqlalchemy import select, text

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.references import ResolvedWork
from publicpapers.checks.rng.sources import fetch_public_url
from publicpapers.db import init_db
from publicpapers.ledger import SEQ_LOCK
from publicpapers.models import Contributor, Item, Lease
from publicpapers.service import _contributor_advisory_key, utcnow
from tests.test_api import MEAN_OK, add_paper, auth, lease_and_submit, make_user

REFERENCE = "Jane Doe. Sleep and serotonin in healthy adults. 2014."
REFERENCE_EXTRACTION = {
    "check": "reference",
    "title": "Sleep and serotonin in healthy adults",
    "authors": ["Jane Doe"],
    "year": 2014,
}


def _contributor_id(client, login: str) -> str:
    session = client.app.state.Session()
    try:
        person = session.scalar(select(Contributor).where(Contributor.github_login == login))
        assert person is not None
        return person.id
    finally:
        session.close()


def _stub_resolver(client, monkeypatch, on_resolve=None):
    def resolve(extraction, citation=None):
        del extraction, citation
        if on_resolve is not None:
            on_resolve()
        return ResolvedWork(found=False)

    monkeypatch.setattr(client.app.state.resolver, "resolve", resolve)


def test_assignment_lock_timeout_returns_503_and_health_stays_up(client):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("row lock timeouts are a postgres behavior")
    add_paper(client, doi="10.9/lock-assign", field="biology", texts=[("statistic", MEAN_OK)])
    make_user(client, "lock-assign")
    client.put(
        "/api/me/preferences",
        headers=auth("lock-assign"),
        json={"fields": ["biology"], "recency": "any"},
    )
    contributor_id = _contributor_id(client, "lock-assign")
    holder = engine.connect()
    health_ms: list[float] = []
    stop = threading.Event()

    def ping_health():
        while not stop.is_set():
            started = time.monotonic()
            response = client.get("/health")
            health_ms.append(time.monotonic() - started)
            assert response.status_code == 200
            time.sleep(0.05)

    watcher = threading.Thread(target=ping_health)
    try:
        holder.execute(text("BEGIN"))
        holder.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": _contributor_advisory_key(contributor_id)},
        )
        watcher.start()
        started = time.monotonic()
        blocked = client.post("/api/assignments", headers=auth("lock-assign"), json={})
        elapsed = time.monotonic() - started
    finally:
        stop.set()
        watcher.join(timeout=2)
        holder.execute(text("ROLLBACK"))
        holder.close()
    assert blocked.status_code == 503, blocked.text
    assert blocked.json()["error"] == "unavailable"
    assert blocked.headers.get("retry-after") == "2"
    assert elapsed < 8
    assert health_ms
    assert max(health_ms) < 1.5


def test_release_lock_timeout_returns_503(client):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("row lock timeouts are a postgres behavior")
    add_paper(
        client,
        doi="10.9/lock-release",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )
    make_user(client, "lock-release")
    client.put(
        "/api/me/preferences",
        headers=auth("lock-release"),
        json={"fields": ["biology"], "recency": "any"},
    )
    assigned = client.post("/api/assignments", headers=auth("lock-release"), json={})
    assert assigned.status_code == 200, assigned.text
    lease_id = assigned.json()["lease_id"]
    holder = engine.connect()
    try:
        holder.execute(text("BEGIN"))
        holder.execute(text("SELECT id FROM leases WHERE id = :id FOR UPDATE"), {"id": lease_id})
        started = time.monotonic()
        blocked = client.post(
            f"/api/assignments/{lease_id}/release",
            headers=auth("lock-release"),
            json={"reason": "skip"},
        )
        elapsed = time.monotonic() - started
        health = client.get("/health")
    finally:
        holder.execute(text("ROLLBACK"))
        holder.close()
    assert blocked.status_code == 503, blocked.text
    assert blocked.headers.get("retry-after") == "2"
    assert elapsed < 8
    assert health.status_code == 200


def test_resolver_is_not_called_while_contributor_row_is_locked(client, monkeypatch):
    item_ids = add_paper(
        client,
        doi="10.9/lock-eval",
        field="biology",
        texts=[("reference", REFERENCE)],
    )
    make_user(client, "lock-eval")
    seen = {"locked": False}

    def during_resolve():
        engine = client.app.state.engine
        if engine.dialect.name != "postgresql":
            return
        probe = engine.connect()
        try:
            probe.execute(text("BEGIN"))
            probe.execute(text("SET LOCAL lock_timeout = '200ms'"))
            probe.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": _contributor_advisory_key(_contributor_id(client, "lock-eval"))},
            )
            probe.execute(text("ROLLBACK"))
        except Exception:
            seen["locked"] = True
            try:
                probe.execute(text("ROLLBACK"))
            except Exception:
                pass
        finally:
            probe.close()

    _stub_resolver(client, monkeypatch, during_resolve)
    submitted = lease_and_submit(
        client,
        "lock-eval",
        item_ids[0],
        REFERENCE_EXTRACTION,
        REFERENCE,
        label="reference_unresolved",
    )
    assert submitted.status_code == 200, submitted.text
    assert seen["locked"] is False


def test_resolver_runs_before_contributor_lock(client, monkeypatch):
    item_ids = add_paper(
        client,
        doi="10.9/eval-order",
        field="biology",
        texts=[("reference", REFERENCE)],
    )
    make_user(client, "eval-order")
    order: list[str] = []
    original_lock = __import__("publicpapers.service", fromlist=["_lock_contributor"])._lock_contributor

    def lock(session, contributor):
        order.append("lock")
        return original_lock(session, contributor)

    monkeypatch.setattr("publicpapers.service._lock_contributor", lock)
    _stub_resolver(client, monkeypatch, lambda: order.append("resolve"))
    submitted = lease_and_submit(
        client,
        "eval-order",
        item_ids[0],
        REFERENCE_EXTRACTION,
        REFERENCE,
        label="reference_unresolved",
    )
    assert submitted.status_code == 200, submitted.text
    assert "resolve" in order
    assert "lock" in order
    assert order.index("resolve") < order.index("lock")


def test_slow_assignment_does_not_stall_health(client, monkeypatch):
    add_paper(client, doi="10.9/slow-assign", field="biology", texts=[("statistic", MEAN_OK)])
    make_user(client, "slow-assign")
    client.put(
        "/api/me/preferences",
        headers=auth("slow-assign"),
        json={"fields": ["biology"], "recency": "any"},
    )
    original = __import__("publicpapers.service", fromlist=["assign_item"]).assign_item

    def slow_assign(*args, **kwargs):
        time.sleep(1.2)
        return original(*args, **kwargs)

    monkeypatch.setattr("publicpapers.app.assign_item", slow_assign)

    async def exercise():
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as async_client:
            assign_task = asyncio.create_task(
                async_client.post("/api/assignments", headers=auth("slow-assign"), json={})
            )
            await asyncio.sleep(0.2)
            started = time.monotonic()
            health = await async_client.get("/health")
            health_elapsed = time.monotonic() - started
            assigned = await assign_task
            return health, health_elapsed, assigned

    health, health_elapsed, assigned = asyncio.run(exercise())
    assert health.status_code == 200
    assert health_elapsed < 0.8
    assert assigned.status_code == 200, assigned.text


def test_startup_skips_when_seq_lock_is_held(client):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("advisory locks are a postgres behavior")
    paper_ids = add_paper(
        client,
        doi="10.9/seq-boot",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )
    make_user(client, "seq-boot")
    session = client.app.state.Session()
    try:
        item = session.get(Item, paper_ids[0])
        person = session.scalar(select(Contributor).where(Contributor.github_login == "seq-boot"))
        item.confirmed_at = utcnow()
        item.confirmed_label = "consistent"
        item.confirmed_contributor_ids = [person.id]
        session.commit()
    finally:
        session.close()
    holder = engine.connect()
    started = time.monotonic()
    try:
        holder.execute(text("SELECT pg_advisory_lock(:key)"), {"key": SEQ_LOCK})
        holder.commit()
        init_db(engine, corpus_indexes=False)
        elapsed = time.monotonic() - started
    finally:
        holder.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": SEQ_LOCK})
        holder.close()
    assert elapsed < 12


def test_fetch_public_url_streams_and_caps_bytes(monkeypatch):
    class _Stream:
        status_code = 200
        headers = {}

        def iter_bytes(self):
            yield b"a" * 3_000_000
            yield b"b" * 3_000_000

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Client:
        def __init__(self, *args, **kwargs):
            del args, kwargs

        def stream(self, *args, **kwargs):
            del args, kwargs
            return _Stream()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("publicpapers.checks.rng.sources._require_public", lambda url, deadline=None: "8.8.8.8")
    monkeypatch.setattr("publicpapers.checks.rng.sources.httpx.Client", _Client)
    with pytest.raises(ExtractionError) as caught:
        fetch_public_url("https://example.com/data.csv")
    assert caught.value.code == "source_too_large"


def test_make_engine_defaults_omit_idle_in_transaction_timeout(client, monkeypatch):
    from publicpapers.db import WEB_IDLE_IN_TRANSACTION, apply_request_timeouts, make_engine

    engine = client.app.state.engine
    url = engine.url.render_as_string(hide_password=False)
    job_engine = make_engine(url if engine.dialect.name == "postgresql" else "sqlite+pysqlite:///:memory:")
    try:
        if job_engine.dialect.name == "postgresql":
            with job_engine.connect() as conn:
                shown = conn.execute(text("SHOW idle_in_transaction_session_timeout")).scalar()
            assert shown in {"0", "0ms"}
        else:
            assert "idle_in_transaction_session_timeout" not in str(job_engine.url)
    finally:
        job_engine.dispose()

    seen: list[str | None] = []
    original = apply_request_timeouts

    def wrapped(session, **kwargs):
        seen.append(kwargs.get("idle"))
        return original(session, **kwargs)

    monkeypatch.setattr("publicpapers.app.apply_request_timeouts", wrapped)
    response = client.get("/api/stats")
    assert response.status_code == 200
    assert WEB_IDLE_IN_TRANSACTION in seen

    if engine.dialect.name == "postgresql":
        statements: list[str] = []

        def before(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        from sqlalchemy import event

        event.listen(engine, "before_cursor_execute", before)
        try:
            session = client.app.state.Session()
            try:
                apply_request_timeouts(session, idle=WEB_IDLE_IN_TRANSACTION)
                shown = session.execute(text("SHOW idle_in_transaction_session_timeout")).scalar()
            finally:
                session.close()
        finally:
            event.remove(engine, "before_cursor_execute", before)
        assert any("idle_in_transaction_session_timeout" in statement for statement in statements)
        assert shown not in {"0", "0ms", None}


def test_resolve_returns_before_slow_getaddrinfo_finishes(monkeypatch):
    import socket

    from publicpapers.checks.rng.sources import _resolve

    def slow_lookup(*args, **kwargs):
        del args, kwargs
        time.sleep(2)
        raise socket.gaierror("slow lookup")

    monkeypatch.setattr("publicpapers.checks.rng.sources.socket.getaddrinfo", slow_lookup)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        _resolve("example.com", 443, 0.1)
    elapsed = time.monotonic() - started
    assert elapsed < 0.8


def test_fetch_public_url_honors_dns_timeout(monkeypatch):
    import socket

    def slow_lookup(*args, **kwargs):
        del args, kwargs
        time.sleep(2)
        raise socket.gaierror("slow lookup")

    monkeypatch.setattr("publicpapers.checks.rng.sources.socket.getaddrinfo", slow_lookup)
    monkeypatch.setattr("publicpapers.checks.rng.sources._DNS_TIMEOUT", 0.1)
    started = time.monotonic()
    with pytest.raises(ExtractionError) as caught:
        fetch_public_url("https://example.com/data.csv")
    elapsed = time.monotonic() - started
    assert caught.value.code == "source_unavailable"
    assert elapsed < 0.8


def test_release_after_submit_still_conflicts(client):
    item_ids = add_paper(
        client,
        doi="10.9/release-order",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )
    make_user(client, "release-order")
    submitted = lease_and_submit(
        client,
        "release-order",
        item_ids[0],
        {"check": "grim", "mean": "5.20", "n": 10},
        "mean score of 5.20 (N = 10)",
    )
    assert submitted.status_code == 200, submitted.text
    session = client.app.state.Session()
    try:
        lease = session.scalar(select(Lease).where(Lease.item_id == item_ids[0]))
        lease_id = lease.id
    finally:
        session.close()
    released = client.post(
        f"/api/assignments/{lease_id}/release",
        headers=auth("release-order"),
        json={},
    )
    assert released.status_code == 409
    assert released.json()["error"] == "lease_already_submitted"
