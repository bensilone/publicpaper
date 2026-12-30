"""Web startup serves /health without re-grounding stored submissions."""

from datetime import timedelta
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from publicpapers.app import create_app
from publicpapers.config import Settings
from publicpapers.jobs.submissions import main as submissions_main
from publicpapers.models import Contributor, Item, Lease, Submission
from publicpapers.service import new_id, recheck_stored_submissions, utcnow
from tests.test_api import add_paper, make_user


def _settings(database_url: str, storage_dir: Path) -> Settings:
    return Settings(
        database_url=database_url,
        storage_backend="local",
        storage_dir=str(storage_dir),
        dev_auth=True,
        public_base_url="http://localhost:8000",
        clean_pass_weight=5,
        flag_weight=8,
        lease_minutes=30,
        cluster_min_accounts=4,
        cluster_window_hours=24,
        new_account_days=30,
        calibration_tests=3,
        test_item_rate=0,
        discovery_rate=0,
        recency_cutoff_year=2015,
        stats_cache_seconds=0,
        homepage_snapshot_seconds=0,
        lookup_notices=False,
        github_client_id="",
        github_client_secret="",
    )


def _store_invalid_submission(client, *, doi: str, login: str) -> str:
    stolen = "The correlation was r = 0.22, p = 0.021 in the matrix."
    item_id = add_paper(
        client,
        doi=doi,
        field="biology",
        texts=[("statistic", stolen)],
    )[0]
    make_user(client, login)
    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == login))
        item = session.get(Item, item_id)
        lease = Lease(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item.id,
            created_at=utcnow(),
            expires_at=utcnow() + timedelta(minutes=30),
            submitted_at=utcnow(),
        )
        session.add(lease)
        session.flush()
        submission = Submission(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item.id,
            lease_id=lease.id,
            model="test-model",
            quote="r = 0.22, p = 0.021",
            extraction={"check": "pvalue", "test": "r", "statistic": "0.22", "df": "0.22", "p": "0.021"},
            bot_label="consistent",
            server_label="consistent",
            server_evidence={"check": "pvalue"},
            fingerprint="bad-df",
            in_confirmed_result=True,
            created_at=utcnow(),
        )
        session.add(submission)
        session.commit()
        return submission.id
    finally:
        session.close()


def test_web_startup_does_not_recheck_stored_submissions(tmp_path, monkeypatch):
    database_url = f"sqlite+pysqlite:///{tmp_path / 'boot.db'}"
    settings = _settings(database_url, tmp_path / "store")
    first = create_app(settings)
    with TestClient(first) as client:
        submission_id = _store_invalid_submission(client, doi="10.9/boot-recheck", login="boot-df")

    called: list[str] = []

    def _watch(name):
        def wrapped(*_args, **_kwargs):
            called.append(name)
            raise AssertionError(f"web startup ran {name}")

        return wrapped

    for name in (
        "recheck_stored_submissions",
        "void_invalid_submissions",
        "restore_voided_submissions",
        "backfill_void_reasons",
        "void_submissions_on_released_leases",
        "repair_item_texts",
        "repair_author_order_labels",
        "retire_uncheckable_references",
        "release_reopened_items",
    ):
        monkeypatch.setattr(f"publicpapers.service.{name}", _watch(name))
        monkeypatch.setattr(f"publicpapers.app.{name}", _watch(name), raising=False)

    second = create_app(settings)
    with TestClient(second) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}
        session = client.app.state.Session()
        try:
            stored = session.get(Submission, submission_id)
            assert stored is not None
            assert stored.voided_at is None
        finally:
            session.close()
    assert called == []


def test_recheck_voids_an_invalid_stored_submission(client):
    submission_id = _store_invalid_submission(client, doi="10.9/recheck-void", login="recheck-df")
    session = client.app.state.Session()
    try:
        result = recheck_stored_submissions(
            session,
            client.app.state.storage,
            client.app.state.settings,
        )
        session.commit()
        stored = session.get(Submission, submission_id)
        assert result["voided"] == 1
        assert stored.voided_at is not None
        assert stored.in_confirmed_result is False
        again = recheck_stored_submissions(
            session,
            client.app.state.storage,
            client.app.state.settings,
        )
        session.commit()
        assert again["voided"] == 0
        assert again["restored"] == 0
    finally:
        session.close()


def test_recheck_restores_a_void_that_now_grounds(client):
    from publicpapers.models import Item, Submission

    text = "Table 5. r = 0.32, N = 80. * p < 0.05. The cell is marked ****."
    item_id = add_paper(client, doi="10.9/recheck-restore", field="biology", texts=[("table", text)])[0]
    make_user(client, "recheck-restore")
    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "recheck-restore"))
        item = session.get(Item, item_id)
        item.text = text
        lease = Lease(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item_id,
            created_at=utcnow(),
            expires_at=utcnow(),
            submitted_at=utcnow(),
        )
        session.add(lease)
        session.flush()
        submission = Submission(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item_id,
            lease_id=lease.id,
            model="old",
            quote=text.replace("Table ", "Table\u00c2 "),
            extraction={
                "check": "sig_stars",
                "location": "Table 5",
                "stars": "****",
                "legend": {"*": "0.05"},
                "r": "0.32",
                "n": "80",
            },
            bot_label="consistent",
            server_label="inconsistent",
            server_evidence={"check": "sig_stars", "consistent": False},
            fingerprint="old",
            voided_at=utcnow(),
            void_reason="quote_not_in_source",
            created_at=utcnow(),
        )
        session.add(submission)
        session.commit()
        result = recheck_stored_submissions(
            session,
            client.app.state.storage,
            client.app.state.settings,
        )
        session.commit()
        stored = session.get(Submission, submission.id)
        assert result["restored"] == 1
        assert stored.voided_at is None
        assert stored.void_reason is None
    finally:
        session.close()


def test_recheck_cli_voids_an_invalid_stored_submission(tmp_path, monkeypatch, capsys):
    database_url = f"sqlite+pysqlite:///{tmp_path / 'cli.db'}"
    storage_dir = tmp_path / "cli-store"
    settings = _settings(database_url, storage_dir)
    application = create_app(settings)
    with TestClient(application) as client:
        submission_id = _store_invalid_submission(client, doi="10.9/cli-recheck", login="cli-df")
        session = client.app.state.Session()
        try:
            assert session.get(Submission, submission_id).voided_at is None
        finally:
            session.close()

    from publicpapers.config import get_settings

    monkeypatch.setenv("PUBLICPAPERS_DATABASE_URL", database_url)
    monkeypatch.setenv("PUBLICPAPERS_STORAGE_BACKEND", "local")
    monkeypatch.setenv("PUBLICPAPERS_STORAGE_DIR", str(storage_dir))
    monkeypatch.setenv("PUBLICPAPERS_DEV_AUTH", "1")
    monkeypatch.setenv("PUBLICPAPERS_PUBLIC_BASE_URL", "http://localhost:8000")
    get_settings.cache_clear()
    assert submissions_main(["recheck"]) == 0
    get_settings.cache_clear()
    printed = capsys.readouterr().out
    assert "rechecked voided=1" in printed

    again = create_app(settings)
    with TestClient(again) as client:
        session = client.app.state.Session()
        try:
            stored = session.get(Submission, submission_id)
            assert stored.voided_at is not None
        finally:
            session.close()
