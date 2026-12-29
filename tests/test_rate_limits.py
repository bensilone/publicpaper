"""Per-account and per-IP sliding windows on write-heavy routes."""

from pathlib import Path

from fastapi.testclient import TestClient

from publicpapers.app import create_app
from publicpapers.config import Settings
from publicpapers.ratelimit import client_ip, enforce_rate_limit
from publicpapers.service import ApiError
from tests.test_api import add_paper, auth, make_user


def _settings(tmp_path: Path, **overrides) -> Settings:
    values = dict(
        database_url="sqlite+pysqlite:///:memory:",
        storage_backend="local",
        storage_dir=str(tmp_path / "store"),
        dev_auth=True,
        public_base_url="http://localhost:8000",
        lookup_notices=False,
        stats_cache_seconds=0,
        homepage_snapshot_seconds=0,
        github_client_id="",
        github_client_secret="",
        rate_intake_per_min=60,
        rate_assignments_per_min=180,
        rate_submissions_per_min=300,
        rate_device_start_per_min=20,
        rate_device_poll_per_min=60,
        rate_window_seconds=60,
    )
    values.update(overrides)
    return Settings(**values)


def _app(tmp_path: Path, **overrides) -> TestClient:
    application = create_app(_settings(tmp_path, **overrides))
    client = TestClient(application)
    client.__enter__()
    return client


def test_submission_limit_returns_429_retry_after_and_rate_limited(tmp_path: Path):
    client = _app(tmp_path, rate_submissions_per_min=2)
    try:
        make_user(client, "rate-submit")
        payload = {
            "lease_id": "missing-lease",
            "model": "test-model",
            "quote": "The treated group had a mean score of 5.20 (N = 10) on the integer scale.",
            "extraction": {"check": "grim", "mean": "5.20", "n": 10},
            "label": "consistent",
        }
        first = client.post("/api/submissions", headers=auth("rate-submit"), json=payload)
        second = client.post("/api/submissions", headers=auth("rate-submit"), json=payload)
        third = client.post("/api/submissions", headers=auth("rate-submit"), json=payload)
        assert first.status_code != 429
        assert second.status_code != 429
        assert third.status_code == 429
        assert third.json()["error"] == "rate_limited"
        assert third.json()["retry_after"] >= 1
        assert third.headers["Retry-After"] == str(third.json()["retry_after"])
        other = client.post("/api/submissions", headers=auth("rate-other"), json=payload)
        assert other.status_code != 429
    finally:
        client.__exit__(None, None, None)


def test_assignment_and_intake_limits_are_per_account(tmp_path: Path):
    client = _app(tmp_path, rate_assignments_per_min=1, rate_intake_per_min=1)
    try:
        make_user(client, "rate-assign")
        add_paper(
            client,
            doi="10.9/rate-assign",
            field="biology",
            texts=[("statistic", "The treated group had a mean score of 5.20 (N = 10) on the integer scale.")],
        )
        first = client.post("/api/assignments", headers=auth("rate-assign"), json={})
        second = client.post("/api/assignments", headers=auth("rate-assign"), json={})
        assert first.status_code != 429
        assert second.status_code == 429
        assert second.json()["error"] == "rate_limited"
        stranger = client.post("/api/assignments", headers=auth("rate-assign-b"), json={})
        assert stranger.status_code != 429

        intake_a = client.post("/api/intake", headers=auth("rate-assign"), json={"doi": "10.9/missing"})
        intake_b = client.post("/api/intake", headers=auth("rate-assign"), json={"doi": "10.9/missing"})
        assert intake_a.status_code != 429
        assert intake_b.status_code == 429
        assert intake_b.headers.get("Retry-After")
    finally:
        client.__exit__(None, None, None)


def test_device_auth_is_limited_per_ip_not_account(tmp_path: Path):
    client = _app(tmp_path, rate_device_start_per_min=2, rate_device_poll_per_min=1)
    try:
        headers_a = {"X-Forwarded-For": "203.0.113.10, 198.51.100.20"}
        headers_b = {"X-Forwarded-For": "203.0.113.10, 198.51.100.21"}
        first = client.post("/api/auth/device", json={}, headers=headers_a)
        second = client.post("/api/auth/device", json={}, headers=headers_a)
        third = client.post("/api/auth/device", json={}, headers=headers_a)
        other_ip = client.post("/api/auth/device", json={}, headers=headers_b)
        assert first.status_code != 429
        assert second.status_code != 429
        assert third.status_code == 429
        assert third.json()["error"] == "rate_limited"
        assert other_ip.status_code != 429

        poll_a = client.post("/api/auth/device/token", json={"device_code": "abc"}, headers=headers_a)
        poll_b = client.post("/api/auth/device/token", json={"device_code": "abc"}, headers=headers_a)
        assert poll_a.status_code != 429
        assert poll_b.status_code == 429
        assert poll_b.json()["error"] == "rate_limited"
    finally:
        client.__exit__(None, None, None)


def test_zero_limit_disables_the_bucket(tmp_path: Path):
    client = _app(tmp_path, rate_submissions_per_min=0)
    try:
        make_user(client, "rate-off")
        for _ in range(4):
            response = client.post(
                "/api/submissions",
                headers=auth("rate-off"),
                json={
                    "lease_id": "missing-lease",
                    "model": "test-model",
                    "quote": "The treated group had a mean score of 5.20 (N = 10) on the integer scale.",
                    "extraction": {"check": "grim", "mean": "5.20", "n": 10},
                    "label": "consistent",
                },
            )
            assert response.status_code != 429
    finally:
        client.__exit__(None, None, None)


def test_two_sessions_share_one_database_window(client):
    first = client.app.state.Session()
    second = client.app.state.Session()
    try:
        enforce_rate_limit(first, bucket="shared:one", limit=1, window_seconds=60)
        try:
            enforce_rate_limit(second, bucket="shared:one", limit=1, window_seconds=60)
            raise AssertionError("second hit should be limited")
        except ApiError as exc:
            assert exc.status == 429
            assert exc.code == "rate_limited"
            assert exc.extra["retry_after"] >= 1
    finally:
        first.close()
        second.close()


def test_client_ip_uses_the_last_forwarded_hop():
    class _Client:
        host = "127.0.0.1"

    class _Request:
        headers = {"x-forwarded-for": "203.0.113.9, 198.51.100.4"}
        client = _Client()

    assert client_ip(_Request()) == "198.51.100.4"


def test_join_documents_rate_limited(client):
    join = client.get("/join.txt").text
    assert "429 rate_limited" in join
    assert "Retry-After" in join
    stored = Path("join.txt").read_text(encoding="utf-8")
    assert "429 rate_limited" in stored
