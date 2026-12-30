"""Web startup must listen without running heavy data repair."""

from pathlib import Path

from fastapi.testclient import TestClient

from publicpapers.app import create_app
from tests.test_startup_recheck import _settings


def test_web_startup_does_not_invoke_heavy_maintenance(tmp_path, monkeypatch):
    database_url = f"sqlite+pysqlite:///{tmp_path / 'boot-maint.db'}"
    settings = _settings(database_url, tmp_path / "store")
    called: list[str] = []

    def _watch(name):
        def wrapped(*_args, **_kwargs):
            called.append(name)
            raise AssertionError(f"web startup ran {name}")

        return wrapped

    monkeypatch.setattr("publicpapers.ledger.backfill_confirmed_checks", _watch("backfill_confirmed_checks"))
    monkeypatch.setattr(
        "publicpapers.discovery.retire_reference_question_items",
        _watch("retire_reference_question_items"),
    )
    monkeypatch.setattr(
        "publicpapers.checks.code_links.retire_unusable_code_units",
        _watch("retire_unusable_code_units"),
    )
    monkeypatch.setattr("publicpapers.jobs.maintenance.run_maintenance", _watch("run_maintenance"))
    monkeypatch.setattr("publicpapers.db.backfill_confirmed_checks", _watch("db.backfill"), raising=False)

    application = create_app(settings)
    with TestClient(application) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}
    assert called == []


def test_init_db_does_not_log_credit_backfill(tmp_path, caplog):
    import logging

    from publicpapers.db import init_db, make_engine

    caplog.set_level(logging.INFO, logger="publicpapers")
    engine = make_engine(f"sqlite+pysqlite:///{tmp_path / 'schema.db'}")
    init_db(engine)
    assert "confirmed_check backfill" not in caplog.text
    assert "retired_reference_question_items" not in caplog.text
    engine.dispose()
