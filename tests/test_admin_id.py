"""Admin access is the numeric GitHub user id, not a login string."""

from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from publicpapers.app import create_app
from publicpapers.config import Settings
from publicpapers.models import Contributor
from publicpapers.reports import ADMIN_GITHUB_ID, is_admin
from publicpapers.service import utcnow
from tests.test_api import admin_auth, auth, make_user


def test_login_string_does_not_grant_admin(client):
    make_user(client, "bensilone")
    denied = client.get("/api/admin/reports", headers=auth("bensilone"))
    assert denied.status_code == 403
    assert denied.json()["error"] == "admin_required"

    allowed = client.get("/api/admin/reports", headers=admin_auth())
    assert allowed.status_code == 200, allowed.text

    session = client.app.state.Session()
    try:
        renamed = session.scalar(select(Contributor).where(Contributor.github_id == ADMIN_GITHUB_ID))
        renamed.github_login = "renamed-operator"
        session.commit()
        assert is_admin(renamed) is True
        impostor = session.scalar(select(Contributor).where(Contributor.github_login == "bensilone"))
        assert is_admin(impostor) is False
    finally:
        session.close()


def test_admin_github_id_env_override(tmp_path: Path):
    settings = Settings(
        database_url="sqlite+pysqlite:///:memory:",
        storage_backend="local",
        storage_dir=str(tmp_path / "store"),
        dev_auth=True,
        public_base_url="http://localhost:8000",
        lookup_notices=False,
        stats_cache_seconds=0,
        homepage_snapshot_seconds=0,
        admin_github_id="999001",
    )
    application = create_app(settings)
    with TestClient(application) as site:
        default_admin = site.get("/api/admin/reports", headers=admin_auth())
        assert default_admin.status_code == 403
        override = site.get(
            "/api/admin/reports",
            headers=auth("other-admin", github_id="999001"),
        )
        assert override.status_code == 200, override.text


def test_x_only_account_is_not_admin(client):
    session = client.app.state.Session()
    try:
        row = Contributor(
            id="x-only-admin-check",
            github_id=None,
            github_login=None,
            github_created_at=None,
            x_id="1",
            x_username="someone",
            created_at=utcnow(),
            fields=[],
            kinds=[],
            recency="any",
            test_correct=0,
            test_total=0,
        )
        assert is_admin(row) is False
    finally:
        session.close()
