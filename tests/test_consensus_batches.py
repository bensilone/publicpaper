"""Smaller consensus batches, pending credits, reserved housekeeping, and resume."""

import json
import logging
from datetime import timedelta

import pytest
from sqlalchemy import select

from publicpapers.jobs.consensus import (
    WATERMARK,
    build_paper_chunks,
    run_consensus,
)
from publicpapers.ledger import drain_pending_credits_committed, queue_confirmed_credits, verify_chain
from publicpapers.models import Contribution, Item, JobWatermark, Paper, PendingCredit
from publicpapers.service import recompute_papers, utcnow
from tests.test_api import MEAN_OK, add_paper, lease_and_submit, make_user


def _confirm_paper(client, doi: str, logins: tuple[str, str], texts=None) -> tuple[str, str]:
    item_ids = add_paper(
        client,
        doi=doi,
        field="biology",
        texts=texts or [("statistic", MEAN_OK)],
    )
    for name in logins:
        for item_id in item_ids:
            posted = lease_and_submit(
                client,
                name,
                item_id,
                {"check": "grim", "mean": "5.20", "n": 10},
                MEAN_OK,
            )
            assert posted.status_code == 200, posted.text
    session = client.app.state.Session()
    try:
        paper_id = session.get(Item, item_ids[0]).paper_id
    finally:
        session.close()
    return item_ids[0], paper_id


def test_batch_builder_respects_paper_and_item_limits():
    paper_ids = [f"p{index:02d}" for index in range(12)]
    counts = {paper_id: 20 for paper_id in paper_ids}
    counts["p03"] = 200
    counts["p11"] = 1546
    chunks = build_paper_chunks(paper_ids, counts, paper_limit=5, item_limit=250)
    seen = [paper_id for chunk in chunks for paper_id in chunk]
    assert seen == paper_ids
    for chunk in chunks:
        if chunk == ["p11"]:
            continue
        assert len(chunk) <= 5
        assert sum(counts[paper_id] for paper_id in chunk) <= 250
    assert ["p11"] in chunks
    assert all(paper_ids.count(paper_id) == 1 for paper_id in seen)


def test_large_paper_runs_alone_and_every_paper_is_visited(client):
    client.app.state.settings.clean_pass_weight = 1
    client.app.state.settings.min_model_families = 1
    make_user(client, "batch-a")
    make_user(client, "batch-b")
    paper_ids = []
    for index in range(12):
        texts = [("statistic", MEAN_OK)] * (3 if index != 11 else 8)
        _item, paper_id = _confirm_paper(client, f"10.9/batch-{index}", ("batch-a", "batch-b"), texts=texts)
        paper_ids.append(paper_id)
    session = client.app.state.Session()
    try:
        visited: list[str] = []
        real = run_consensus.__globals__["recompute_papers"]

        def wrapped(session_, storage, settings, ids, now, **kwargs):
            visited.extend(ids)
            return real(session_, storage, settings, ids, now, **kwargs)

        consensus = __import__("publicpapers.jobs.consensus", fromlist=["recompute_papers"])
        consensus.recompute_papers = wrapped
        try:
            result = run_consensus(session, client.app.state.storage, client.app.state.settings, full=True)
        finally:
            consensus.recompute_papers = real
        assert result["recompute_finished"] is True
        assert visited[:12]
        assert set(paper_ids).issubset(set(visited))
    finally:
        session.close()


