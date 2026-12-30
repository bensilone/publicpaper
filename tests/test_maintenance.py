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
