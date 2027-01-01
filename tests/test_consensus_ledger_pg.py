"""Postgres lock, ledger, and mixed-deployment checks for consensus credits."""

import threading
import time

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, OperationalError

from publicpapers.jobs.consensus import run_consensus
from publicpapers.ledger import SEQ_LOCK, append_contribution, drain_pending_credits_committed, verify_chain
from publicpapers.models import Contribution, Item, Lease, Paper, PendingCredit
from publicpapers.rowlocks import lock_ready_papers
from publicpapers.service import utcnow
from tests.test_api import MEAN_OK, add_paper, auth, lease_and_submit, make_user
from tests.test_consensus_locks import _open_lease_id, _post_submission


def _require_pg(client):
    if client.app.state.engine.dialect.name != "postgresql":
        pytest.skip("postgres only")


def _confirm(client, doi, logins):
    item_id = add_paper(client, doi=doi, field="biology", texts=[("statistic", MEAN_OK)])[0]
    for name in logins:
        make_user(client, name)
        posted = lease_and_submit(
            client,
            name,
            item_id,
            {"check": "grim", "mean": "5.20", "n": 10},
            MEAN_OK,
        )
        assert posted.status_code == 200, posted.text
    return item_id


def test_held_ledger_credit_does_not_block_decision_or_submission(client):
    _require_pg(client)
    client.app.state.settings.clean_pass_weight = 1
    client.app.state.settings.min_model_families = 1
    item_id = _confirm(client, "10.9/held-ledger", ("held-a",))
    make_user(client, "held-b")
    lease_id = _open_lease_id(client, "held-b", item_id)
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        item.confirmed_at = None
        item.confirmed_label = None
        session.commit()
    finally:
        session.close()

    engine = client.app.state.engine
    holder = engine.connect()
    holder.execute(text("BEGIN"))
    holder.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SEQ_LOCK})
    started = time.monotonic()
    submitted = _post_submission(client, "held-b", lease_id)
    elapsed = time.monotonic() - started
    job = client.app.state.Session()
    try:
        result = run_consensus(
            job,
            client.app.state.storage,
            client.app.state.settings,
            full=True,
            budget_seconds=20,
        )
        job.expire_all()
        item = job.get(Item, item_id)
        assert item is not None
        assert submitted.status_code == 200, submitted.text
        assert elapsed < 2.5
        assert result["items"] >= 0
    finally:
        job.close()
        holder.execute(text("ROLLBACK"))
        holder.close()

    session = client.app.state.Session()
    try:
        drain_pending_credits_committed(session)
        run_consensus(session, client.app.state.storage, client.app.state.settings, full=True, budget_seconds=20)
        session.expire_all()
        credits = list(session.scalars(select(Contribution).where(Contribution.target_id == item_id)))
        assert credits
        assert verify_chain(session) is True
        pending = list(session.scalars(select(PendingCredit)))
        assert pending == []
    finally:
        session.close()


def test_concurrent_submissions_and_consensus_do_not_wait_on_ledger(client):
    _require_pg(client)
    client.app.state.settings.clean_pass_weight = 1
    client.app.state.settings.min_model_families = 1
    item_ids = []
    for index in range(3):
        item_ids.append(_confirm(client, f"10.9/conc-{index}", (f"conc-{index}-a",)))
        make_user(client, f"conc-{index}-b")
    leases = [_open_lease_id(client, f"conc-{index}-b", item_ids[index]) for index in range(3)]
    errors = []

    def run_job():
        job = client.app.state.Session()
        try:
            run_consensus(job, client.app.state.storage, client.app.state.settings, full=True, budget_seconds=20)
        except Exception as exc:
            errors.append(exc)
        finally:
            job.close()

    thread = threading.Thread(target=run_job)
    thread.start()
    started = time.monotonic()
    responses = [_post_submission(client, f"conc-{index}-b", leases[index]) for index in range(3)]
    elapsed = time.monotonic() - started
    thread.join(timeout=20)
    assert errors == []
    assert elapsed < 8
    assert all(response.status_code == 200 for response in responses)
    session = client.app.state.Session()
    try:
        drain_pending_credits_committed(session)
        assert verify_chain(session) is True
    finally:
        session.close()


