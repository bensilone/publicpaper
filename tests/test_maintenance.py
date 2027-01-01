"""Bounded maintenance CLI, confirmation credits, and advisory locking."""

from sqlalchemy import select

from publicpapers.jobs.maintenance import run_maintenance
from publicpapers.ledger import backfill_confirmed_checks
from publicpapers.models import Contribution, Contributor, Item
from publicpapers.service import utcnow
from tests.test_api import add_paper, make_user


def test_confirmation_writes_credits_without_boot_backfill(client):
    item_id = add_paper(
        client,
        doi="10.9/credit-live",
        field="biology",
        texts=[("statistic", "The treated group had a mean score of 5.20 (N = 10) on the integer scale.")],
    )[0]
    make_user(client, "credit-live")
    session = client.app.state.Session()
    try:
        person = session.scalar(select(Contributor).where(Contributor.github_login == "credit-live"))
        item = session.get(Item, item_id)
        item.confirmed_at = utcnow()
        item.confirmed_label = "consistent"
        item.confirmed_contributor_ids = [person.id]
        from publicpapers.ledger import credit_confirmed_item

        assert credit_confirmed_item(session, item) == 1
        session.commit()
        credited = session.scalar(
            select(Contribution).where(
                Contribution.contributor_id == person.id,
                Contribution.role == "confirmed_check",
                Contribution.target_id == item_id,
            )
        )
        assert credited is not None
        assert credit_confirmed_item(session, item) == 0
    finally:
        session.close()


def test_maintenance_backfills_missing_credits_and_is_idempotent(client):
    item_id = add_paper(
        client,
        doi="10.9/credit-job",
        field="biology",
        texts=[("statistic", "The treated group had a mean score of 5.20 (N = 10) on the integer scale.")],
    )[0]
    make_user(client, "credit-job")
    session = client.app.state.Session()
    try:
        person = session.scalar(select(Contributor).where(Contributor.github_login == "credit-job"))
        item = session.get(Item, item_id)
        item.confirmed_at = utcnow()
        item.confirmed_label = "consistent"
        item.confirmed_contributor_ids = [person.id]
        session.commit()
        assert (
            session.scalar(
                select(Contribution).where(
                    Contribution.role == "confirmed_check",
                    Contribution.target_id == item_id,
                )
            )
            is None
        )
    finally:
        session.close()

    engine = client.app.state.engine
    factory = client.app.state.Session
    first = run_maintenance(engine, factory, budget_seconds=30)
    assert first["skipped"] is False
    assert first["credits"] == 1
    second = run_maintenance(engine, factory, budget_seconds=30)
    assert second["credits"] == 0

    session = client.app.state.Session()
    try:
        assert backfill_confirmed_checks(session) == 0
    finally:
        session.close()


def test_maintenance_cli_prints_counts(tmp_path, monkeypatch, capsys):
    from publicpapers.app import create_app
    from publicpapers.jobs.maintenance import main as maintenance_main
    from tests.test_startup_recheck import _settings

    database_url = f"sqlite+pysqlite:///{tmp_path / 'maint-cli.db'}"
    storage_dir = tmp_path / "maint-store"
    settings = _settings(database_url, storage_dir)
    application = create_app(settings)
    from fastapi.testclient import TestClient

    with TestClient(application):
        pass
    from publicpapers.config import get_settings

    monkeypatch.setenv("PUBLICPAPERS_DATABASE_URL", database_url)
    monkeypatch.setenv("PUBLICPAPERS_STORAGE_BACKEND", "local")
    monkeypatch.setenv("PUBLICPAPERS_STORAGE_DIR", str(storage_dir))
    monkeypatch.setenv("PUBLICPAPERS_DEV_AUTH", "1")
    monkeypatch.setenv("PUBLICPAPERS_PUBLIC_BASE_URL", "http://localhost:8000")
    get_settings.cache_clear()
    try:
        assert maintenance_main(["run", "--budget", "30"]) == 0
    finally:
        get_settings.cache_clear()
    printed = capsys.readouterr().out
    assert "maintenance skipped=0" in printed


def _confirm_credit_item(client, *, doi: str, login: str) -> str:
    item_id = add_paper(
        client,
        doi=doi,
        field="biology",
        texts=[("statistic", "The treated group had a mean score of 5.20 (N = 10) on the integer scale.")],
    )[0]
    make_user(client, login)
    session = client.app.state.Session()
    try:
        person = session.scalar(select(Contributor).where(Contributor.github_login == login))
        item = session.get(Item, item_id)
        item.confirmed_at = utcnow()
        item.confirmed_label = "consistent"
        item.confirmed_contributor_ids = [person.id]
        session.commit()
    finally:
        session.close()
    return item_id