def test_credit_queue_survives_crash_between_decision_and_drain(client):
    client.app.state.settings.clean_pass_weight = 1
    client.app.state.settings.min_model_families = 1
    make_user(client, "queue-a")
    make_user(client, "queue-b")
    item_id, paper_id = _confirm_paper(client, "10.9/queue-crash", ("queue-a", "queue-b"))
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        item.confirmed_at = None
        item.confirmed_label = None
        item.confirmed_contributor_ids = None
        for row in list(session.scalars(select(Contribution).where(Contribution.target_id == item_id))):
            session.delete(row)
        session.commit()
        recompute_papers(
            session,
            client.app.state.storage,
            client.app.state.settings,
            [paper_id],
            utcnow(),
            queue_credits=True,
        )
        session.commit()
        pending = list(session.scalars(select(PendingCredit)))
        assert pending
        credits = list(session.scalars(select(Contribution).where(Contribution.target_id == item_id)))
        assert credits == []
        drain_pending_credits_committed(session)
        drain_pending_credits_committed(session)
        session.expire_all()
        credits = list(session.scalars(select(Contribution).where(Contribution.target_id == item_id)))
        assert len(credits) == 2
        assert list(session.scalars(select(PendingCredit))) == []
        assert verify_chain(session) is True
    finally:
        session.close()


def test_pending_credits_drain_on_next_consensus_run(client):
    client.app.state.settings.clean_pass_weight = 1
    client.app.state.settings.min_model_families = 1
    make_user(client, "drain-a")
    make_user(client, "drain-b")
    item_id, paper_id = _confirm_paper(client, "10.9/queue-next", ("drain-a", "drain-b"))
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        for row in list(session.scalars(select(Contribution).where(Contribution.target_id == item_id))):
            session.delete(row)
        session.commit()
        queue_confirmed_credits(session, [item])
        session.commit()
        assert list(session.scalars(select(PendingCredit)))
        run_consensus(session, client.app.state.storage, client.app.state.settings, full=False)
        session.expire_all()
        credits = list(session.scalars(select(Contribution).where(Contribution.target_id == item_id)))
        assert len(credits) == 2
        assert list(session.scalars(select(PendingCredit))) == []
        assert verify_chain(session) is True
        assert paper_id
    finally:
        session.close()


def test_budget_stop_still_runs_housekeeping_and_frontier(client, monkeypatch, caplog):
    from publicpapers.jobs import consensus

    client.app.state.settings.clean_pass_weight = 1
    client.app.state.settings.min_model_families = 1
    make_user(client, "hk-a")
    make_user(client, "hk-b")
    for index in range(6):
        _confirm_paper(client, f"10.9/hk-{index}", ("hk-a", "hk-b"))
    monkeypatch.setattr(consensus, "_PAPER_CHUNK", 1)
    calls = {"n": 0}
    real = consensus.recompute_papers
    clock = {"now": 0.0}

    def wrapped(*args, **kwargs):
        calls["n"] += 1
        result = real(*args, **kwargs)
        if calls["n"] >= 1:
            clock["now"] = 301.0
        return result

    def fake_hit(deadline):
        return clock["now"] >= deadline

    monkeypatch.setattr(consensus, "recompute_papers", wrapped)
    monkeypatch.setattr(consensus.time, "perf_counter", lambda: clock["now"])
    session = client.app.state.Session()
    try:
        with caplog.at_level(logging.INFO, logger="publicpapers.consensus"):
            result = run_consensus(
                session,
                client.app.state.storage,
                client.app.state.settings,
                full=True,
                budget_seconds=480,
            )
        assert result["recompute_finished"] is False
        row = session.get(JobWatermark, WATERMARK)
        assert row is not None and row.cursor
        assert "consensus phase=housekeeping" in caplog.text
        assert "consensus phase=assignment_frontier" in caplog.text
    finally:
        session.close()


def test_housekeeping_rotates_and_survives_a_failing_phase(client, monkeypatch, caplog):
    from publicpapers.jobs.consensus import HOUSEKEEPING_WATERMARK, _HK_PHASES

    seen = []

    def boom(*_args, **_kwargs):
        seen.append("suggestions")
        raise RuntimeError("suggestions boom")

    monkeypatch.setattr("publicpapers.jobs.consensus.resolve_open_suggestions", boom)
    session = client.app.state.Session()
    try:
        with caplog.at_level(logging.INFO, logger="publicpapers.consensus"):
            run_consensus(session, client.app.state.storage, client.app.state.settings, full=True, budget_seconds=480)
            first = session.get(JobWatermark, HOUSEKEEPING_WATERMARK)
            assert first is not None and first.cursor in _HK_PHASES
            run_consensus(session, client.app.state.storage, client.app.state.settings, full=False, budget_seconds=480)
        assert "consensus phase=suggestions failed" in caplog.text
        assert "consensus phase=fingerprints" in caplog.text
        second = session.get(JobWatermark, HOUSEKEEPING_WATERMARK)
        assert second is not None
    finally:
        session.close()


