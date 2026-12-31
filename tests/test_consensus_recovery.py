"""Quality refresh stays bounded, recompute skips locked rows, and the job exits 0."""

import logging

import pytest
from sqlalchemy import event, select, text

from publicpapers.jobs.consensus import WATERMARK, run_consensus
from publicpapers.models import ContributorQuality, Item, JobWatermark, Paper, Submission
from publicpapers.quality import refresh_contributor_quality
from publicpapers.service import utcnow
from tests.test_api import MEAN_OK, add_paper, lease_and_submit, make_user


def _confirm_paper(client, doi: str, logins: tuple[str, str]) -> tuple[str, str]:
    item_id = add_paper(client, doi=doi, field="biology", texts=[("statistic", MEAN_OK)])[0]
    for name in logins:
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
        paper_id = session.get(Item, item_id).paper_id
    finally:
        session.close()
    return item_id, paper_id


def test_quality_refresh_streams_and_does_not_load_every_submission(client):
    client.app.state.settings.agreement_weighting = True
    make_user(client, "stream-a")
    make_user(client, "stream-b")
    _confirm_paper(client, "10.9/quality-stream", ("stream-a", "stream-b"))
    session = client.app.state.Session()
    statements: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    engine = client.app.state.engine
    event.listen(engine, "before_cursor_execute", before)
    try:
        written = refresh_contributor_quality(session, client.app.state.settings, utcnow())
        session.commit()
        assert written >= 2
        unbounded = []
        for statement in statements:
            lowered = " ".join(statement.lower().split())
            if "from submissions" not in lowered:
                continue
            if "contributor_id" in lowered or "item_id" in lowered:
                continue
            unbounded.append(statement)
        assert unbounded == []
        loaded = [obj for obj in session.identity_map.values() if isinstance(obj, Submission)]
        assert loaded == []
        stored = list(session.scalars(select(ContributorQuality)))
        assert stored
    finally:
        event.remove(engine, "before_cursor_execute", before)
        session.close()


def test_quality_refresh_is_incremental_after_watermark(client):
    settings = client.app.state.settings
    settings.agreement_weighting = True
    make_user(client, "inc-a")
    make_user(client, "inc-b")
    _confirm_paper(client, "10.9/quality-inc-1", ("inc-a", "inc-b"))
    session = client.app.state.Session()
    try:
        first = run_consensus(session, client.app.state.storage, settings, full=True)
        assert first["recompute_finished"] is True
        row = session.get(JobWatermark, "cons_quality")
        assert row is not None
        before = {
            quality.contributor_id: quality.updated_at
            for quality in session.scalars(select(ContributorQuality))
        }
        assert before
        make_user(client, "inc-c")
        make_user(client, "inc-d")
        _confirm_paper(client, "10.9/quality-inc-2", ("inc-c", "inc-d"))
        second = run_consensus(session, client.app.state.storage, settings, full=False)
        assert second["recompute_finished"] is True
        session.expire_all()
        after = {
            quality.contributor_id: quality.updated_at
            for quality in session.scalars(select(ContributorQuality))
        }
        refreshed = [contributor_id for contributor_id, stamp in after.items() if before.get(contributor_id) != stamp]
        assert refreshed
        quiet = [contributor_id for contributor_id, stamp in before.items() if after.get(contributor_id) == stamp]
        assert quiet
    finally:
        session.close()


def test_quality_refresh_runs_when_agreement_flag_is_off(client, caplog):
    make_user(client, "skip-a")
    session = client.app.state.Session()
    try:
        assert client.app.state.settings.agreement_weighting is False
        with caplog.at_level(logging.INFO, logger="publicpapers.consensus"):
            run_consensus(session, client.app.state.storage, client.app.state.settings, full=True)
        assert "consensus phase=quality skipped: flags off and quality view unused" not in caplog.text
        assert "consensus phase=quality" in caplog.text
        assert session.scalar(select(ContributorQuality.contributor_id).limit(1)) is not None
    finally:
        session.close()