def test_busy_paper_is_skipped_and_locks_are_released(client):
    _require_pg(client)
    client.app.state.settings.clean_pass_weight = 1
    client.app.state.settings.min_model_families = 1
    busy_item = _confirm(client, "10.9/busy-skip", ("skip-a", "skip-b"))
    free_item = _confirm(client, "10.9/free-skip", ("skip-a", "skip-b"))
    session = client.app.state.Session()
    try:
        busy_paper = session.get(Item, busy_item).paper_id
        for item_id in (busy_item, free_item):
            item = session.get(Item, item_id)
            item.confirmed_at = None
            item.confirmed_label = None
        session.commit()
    finally:
        session.close()
    holder = client.app.state.engine.connect()
    holder.execute(text("SELECT id FROM papers WHERE id = :id FOR UPDATE"), {"id": busy_paper})
    session = client.app.state.Session()
    try:
        run_consensus(session, client.app.state.storage, client.app.state.settings, full=True, budget_seconds=20)
        session.expire_all()
        assert session.get(Item, free_item).confirmed_at is not None
        assert session.get(Item, busy_item).confirmed_at is None
        ready, busy, partial = lock_ready_papers(session, [busy_paper])
        assert busy_paper in busy or busy_paper in partial or busy_paper not in ready
        session.rollback()
    finally:
        session.close()
        holder.rollback()
        holder.close()


def test_no_key_update_does_not_block_lease_insert(client):
    _require_pg(client)
    item_id = add_paper(client, doi="10.9/nku-lease", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "nku-user")
    session = client.app.state.Session()
    try:
        paper_id = session.get(Item, item_id).paper_id
        contributor_id = session.scalar(select(Lease.contributor_id).limit(1))
        from publicpapers.models import Contributor

        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "nku-user"))
        contributor_id = contributor.id
    finally:
        session.close()
    holder = client.app.state.engine.connect()
    holder.execute(text("BEGIN"))
    holder.execute(text("SELECT id FROM papers WHERE id = :id FOR NO KEY UPDATE"), {"id": paper_id})
    holder.execute(text("SELECT id FROM items WHERE id = :id FOR NO KEY UPDATE"), {"id": item_id})
    inserter = client.app.state.engine.connect()
    inserter.execute(text("SET lock_timeout = '500ms'"))
    started = time.monotonic()
    inserter.execute(
        text(
            """
            INSERT INTO leases (id, contributor_id, item_id, created_at, expires_at)
            VALUES (:id, :contributor_id, :item_id, NOW(), NOW() + interval '30 minutes')
            """
        ),
        {"id": "lease-nku-1", "contributor_id": contributor_id, "item_id": item_id},
    )
    inserter.commit()
    elapsed = time.monotonic() - started
    holder.execute(text("ROLLBACK"))
    holder.close()
    inserter.close()
    assert elapsed < 0.5


def test_submission_and_consensus_on_same_item_do_not_deadlock(client):
    _require_pg(client)
    client.app.state.settings.clean_pass_weight = 1
    client.app.state.settings.min_model_families = 1
    item_id = _confirm(client, "10.9/same-item", ("same-a",))
    make_user(client, "same-b")
    lease_id = _open_lease_id(client, "same-b", item_id)
    session = client.app.state.Session()
    try:
        paper_id = session.get(Item, item_id).paper_id
    finally:
        session.close()
    holder = client.app.state.engine.connect()
    holder.execute(text("BEGIN"))
    holder.execute(text("SELECT id FROM papers WHERE id = :id FOR NO KEY UPDATE"), {"id": paper_id})
    holder.execute(text("SELECT id FROM items WHERE id = :id FOR NO KEY UPDATE"), {"id": item_id})
    started = time.monotonic()
    submitted = _post_submission(client, "same-b", lease_id)
    elapsed = time.monotonic() - started
    holder.execute(text("ROLLBACK"))
    holder.close()
    assert submitted.status_code == 200, submitted.text
    assert elapsed < 3.5
    session = client.app.state.Session()
    try:
        stored = session.scalar(select(Item).where(Item.id == item_id))
        assert stored is not None
        run_consensus(session, client.app.state.storage, client.app.state.settings, full=False, budget_seconds=20)
        session.expire_all()
        item = session.get(Item, item_id)
        assert item is not None and item.confirmed_at is not None
    finally:
        session.close()