def test_maintenance_budget_stops_between_batches_and_resumes(client, monkeypatch):
    from publicpapers.jobs import maintenance
    from publicpapers.models import JobWatermark

    item_ids = [
        _confirm_credit_item(client, doi=f"10.9/budget-{index}", login=f"budget-{index}")
        for index in range(4)
    ]
    monkeypatch.setattr(maintenance, "CREDIT_BATCH", 1)
    checks = {"n": 0}

    def stop_after_two_batches(_deadline):
        checks["n"] += 1
        return checks["n"] > 2

    monkeypatch.setattr(maintenance, "_budget_hit", stop_after_two_batches)
    first = run_maintenance(client.app.state.engine, client.app.state.Session, budget_seconds=90)
    assert first["skipped"] is False
    assert first["stopped"] is True
    assert first["credits"] == 2

    session = client.app.state.Session()
    try:
        row = session.get(JobWatermark, maintenance.CREDIT_WATERMARK)
        assert row is not None
        assert row.cursor
        credited = session.scalars(
            select(Contribution.target_id).where(
                Contribution.role == "confirmed_check",
                Contribution.target_id.in_(item_ids),
            )
        ).all()
        assert len(set(credited)) == 2
    finally:
        session.close()

    monkeypatch.undo()
    monkeypatch.setattr(maintenance, "CREDIT_BATCH", 1)
    second = run_maintenance(client.app.state.engine, client.app.state.Session, budget_seconds=30)
    assert second["stopped"] is False
    session = client.app.state.Session()
    try:
        credited = session.scalars(
            select(Contribution.target_id).where(
                Contribution.role == "confirmed_check",
                Contribution.target_id.in_(item_ids),
            )
        ).all()
        assert set(credited) == set(item_ids)
        row = session.get(JobWatermark, maintenance.CREDIT_WATERMARK)
        assert row is not None
        assert row.cursor is None
    finally:
        session.close()


def test_consensus_skips_maintenance_after_420_seconds(client, monkeypatch, caplog):
    import logging

    from publicpapers.jobs.consensus import run_consensus
    from publicpapers.jobs.maintenance import DEFAULT_BUDGET_SECONDS

    called = {"n": 0}
    real = __import__("publicpapers.jobs.maintenance", fromlist=["run_maintenance_task"]).run_maintenance_task

    def watch(*args, **kwargs):
        called["n"] += 1
        budget = kwargs.get("budget_seconds")
        if budget is not None:
            assert budget <= max(DEFAULT_BUDGET_SECONDS, 15)
        return real(*args, **kwargs)

    monkeypatch.setattr("publicpapers.jobs.maintenance.run_maintenance_task", watch)
    monkeypatch.setattr("publicpapers.jobs.maintenance.CONSENSUS_SKIP_AFTER_SECONDS", -1)
    caplog.set_level(logging.INFO, logger="publicpapers.consensus")
    session = client.app.state.Session()
    try:
        result = run_consensus(session, client.app.state.storage, client.app.state.settings, full=True)
    finally:
        session.close()
    assert result["full"] is True
    assert called["n"] >= 1
    assert "consensus phase=credits" in caplog.text
    assert "consensus phase=maintenance done" in caplog.text


def test_maintenance_failure_does_not_fail_consensus(client, monkeypatch, caplog):
    import logging

    from publicpapers.jobs.consensus import main as consensus_main
    from publicpapers.jobs.consensus import run_consensus

    def boom(*_args, **_kwargs):
        raise RuntimeError("maintenance boom")

    monkeypatch.setattr("publicpapers.jobs.maintenance.run_maintenance", boom)
    monkeypatch.setattr("publicpapers.jobs.maintenance.run_maintenance_task", boom)
    caplog.set_level(logging.WARNING, logger="publicpapers.consensus")
    session = client.app.state.Session()
    try:
        result = run_consensus(session, client.app.state.storage, client.app.state.settings, full=False)
    finally:
        session.close()
    assert "items" in result
    assert "maintenance skipped: RuntimeError" in caplog.text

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


def test_second_maintenance_skips_when_postgres_lock_is_held(client):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        return
    from sqlalchemy import text

    from publicpapers.jobs.maintenance import MAINTENANCE_LOCK

    held = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        assert held.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": MAINTENANCE_LOCK}).scalar()
        result = run_maintenance(engine, client.app.state.Session, budget_seconds=5)
        assert result["skipped"] is True
        assert result["credits"] == 0
    finally:
        held.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": MAINTENANCE_LOCK})
        held.close()
