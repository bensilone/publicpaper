"""Budget stop, resume, incremental housekeeping, and batched confirmation credits."""

import logging
from datetime import timedelta

from sqlalchemy import event, select

from publicpapers.jobs import consensus
from publicpapers.jobs.consensus import (
    FINGERPRINT_WATERMARK,
    MIXED_WATERMARK,
    WATERMARK,
    run_consensus,
)
from publicpapers.ledger import credit_confirmed_items
from publicpapers.models import Contribution, Item, JobWatermark, Paper, Submission
from publicpapers.service import (
    backfill_normalized_fingerprints,
    canonical_not_applicable_fingerprint,
    mixed_label_unconfirmed_paper_ids,
    utcnow,
)
from tests.test_api import MEAN_OK, add_paper, confirm_model, lease_and_submit, make_user
from tests.test_fingerprint_backfill import TABLE, _store_legacy_na
from tests.test_hardening import _store_submission


def _snapshot(session) -> dict:
    session.expire_all()
    items = {
        item.id: (
            item.confirmed_label,
            item.confirmed_fingerprint,
            item.supporter_count,
            item.confirmed_at is not None,
        )
        for item in session.scalars(select(Item).where(Item.is_hidden_test.is_(False)))
    }
    papers = {
        paper.id: paper.confirmed_at is not None
        for paper in session.scalars(select(Paper).where(Paper.public.is_(True)))
    }
    return {"items": items, "papers": papers}


def _confirm_paper(client, doi: str, logins: tuple[str, str]) -> str:
    item_id = add_paper(client, doi=doi, field="medicine", texts=[("statistic", MEAN_OK)])[0]
    for name in logins:
        posted = lease_and_submit(
            client,
            name,
            item_id,
            {"check": "grim", "mean": "5.20", "n": 10},
            MEAN_OK,
        )
        assert posted.status_code == 200, posted.text
    return item_id


def test_budget_stop_resumes_recompute_and_matches_full(client, monkeypatch, caplog):
    client.app.state.settings.clean_pass_weight = 1
    client.app.state.settings.min_model_families = 1
    make_user(client, "ada")
    make_user(client, "bea")
    item_ids = [
        _confirm_paper(client, f"10.9/budget-{index}", ("ada", "bea"))
        for index in range(4)
    ]
    monkeypatch.setattr(consensus, "_PAPER_CHUNK", 1)
    calls = {"n": 0}
    real = consensus.recompute_papers

    def wrapped(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] >= 2:
            monkeypatch.setattr(consensus, "_budget_hit", lambda deadline: True)
        return real(*args, **kwargs)

    monkeypatch.setattr(consensus, "recompute_papers", wrapped)
    session = client.app.state.Session()
    try:
        with caplog.at_level(logging.INFO, logger="publicpapers.consensus"):
            first = run_consensus(
                session,
                client.app.state.storage,
                client.app.state.settings,
                full=True,
                budget_seconds=480,
            )
        assert first["stopped"] is True
        assert first["recompute_finished"] is False
        row = session.get(JobWatermark, WATERMARK)
        assert row is not None
        assert row.cursor
        assert "consensus budget exhausted phase=recompute" in caplog.text
        assert first["items"] < 4

        monkeypatch.setattr(consensus, "recompute_papers", real)
        monkeypatch.setattr(consensus, "_budget_hit", lambda deadline: False)
        second = run_consensus(
            session,
            client.app.state.storage,
            client.app.state.settings,
            full=False,
            budget_seconds=480,
        )
        assert second["stopped"] is False
        assert second["recompute_finished"] is True
        after = _snapshot(session)
        for item_id in item_ids:
            assert after["items"][item_id][0] == "consistent"
        row = session.get(JobWatermark, WATERMARK)
        assert row.cursor is None
        full = run_consensus(
            session,
            client.app.state.storage,
            client.app.state.settings,
            full=True,
            budget_seconds=480,
        )
        assert full["full"] is True
        assert _snapshot(session) == after
    finally:
        session.close()