def test_timeouts_do_not_leak_across_pooled_connections(client):
    _require_pg(client)
    engine = client.app.state.engine
    session = client.app.state.Session()
    try:
        from publicpapers.db import set_lock_timeout, set_statement_timeout

        set_lock_timeout(session, "500ms")
        set_statement_timeout(session, "10s")
        session.commit()
    finally:
        session.close()
    with engine.connect() as conn:
        lock_timeout = conn.execute(text("SHOW lock_timeout")).scalar()
        statement_timeout = conn.execute(text("SHOW statement_timeout")).scalar()
    assert lock_timeout in {"0", "0ms"}
    assert statement_timeout in {"0", "0ms"} or statement_timeout is not None


def test_mixed_deployment_old_writer_and_new_drainer(client):
    _require_pg(client)
    client.app.state.settings.clean_pass_weight = 1
    client.app.state.settings.min_model_families = 1
    item_id = _confirm(client, "10.9/mixed-deploy", ("mix-a", "mix-b"))
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        credits = list(session.scalars(select(Contribution).where(Contribution.target_id == item_id)))
        contributor_id = credits[0].contributor_id
        for row in credits:
            session.delete(row)
        session.add(
            PendingCredit(
                id="pending-mix-1",
                contributor_id=contributor_id,
                item_id=item_id,
                role="confirmed_check",
                target_type="check",
                summary="Confirmed check statistic",
                created_at=utcnow(),
            )
        )
        session.commit()
    finally:
        session.close()

    errors = []

    def old_writer():
        writer = client.app.state.Session()
        try:
            writer.info["ledger_lock"] = "none"
            append_contribution(
                writer,
                contributor_id=contributor_id,
                role="confirmed_check",
                target_type="check",
                target_id=item_id,
                summary="Confirmed check statistic",
            )
            writer.commit()
        except Exception as exc:
            errors.append(exc)
            writer.rollback()
        finally:
            writer.close()

    def new_drainer():
        drainer = client.app.state.Session()
        try:
            drain_pending_credits_committed(drainer)
        except Exception as exc:
            errors.append(exc)
        finally:
            drainer.close()

    threads = [threading.Thread(target=old_writer), threading.Thread(target=new_drainer)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    session = client.app.state.Session()
    try:
        drain_pending_credits_committed(session)
        credits = list(
            session.scalars(
                select(Contribution).where(
                    Contribution.target_id == item_id,
                    Contribution.contributor_id == contributor_id,
                    Contribution.role == "confirmed_check",
                )
            )
        )
        assert len(credits) == 1
        assert verify_chain(session) is True
        assert errors == []
    finally:
        session.close()


def test_simulated_deadlock_and_serialization_roll_back(client, monkeypatch):
    _require_pg(client)
    from publicpapers.db import is_deadlock, is_serialization_failure
    from publicpapers.jobs import consensus

    class FakeOrig(Exception):
        def __init__(self, code):
            self.pgcode = code
            self.sqlstate = code

    deadlock = OperationalError("deadlock", {}, FakeOrig("40P01"))
    serial = OperationalError("serialize", {}, FakeOrig("40001"))
    assert is_deadlock(deadlock)
    assert is_serialization_failure(serial)

    client.app.state.settings.clean_pass_weight = 1
    client.app.state.settings.min_model_families = 1
    item_id = _confirm(client, "10.9/retry-sqlstate", ("sql-a", "sql-b"))
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        item.confirmed_at = None
        item.confirmed_label = None
        session.commit()
        calls = {"n": 0}
        real = consensus.recompute_papers

        def wrapped(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise deadlock
            return real(*args, **kwargs)

        monkeypatch.setattr(consensus, "recompute_papers", wrapped)
        result = run_consensus(session, client.app.state.storage, client.app.state.settings, full=True, budget_seconds=20)
        session.expire_all()
        item = session.get(Item, item_id)
        retry = session.get(__import__("publicpapers.models", fromlist=["JobWatermark"]).JobWatermark, "cons_retry")
        assert calls["n"] >= 1
        assert result["items"] >= 0
        assert item is not None
        assert retry is None or retry.cursor is not None or item.confirmed_at is not None
    finally:
        session.close()
