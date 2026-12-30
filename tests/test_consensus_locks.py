"""Submission must not wait on consensus job locks."""

import threading
import time

import pytest
from sqlalchemy import select, text

from publicpapers.jobs.consensus import run_consensus
from publicpapers.ledger import SEQ_LOCK
from publicpapers.models import Item, Lease, Paper
from publicpapers.service import recompute_papers, utcnow
from tests.test_api import MEAN_OK, add_paper, auth, lease_and_submit, make_user


def _open_lease_id(client, login: str, item_id: str) -> str:
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor

        contributor = session.scalar(select(Contributor).where(Contributor.github_login == login))
        lease = session.scalar(
            select(Lease).where(
                Lease.contributor_id == contributor.id,
                Lease.item_id == item_id,
                Lease.submitted_at.is_(None),
                Lease.released_at.is_(None),
            )
        )
        if lease is None:
            lease = Lease(
                id=__import__("publicpapers.service", fromlist=["new_id"]).new_id(),
                contributor_id=contributor.id,
                item_id=item_id,
                created_at=utcnow(),
                expires_at=utcnow() + __import__("datetime").timedelta(minutes=30),
            )
            session.add(lease)
            session.commit()
        return lease.id
    finally:
        session.close()


def _post_submission(client, login: str, lease_id: str):
    return client.post(
        "/api/submissions",
        headers=auth(login),
        json={
            "lease_id": lease_id,
            "model": "test-model",
            "quote": MEAN_OK,
            "extraction": {"check": "grim", "mean": "5.20", "n": 10},
            "label": "consistent",
        },
    )


def test_submission_does_not_wait_on_seq_lock(client):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("advisory locks are a postgres behavior")
    item_ids = add_paper(
        client,
        doi="10.9/seq-submit",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )
    make_user(client, "seq-submit")
    lease_id = _open_lease_id(client, "seq-submit", item_ids[0])
    holder = engine.connect()
    try:
        holder.execute(text("SELECT pg_advisory_lock(:key)"), {"key": SEQ_LOCK})
        holder.commit()
        started = time.monotonic()
        submitted = _post_submission(client, "seq-submit", lease_id)
        elapsed = time.monotonic() - started
    finally:
        holder.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": SEQ_LOCK})
        holder.close()
    assert submitted.status_code == 200, submitted.text
    assert elapsed < 2.5


def test_consensus_batch_skips_busy_lock_and_submission_succeeds(client):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("row locks are a postgres behavior")
    client.app.state.settings.clean_pass_weight = 1
    client.app.state.settings.min_model_families = 1
    item_ids = add_paper(
        client,
        doi="10.9/consensus-lock",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )
    make_user(client, "lock-a")
    make_user(client, "lock-b")
    first = lease_and_submit(
        client,
        "lock-a",
        item_ids[0],
        {"check": "grim", "mean": "5.20", "n": 10},
        MEAN_OK,
    )
    assert first.status_code == 200, first.text
    lease_id = _open_lease_id(client, "lock-b", item_ids[0])

    session = client.app.state.Session()
    try:
        paper_id = session.get(Item, item_ids[0]).paper_id
        item = session.get(Item, item_ids[0])
        item.confirmed_at = None
        item.confirmed_label = None
        item.supporter_count = 0
        session.commit()
    finally:
        session.close()

    holder = engine.connect()
    holder.execute(text("SELECT pg_advisory_lock(:key)"), {"key": SEQ_LOCK})
    holder.commit()

    consensus_error = {}
    consensus_done = threading.Event()

    def run_job():
        job = client.app.state.Session()
        try:
            run_consensus(
                job,
                client.app.state.storage,
                client.app.state.settings,
                full=True,
                budget_seconds=20,
            )
        except Exception as exc:
            consensus_error["exc"] = exc
        finally:
            job.close()
            consensus_done.set()

    job_thread = threading.Thread(target=run_job)
    job_thread.start()
    started = time.monotonic()
    submitted = _post_submission(client, "lock-b", lease_id)
    elapsed = time.monotonic() - started
    job_thread.join(timeout=20)
    holder.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": SEQ_LOCK})
    holder.close()
    assert consensus_done.is_set()
    assert "exc" not in consensus_error, consensus_error.get("exc")
    assert submitted.status_code == 200, submitted.text
    assert elapsed < 2.5
    session = client.app.state.Session()
    try:
        paper = session.get(Paper, paper_id)
        assert paper is not None
        recompute_papers(
            session,
            client.app.state.storage,
            client.app.state.settings,
            [paper_id],
            utcnow(),
        )
        session.commit()
        item = session.scalar(select(Item).where(Item.id == item_ids[0]))
        assert item is not None
    finally:
        session.close()