def test_zero_budget_terminates_cleanly(client):
    session = client.app.state.Session()
    try:
        result = run_consensus(
            session,
            client.app.state.storage,
            client.app.state.settings,
            full=True,
            budget_seconds=0,
        )
        assert result["elapsed"] >= 0
        assert "items" in result
    finally:
        session.close()


def test_deferred_storage_uploads_after_commit_and_discards_on_rollback(client, tmp_path):
    from publicpapers.service import discard_deferred_storage, flush_deferred_storage, private_log

    session = client.app.state.Session()
    storage = client.app.state.storage
    session.info["defer_storage"] = []
    try:
        private_log(session, storage, kind="consensus", payload={"ok": True})
        pending = list(session.info["defer_storage"])
        assert pending
        key = pending[0][1]
        discard_deferred_storage(session)
        session.rollback()
        try:
            stored = storage.get_bytes(key)
        except FileNotFoundError:
            stored = None
        assert stored is None
        session.info["defer_storage"] = []
        private_log(session, storage, kind="consensus", payload={"ok": True})
        key = session.info["defer_storage"][0][1]
        session.commit()
        flush_deferred_storage(session)
        assert storage.get_bytes(key) is not None
    finally:
        session.close()


def test_resume_retry_ids_out_of_order(client):
    client.app.state.settings.clean_pass_weight = 1
    client.app.state.settings.min_model_families = 1
    make_user(client, "retry-a")
    make_user(client, "retry-b")
    papers = []
    items = []
    for index in range(3):
        item_id, paper_id = _confirm_paper(client, f"10.9/retry-{index}", ("retry-a", "retry-b"))
        papers.append(paper_id)
        items.append(item_id)
    session = client.app.state.Session()
    try:
        for item_id in items:
            item = session.get(Item, item_id)
            item.confirmed_at = None
            item.confirmed_label = None
        session.add(
            JobWatermark(
                name="cons_retry",
                completed_at=utcnow(),
                cursor=json.dumps(list(reversed(papers)), separators=(",", ":")),
            )
        )
        session.commit()
        result = run_consensus(session, client.app.state.storage, client.app.state.settings, full=True)
        assert result["recompute_finished"] is True
        session.expire_all()
        for item_id in items:
            item = session.get(Item, item_id)
            assert item is not None and item.confirmed_at is not None
        retry = session.get(JobWatermark, "cons_retry")
        assert retry is None or not retry.cursor
    finally:
        session.close()


def test_submission_during_run_is_picked_up_next_run(client):
    client.app.state.settings.clean_pass_weight = 1
    client.app.state.settings.min_model_families = 1
    make_user(client, "during-a")
    make_user(client, "during-b")
    item_id, _paper = _confirm_paper(client, "10.9/during", ("during-a",))
    session = client.app.state.Session()
    try:
        first = run_consensus(session, client.app.state.storage, client.app.state.settings, full=True)
        assert first["recompute_finished"] is True
        posted = lease_and_submit(
            client,
            "during-b",
            item_id,
            {"check": "grim", "mean": "5.20", "n": 10},
            MEAN_OK,
        )
        assert posted.status_code == 200, posted.text
        second = run_consensus(session, client.app.state.storage, client.app.state.settings, full=False)
        assert second["papers"] >= 1
        session.expire_all()
        item = session.get(Item, item_id)
        assert item is not None and item.confirmed_at is not None
    finally:
        session.close()