def test_budget_stop_exits_zero(client, monkeypatch):
    from publicpapers.jobs.consensus import main as consensus_main

    monkeypatch.setattr(consensus, "_budget_hit", lambda deadline: True)
    monkeypatch.setenv(
        "PUBLICPAPERS_DATABASE_URL",
        client.app.state.engine.url.render_as_string(hide_password=False),
    )
    monkeypatch.setenv("PUBLICPAPERS_STORAGE_BACKEND", "local")
    monkeypatch.setenv("PUBLICPAPERS_STORAGE_DIR", client.app.state.settings.storage_dir)
    monkeypatch.setenv("PUBLICPAPERS_DEV_AUTH", "1")
    monkeypatch.setenv("PUBLICPAPERS_PUBLIC_BASE_URL", "http://localhost:8000")
    from publicpapers.config import get_settings

    get_settings.cache_clear()
    try:
        assert consensus_main([]) == 0
    finally:
        get_settings.cache_clear()


def test_fingerprint_phase_is_incremental_after_watermark(client):
    item_ids = add_paper(
        client,
        doi="10.9/fp-inc",
        field="biology",
        texts=[("table", TABLE), ("table", TABLE + " more")],
    )
    make_user(client, "fp-inc-a")
    make_user(client, "fp-inc-b")
    session = client.app.state.Session()
    try:
        _store_legacy_na(
            session,
            login="fp-inc-a",
            item_id=item_ids[0],
            reason="legacy one",
            model=confirm_model(0),
        )
        session.commit()
        first = run_consensus(session, client.app.state.storage, client.app.state.settings, full=True)
        assert first["recompute_finished"] is True
        row = session.get(JobWatermark, FINGERPRINT_WATERMARK)
        assert row is not None
        assert row.cursor is None
        stored = list(session.scalars(select(Submission).where(Submission.item_id == item_ids[0])))
        assert {item.fingerprint for item in stored} == {canonical_not_applicable_fingerprint()}

        later = _store_legacy_na(
            session,
            login="fp-inc-b",
            item_id=item_ids[1],
            reason="legacy two",
            model=confirm_model(1),
        )
        later.touched_at = utcnow() + timedelta(seconds=1)
        session.commit()
        seen: list[str] = []

        def before(conn, cursor, statement, parameters, context, executemany):
            seen.append(statement)

        engine = client.app.state.engine
        event.listen(engine, "before_cursor_execute", before)
        try:
            progress: dict = {}
            changed = backfill_normalized_fingerprints(
                session,
                since=row.completed_at,
                progress=progress,
            )
            session.commit()
        finally:
            event.remove(engine, "before_cursor_execute", before)
        assert progress["finished"] is True
        assert item_ids[1] in changed
        scans = [
            statement
            for statement in seen
            if "FROM submissions" in statement and "touched_at" in statement
        ]
        assert scans
        session.expire_all()
        rewritten = session.get(Submission, later.id)
        assert rewritten.fingerprint == canonical_not_applicable_fingerprint()
        quiet = list(session.scalars(select(Submission).where(Submission.item_id == item_ids[0])))
        assert {item.fingerprint for item in quiet} == {canonical_not_applicable_fingerprint()}
    finally:
        session.close()


def test_mixed_label_scan_is_incremental(client):
    item_id = add_paper(
        client,
        doi="10.9/mixed-inc",
        field="biology",
        texts=[("reference", "Smith J. Example study. Journal of Results. 2018.")],
    )[0]
    session = client.app.state.Session()
    try:
        fingerprint_value = "cd" * 32
        for index in range(3):
            name = f"mixed-inc-{index}"
            make_user(client, name)
            _store_submission(
                session,
                login=name,
                item_id=item_id,
                extraction={"check": "reference", "title": "Example study", "authors": ["Smith J"], "year": 2018},
                quote="Smith J. Example study. Journal of Results. 2018.",
                label="consistent" if index < 2 else "reference_unresolved",
                fingerprint_value=fingerprint_value,
                model=confirm_model(index),
                evidence={"check": "reference"},
            )
        session.commit()
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/mixed-inc"))
        assert paper.id in mixed_label_unconfirmed_paper_ids(session)
        future = utcnow() + timedelta(days=1)
        assert mixed_label_unconfirmed_paper_ids(session, since=future) == []
        run_consensus(session, client.app.state.storage, client.app.state.settings, full=True)
        row = session.get(JobWatermark, MIXED_WATERMARK)
        assert row is not None
        assert row.cursor is None
    finally:
        session.close()


