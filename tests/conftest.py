from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from publicpapers.app import create_app
from publicpapers.config import Settings


@pytest.fixture()
def client(tmp_path: Path):
    settings = Settings(
        database_url="sqlite+pysqlite:///:memory:",
        storage_backend="local",
        storage_dir=str(tmp_path / "store"),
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
        recency_cutoff_year=2015,
        github_client_id="",
        github_client_secret="",
    )
    application = create_app(settings)
    with TestClient(application) as test_client:
        yield test_client