def test_quality_view_request_allows_refresh(client, caplog):
    make_user(client, "view-a")
    viewed = client.get("/api/leaderboard", params={"view": "quality"})
    assert viewed.status_code == 200, viewed.text
    session = client.app.state.Session()
    try:
        row = session.get(JobWatermark, "quality_view")
        assert row is not None
        with caplog.at_level(logging.INFO, logger="publicpapers.consensus"):
            run_consensus(session, client.app.state.storage, client.app.state.settings, full=True)
        assert "consensus phase=quality skipped" not in caplog.text
        assert "consensus phase=quality" in caplog.text
    finally:
        session.close()


def test_consensus_job_exits_zero_when_a_phase_fails(client, monkeypatch):
    from publicpapers.jobs.consensus import main as consensus_main

    def boom(*_args, **_kwargs):
        raise RuntimeError("phase boom")

    monkeypatch.setattr("publicpapers.jobs.consensus.run_consensus", boom)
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


def test_quality_phase_failure_does_not_fail_consensus(client, monkeypatch, caplog):
    client.app.state.settings.agreement_weighting = True

    def boom(*_args, **_kwargs):
        raise RuntimeError("quality boom")

    monkeypatch.setattr("publicpapers.quality.refresh_contributor_quality", boom)
    caplog.set_level(logging.WARNING, logger="publicpapers.consensus")
    session = client.app.state.Session()
    try:
        result = run_consensus(session, client.app.state.storage, client.app.state.settings, full=True)
        assert result["full"] is True
        assert "consensus phase=quality skipped: RuntimeError" in caplog.text
    finally:
        session.close()


def test_recompute_progresses_when_some_rows_are_locked(client):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("row locks are a postgres behavior")
    client.app.state.settings.clean_pass_weight = 1
    client.app.state.settings.min_model_families = 1
    make_user(client, "lock-free-a")
    make_user(client, "lock-free-b")
    busy_item, busy_paper = _confirm_paper(client, "10.9/busy-paper", ("lock-free-a", "lock-free-b"))
    free_item, free_paper = _confirm_paper(client, "10.9/free-paper", ("lock-free-a", "lock-free-b"))
    session = client.app.state.Session()
    try:
        for item_id in (busy_item, free_item):
            item = session.get(Item, item_id)
            item.confirmed_at = None
            item.confirmed_label = None
            item.supporter_count = 0
        session.commit()
    finally:
        session.close()

    holder = engine.connect()
    holder.execute(text("SELECT id FROM papers WHERE id = :id FOR UPDATE"), {"id": busy_paper})
    session = client.app.state.Session()
    try:
        result = run_consensus(
            session,
            client.app.state.storage,
            client.app.state.settings,
            full=True,
            budget_seconds=30,
        )
        session.expire_all()
        free = session.get(Item, free_item)
        busy = session.get(Item, busy_item)
        assert free is not None and free.confirmed_at is not None
        assert busy is not None and busy.confirmed_at is None
        retry = session.get(JobWatermark, "cons_retry")
        assert retry is not None and retry.cursor
        assert busy_paper in retry.cursor
        watermark = session.get(JobWatermark, WATERMARK)
        assert watermark is not None
        assert watermark.cursor is None
        assert result["recompute_finished"] is True
    finally:
        session.close()
        holder.rollback()
        holder.close()

    session = client.app.state.Session()
    try:
        run_consensus(
            session,
            client.app.state.storage,
            client.app.state.settings,
            full=False,
            budget_seconds=30,
        )
        session.expire_all()
        busy = session.get(Item, busy_item)
        assert busy is not None and busy.confirmed_at is not None
        retry = session.get(JobWatermark, "cons_retry")
        assert retry is None or not retry.cursor
        paper = session.get(Paper, free_paper)
        assert paper is not None
    finally:
        session.close()


def test_maintenance_credit_query_index_exists(client):
    from publicpapers.db import index_is_ready

    session = client.app.state.Session()
    try:
        assert index_is_ready(session, "ix_items_confirmed_credit")
    finally:
        session.close()