def test_demote_resumes_from_cursor(client, monkeypatch):
    from publicpapers.service import demote_confirmed_below_threshold

    client.app.state.settings.clean_pass_weight = 1
    client.app.state.settings.min_model_families = 1
    make_user(client, "demote-a")
    make_user(client, "demote-b")
    for index in range(3):
        _confirm_paper(client, f"10.9/demote-{index}", ("demote-a", "demote-b"))
    session = client.app.state.Session()
    try:
        run_consensus(session, client.app.state.storage, client.app.state.settings, full=True)
        monkeypatch.setattr("publicpapers.service._DEMOTE_BATCH", 1)
        progress: dict = {}
        seen = {"n": 0}
        real_recompute = __import__("publicpapers.service", fromlist=["recompute_papers"]).recompute_papers

        def stop_after_one(session_, storage, settings, paper_ids, now, **kwargs):
            seen["n"] += 1
            result = real_recompute(session_, storage, settings, paper_ids, now, **kwargs)
            if seen["n"] >= 1:
                monkeypatch.setattr("publicpapers.service.time.perf_counter", lambda: 100.0)
            return result

        monkeypatch.setattr("publicpapers.service.recompute_papers", stop_after_one)
        monkeypatch.setattr("publicpapers.service.time.perf_counter", lambda: 1.0)
        demote_confirmed_below_threshold(
            session,
            client.app.state.storage,
            client.app.state.settings,
            deadline=50.0,
            progress=progress,
        )
        assert progress["finished"] is False
        assert progress["last_id"]
        first_cursor = progress["last_id"]
        monkeypatch.setattr("publicpapers.service.recompute_papers", real_recompute)
        monkeypatch.setattr("publicpapers.service.time.perf_counter", __import__("time").perf_counter)
        progress = {}
        demote_confirmed_below_threshold(
            session,
            client.app.state.storage,
            client.app.state.settings,
            after_id=first_cursor,
            progress=progress,
        )
        assert progress["finished"] is True
        assert progress["last_id"] == ""
    finally:
        session.close()


def test_recompute_credits_use_one_lookup_per_batch(client):
    client.app.state.settings.clean_pass_weight = 1
    client.app.state.settings.min_model_families = 1
    make_user(client, "credit-a")
    make_user(client, "credit-b")
    item_ids = [
        _confirm_paper(client, f"10.9/credit-batch-{index}", ("credit-a", "credit-b"))
        for index in range(6)
    ]
    session = client.app.state.Session()
    try:
        run_consensus(session, client.app.state.storage, client.app.state.settings, full=True)
        items = [session.get(Item, item_id) for item_id in item_ids]
        assert all(item.confirmed_at is not None for item in items)
        credited = list(
            session.scalars(
                select(Contribution.target_id).where(
                    Contribution.role == "confirmed_check",
                    Contribution.target_id.in_(item_ids),
                )
            )
        )
        assert set(credited) == set(item_ids)
        seen: list[str] = []

        def before(conn, cursor, statement, parameters, context, executemany):
            seen.append(statement)

        engine = client.app.state.engine
        event.listen(engine, "before_cursor_execute", before)
        try:
            assert credit_confirmed_items(session, items) == 0
        finally:
            event.remove(engine, "before_cursor_execute", before)
        lookups = [
            statement
            for statement in seen
            if "FROM contributions" in statement and "target_id" in statement
        ]
        assert len(lookups) == 1
        per_row = [
            statement
            for statement in seen
            if "FROM contributions" in statement and "contributor_id" in statement and "target_id =" in statement
        ]
        assert per_row == []
    finally:
        session.close()


def test_scoring_defaults_are_unchanged():
    from publicpapers.config import CLEAN_PASS_WEIGHT, FLAG_WEIGHT, Settings
    from publicpapers.discovery import AGREE_TO_QUEUE
    from publicpapers.scoring import touch_weight
    from datetime import datetime, timezone

    settings = Settings()
    assert CLEAN_PASS_WEIGHT == 3.0
    assert FLAG_WEIGHT == 4.0
    assert settings.clean_pass_weight == 3.0
    assert settings.flag_weight == 4.0
    assert settings.min_model_families == 2
    assert settings.test_item_rate == 0.1
    assert AGREE_TO_QUEUE == 3
    now = datetime(2026, 12, 30, tzinfo=timezone.utc)
    created = datetime(2025, 12, 30, tzinfo=timezone.utc)
    assert touch_weight(
        github_created_at=created,
        now=now,
        test_correct=3,
        test_total=3,
        clustered=False,
    ) == 1.0
    assert touch_weight(
        github_created_at=created,
        now=now,
        test_correct=0,
        test_total=3,
        clustered=False,
    ) == 0.625
