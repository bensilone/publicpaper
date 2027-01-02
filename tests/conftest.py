import os
from pathlib import Path

_SAMPLE_BANK = Path(__file__).resolve().parent / "fixtures" / "calibration_sample.json"
os.environ.setdefault("PUBLICPAPERS_CALIBRATION_BANK_PATH", str(_SAMPLE_BANK))

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from publicpapers.app import create_app
from publicpapers.config import Settings
from publicpapers.db import make_engine


def _database_url() -> str:
    return os.environ.get("PUBLICPAPERS_TEST_DATABASE_URL", "sqlite+pysqlite:///:memory:")


def _reset_postgres(url: str) -> None:
    """Give each test an empty database. Never point this at the seeded app database."""
    engine = make_engine(url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
        conn.execute(text("GRANT ALL ON SCHEMA public TO public"))
    engine.dispose()


@pytest.fixture()
def client(tmp_path: Path):
    database_url = _database_url()
    if database_url.startswith("postgresql"):
        _reset_postgres(database_url)
    settings = Settings(
        database_url=database_url,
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
        discovery_rate=0,
        recency_cutoff_year=2015,
        stats_cache_seconds=0,
        homepage_snapshot_seconds=0,
        explorer_cache_seconds=0,
        frontier_cache_ttl_seconds=0,
        frontier_random_share=0.0,
        open_paper_cap=0,
        lookup_notices=False,
        calibration_bank_path=str(_SAMPLE_BANK),
        citation_expand_per_consensus=0,
        citation_assignment_rate=0,
        github_client_id="",
        github_client_secret="",
    )
    from publicpapers.assignment_filters import reset_filter_pool_cache
    from publicpapers.homepage import reset_homepage_snapshot_cache
    from publicpapers.service import reset_frontier_cache, reset_leaderboard_cache
    from publicpapers.uptime.summary import reset_uptime_cache

    reset_filter_pool_cache()
    reset_frontier_cache()
    reset_leaderboard_cache()
    reset_homepage_snapshot_cache()
    reset_uptime_cache()
    application = create_app(settings)
    with TestClient(application) as test_client:
        yield test_client
    reset_filter_pool_cache()
    reset_frontier_cache()
    reset_leaderboard_cache()
    reset_homepage_snapshot_cache()
    reset_uptime_cache()


@pytest.fixture(autouse=True)
def _isolate_frontier_cache():
    """Keep a cached cohort from one test out of the next, including tests that build their own app."""
    from publicpapers.checks.truncation import reset_truncation_tolerance
    from publicpapers.homepage import reset_homepage_snapshot_cache
    from publicpapers.service import reset_frontier_cache, reset_leaderboard_cache
    from publicpapers.uptime.summary import reset_uptime_cache

    reset_frontier_cache()
    reset_leaderboard_cache()
    reset_homepage_snapshot_cache()
    reset_uptime_cache()
    reset_truncation_tolerance()
    yield
    reset_frontier_cache()
    reset_leaderboard_cache()
    reset_homepage_snapshot_cache()
    reset_uptime_cache()
    reset_truncation_tolerance()
