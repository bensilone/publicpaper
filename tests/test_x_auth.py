"""X OAuth 2.0 sign-in, bidirectional linking, and older-account age."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
from sqlalchemy import inspect, select, text

from publicpapers.app import create_app
from publicpapers.config import Settings
from publicpapers.db import init_db, make_engine, make_session_factory, upgrade_schema
from publicpapers.identity import account_created_at, display_login
from publicpapers.models import ApiToken, Contributor
from publicpapers.reviews import trust_gate_reason
from publicpapers.scoring import touch_weight
from publicpapers.service import new_id, utcnow


NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)
OLD = datetime(2012, 1, 1, tzinfo=timezone.utc)
YOUNG = datetime(2026, 5, 20, tzinfo=timezone.utc)


class _Response:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class _OAuth:
    def __init__(self):
        self.token_calls = []
        self.github_profile = {"id": 4242, "login": "octo", "created_at": "2011-01-25T18:44:36Z"}
        self.x_profile = {
            "data": {
                "id": "9988",
                "username": "olderbird",
                "created_at": "2010-03-21T12:00:00.000Z",
            }
        }

    def post(self, url, **kwargs):
        self.token_calls.append((url, kwargs))
        if url == "https://github.com/login/oauth/access_token":
            return _Response({"access_token": "gho_test"})
        if url == "https://api.x.com/2/oauth2/token":
            data = kwargs.get("data") or {}
            headers = kwargs.get("headers") or {}
            assert data.get("grant_type") == "authorization_code"
            assert data.get("code_verifier")
            assert data.get("client_id") == "x-client"
            assert headers.get("Authorization", "").startswith("Basic ")
            return _Response({"access_token": "x-access"})
        raise AssertionError(url)

    def get(self, url, **kwargs):
        if url == "https://api.github.com/user":
            return _Response(self.github_profile)
        if url == "https://api.x.com/2/users/me":
            params = kwargs.get("params") or {}
            assert params.get("user.fields") == "created_at"
            return _Response(self.x_profile)
        raise AssertionError(url)

    def close(self):
        return None


def _settings(tmp_path: Path, **overrides) -> Settings:
    values = dict(
        database_url="sqlite+pysqlite:///:memory:",
        storage_backend="local",
        storage_dir=str(tmp_path),
        dev_auth=True,
        public_base_url="http://localhost:8000",
        github_client_id="client-id",
        github_client_secret="client-secret",
        x_client_id="x-client",
        x_client_secret="x-secret",
        lookup_notices=False,
        stats_cache_seconds=0,
        homepage_snapshot_seconds=0,
    )
    values.update(overrides)
    return Settings(**values)


def _app(tmp_path: Path, oauth: _OAuth | None = None, **overrides):
    application = create_app(_settings(tmp_path, **overrides))
    site = TestClient(application, base_url="https://testserver")
    site.__enter__()
    mock = oauth or _OAuth()
    site.app.state.http = mock
    return site, mock


def _github_sign_in(site: TestClient) -> str:
    started = site.get("/auth/github", follow_redirects=False)
    assert started.status_code == 302
    state = started.cookies.get("oauth_state")
    page = site.get("/auth/github/callback", params={"code": "abc", "state": state})
    assert page.status_code == 200, page.text
    return page.cookies.get("pp_token") or site.cookies.get("pp_token")


def _x_sign_in(site: TestClient) -> str:
    started = site.get("/auth/x", follow_redirects=False)
    assert started.status_code == 302, started.text
    location = started.headers["location"]
    parsed = urlparse(location)
    query = parse_qs(parsed.query)
    assert parsed.netloc == "x.com"
    assert query["code_challenge_method"] == ["S256"]
    assert query["scope"] == ["tweet.read users.read"]
    assert query["response_type"] == ["code"]
    assert started.cookies.get("x_oauth_verifier")
    state = started.cookies.get("x_oauth_state")
    page = site.get("/auth/x/callback", params={"code": "x-code", "state": state})
    assert page.status_code == 200, page.text
    assert 'id="api-key"' in page.text
    return page.cookies.get("pp_token") or site.cookies.get("pp_token")


def test_x_oauth_pkce_sign_in_mints_key_and_api_me(tmp_path: Path):
    site, mock = _app(tmp_path)
    try:
        token = _x_sign_in(site)
        assert token and token.startswith("pp_")
        me = site.get("/api/me", headers={"Authorization": f"Bearer {token}"})
        assert me.status_code == 200, me.text
        body = me.json()
        assert body["login"] == "@olderbird"
        assert body["github"] is None
        assert body["x"]["id"] == "9988"
        assert body["x"]["username"] == "olderbird"
        assert body["account_created_at"].startswith("2010-03-21")
        assert body["account_age_weight"] == 1.0
        assert body["github_created_at"] is None
        submissions = site.get("/my-submissions")
        assert submissions.status_code == 200
        keys = site.get("/api/me/tokens", headers={"Authorization": f"Bearer {token}"})
        assert keys.status_code == 200
        assert keys.json()["tokens"]
        assert mock.token_calls[-1][0] == "https://api.x.com/2/oauth2/token"
    finally:
        site.__exit__(None, None, None)


def test_x_callback_rejects_bad_state_and_missing_verifier(tmp_path: Path):
    site, _mock = _app(tmp_path)
    try:
        started = site.get("/auth/x", follow_redirects=False)
        bad = site.get("/auth/x/callback", params={"code": "x-code", "state": "nope"})
        assert bad.status_code == 400
        assert bad.json()["error"] == "oauth_state_mismatch"
        site.cookies.delete("x_oauth_verifier")
        missing = site.get(
            "/auth/x/callback",
            params={"code": "x-code", "state": started.cookies.get("x_oauth_state")},
        )
        assert missing.status_code == 400
    finally:
        site.__exit__(None, None, None)


def test_link_x_to_github_keeps_history_and_uses_older_age(tmp_path: Path):
    oauth = _OAuth()
    oauth.github_profile = {"id": 7, "login": "freshgh", "created_at": "2026-05-20T00:00:00Z"}
    oauth.x_profile = {
        "data": {"id": "55", "username": "seasoned", "created_at": "2014-02-02T00:00:00.000Z"}
    }
    site, _mock = _app(tmp_path, oauth)
    try:
        token = _github_sign_in(site)
        session = site.app.state.Session()
        try:
            person = session.scalar(select(Contributor).where(Contributor.github_login == "freshgh"))
            person.test_total = 3
            person.test_correct = 3
            contributor_id = person.id
            session.commit()
        finally:
            session.close()
        started = site.get("/auth/x?link=1", follow_redirects=False)
        state = started.cookies.get("x_oauth_state")
        linked = site.get("/auth/x/callback", params={"code": "x-code", "state": state})
        assert linked.status_code == 200, linked.text
        me = site.get("/api/me", headers={"Authorization": f"Bearer {token}"}).json()
        assert me["login"] == "freshgh"
        assert me["github"]["login"] == "freshgh"
        assert me["x"]["username"] == "seasoned"
        assert me["account_created_at"].startswith("2014-02-02")
        session = site.app.state.Session()
        try:
            person = session.get(Contributor, contributor_id)
            assert person.github_id == "7"
            assert person.x_id == "55"
            tokens = list(session.scalars(select(ApiToken).where(ApiToken.contributor_id == contributor_id)))
            assert tokens
            assert account_created_at(person).year == 2014
            weight = touch_weight(
                github_created_at=account_created_at(person),
                now=utcnow(),
                test_correct=3,
                test_total=3,
                clustered=False,
            )
            assert weight == 1.0
            reason = trust_gate_reason(session, person, site.app.state.settings, utcnow())
            assert reason != "account_age"
        finally:
            session.close()
        board = site.get("/api/leaderboard").json()
        assert "contributors" in board or isinstance(board, list) or "rows" in board
    finally:
        site.__exit__(None, None, None)


def test_link_github_to_x_keeps_contributor_id(tmp_path: Path):
    oauth = _OAuth()
    oauth.x_profile = {
        "data": {
            "id": "77",
            "username": "youngx",
            "created_at": (utcnow() - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        }
    }
    oauth.github_profile = {"id": 88, "login": "oldgh", "created_at": "2013-04-04T00:00:00Z"}
    site, _mock = _app(tmp_path, oauth)
    try:
        token = _x_sign_in(site)
        session = site.app.state.Session()
        try:
            person = session.scalar(select(Contributor).where(Contributor.x_id == "77"))
            contributor_id = person.id
            before_weight = touch_weight(
                github_created_at=account_created_at(person),
                now=utcnow(),
                test_correct=0,
                test_total=0,
                clustered=False,
            )
        finally:
            session.close()
        assert before_weight < 0.4
        started = site.get("/auth/github?link=1", follow_redirects=False)
        state = started.cookies.get("oauth_state")
        linked = site.get("/auth/github/callback", params={"code": "abc", "state": state})
        assert linked.status_code == 200, linked.text
        me = site.get("/api/me", headers={"Authorization": f"Bearer {token}"}).json()
        assert me["login"] == "oldgh"
        assert me["x"]["username"] == "youngx"
        assert me["account_created_at"].startswith("2013-04-04")
        session = site.app.state.Session()
        try:
            person = session.get(Contributor, contributor_id)
            assert person.id == contributor_id
            assert person.github_id == "88"
            assert person.x_id == "77"
            assert display_login(person) == "oldgh"
        finally:
            session.close()
    finally:
        site.__exit__(None, None, None)


def test_duplicate_link_is_rejected_without_clobbering(tmp_path: Path):
    oauth = _OAuth()
    site, _mock = _app(tmp_path, oauth)
    try:
        first = _x_sign_in(site)
        site.cookies.clear()
        oauth.github_profile = {"id": 4242, "login": "octo", "created_at": "2011-01-25T18:44:36Z"}
        github_token = _github_sign_in(site)
        started = site.get("/auth/x?link=1", follow_redirects=False)
        state = started.cookies.get("x_oauth_state")
        rejected = site.get("/auth/x/callback", params={"code": "x-code", "state": state})
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["error"] == "identity_taken"
        session = site.app.state.Session()
        try:
            x_owner = session.scalar(select(Contributor).where(Contributor.x_id == "9988"))
            github_owner = session.scalar(select(Contributor).where(Contributor.github_id == "4242"))
            assert x_owner.id != github_owner.id
            assert github_owner.x_id is None
            assert x_owner.github_id is None
        finally:
            session.close()
        assert site.get("/api/me", headers={"Authorization": f"Bearer {first}"}).status_code == 200
        assert site.get("/api/me", headers={"Authorization": f"Bearer {github_token}"}).json()["x"] is None
    finally:
        site.__exit__(None, None, None)


def test_unlink_requires_a_remaining_identity(tmp_path: Path):
    site, _mock = _app(tmp_path)
    try:
        token = _github_sign_in(site)
        blocked = site.post("/auth/unlink/github")
        assert blocked.status_code == 409
        started = site.get("/auth/x?link=1", follow_redirects=False)
        state = started.cookies.get("x_oauth_state")
        linked = site.get("/auth/x/callback", params={"code": "x-code", "state": state})
        assert linked.status_code == 200, linked.text
        gone = site.post("/auth/unlink/x", follow_redirects=False)
        assert gone.status_code == 303
        me = site.get("/api/me", headers={"Authorization": f"Bearer {token}"}).json()
        assert me["x"] is None
        assert me["github"]["login"] == "octo"
    finally:
        site.__exit__(None, None, None)


def test_x_unconfigured_hides_sign_in_and_returns_503(tmp_path: Path):
    site, _mock = _app(tmp_path, x_client_id="", x_client_secret="")
    try:
        home = site.get("/")
        assert home.status_code == 200
        assert 'href="/auth/x"' not in home.text
        choose = site.get("/auth")
        assert choose.status_code == 200
        assert "Sign in with GitHub" in choose.text
        assert "Sign in with X" not in choose.text
        missing = site.get("/auth/x")
        assert missing.status_code == 503
        assert "X sign-in is not configured" in missing.text
        health = site.get("/health")
        assert health.status_code == 200
    finally:
        site.__exit__(None, None, None)


def test_sign_in_page_offers_both_providers_when_configured(tmp_path: Path):
    site, _mock = _app(tmp_path)
    try:
        page = site.get("/auth")
        assert page.status_code == 200
        assert 'href="/auth/github"' in page.text
        assert 'href="/auth/x"' in page.text
        home = site.get("/")
        assert 'href="/auth"' in home.text
    finally:
        site.__exit__(None, None, None)


def _legacy_contributors_only(engine, *, postgres: bool) -> None:
    with engine.begin() as conn:
        if postgres:
            conn.execute(text("DROP TABLE IF EXISTS contributors CASCADE"))
            conn.execute(
                text(
                    """
                    CREATE TABLE contributors (
                        id VARCHAR(36) NOT NULL PRIMARY KEY,
                        github_id VARCHAR(64) NOT NULL UNIQUE,
                        github_login VARCHAR(64) NOT NULL,
                        github_created_at TIMESTAMPTZ NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL,
                        fields JSONB NOT NULL,
                        kinds JSONB NOT NULL DEFAULT '[]'::jsonb,
                        recency VARCHAR(16) NOT NULL,
                        payout_account VARCHAR(255),
                        test_correct INTEGER NOT NULL,
                        test_total INTEGER NOT NULL
                    )
                    """
                )
            )
            stamp_type_created = "2011-01-25 18:44:36+00"
            stamp_joined = "2024-01-01 00:00:00+00"
            fields = "'[]'::jsonb"
        else:
            conn.execute(text("PRAGMA foreign_keys=OFF"))
            conn.execute(text("DROP TABLE IF EXISTS contributors"))
            conn.execute(
                text(
                    """
                    CREATE TABLE contributors (
                        id VARCHAR(36) NOT NULL PRIMARY KEY,
                        github_id VARCHAR(64) NOT NULL UNIQUE,
                        github_login VARCHAR(64) NOT NULL,
                        github_created_at DATETIME NOT NULL,
                        created_at DATETIME NOT NULL,
                        fields JSON NOT NULL,
                        kinds JSON NOT NULL DEFAULT '[]',
                        recency VARCHAR(16) NOT NULL,
                        payout_account VARCHAR(255),
                        test_correct INTEGER NOT NULL,
                        test_total INTEGER NOT NULL
                    )
                    """
                )
            )
            stamp_type_created = "2011-01-25 18:44:36"
            stamp_joined = "2024-01-01 00:00:00"
            fields = "'[]'"
        conn.execute(
            text(
                f"""
                INSERT INTO contributors (
                    id, github_id, github_login, github_created_at, created_at,
                    fields, kinds, recency, payout_account, test_correct, test_total
                ) VALUES (
                    'legacy-1', '4242', 'octo', '{stamp_type_created}', '{stamp_joined}',
                    {fields}, {fields}, 'any', NULL, 0, 0
                )
                """
            )
        )


def _assert_migrated(engine) -> None:
    upgrade_schema(engine, corpus_indexes=False)
    upgrade_schema(engine, corpus_indexes=False)
    columns = {info["name"]: info for info in inspect(engine).get_columns("contributors")}
    for name in ("github_id", "github_login", "github_created_at", "x_id", "x_username", "x_created_at"):
        assert name in columns
        assert columns[name]["nullable"]
    session = make_session_factory(engine)()
    try:
        legacy = session.get(Contributor, "legacy-1")
        assert legacy is not None
        assert legacy.github_id == "4242"
        assert legacy.github_login == "octo"
        session.add(
            Contributor(
                id=new_id(),
                github_id=None,
                github_login=None,
                github_created_at=None,
                x_id="x-only",
                x_username="solo",
                x_created_at=OLD,
                created_at=utcnow(),
                fields=[],
                kinds=[],
                recency="any",
                test_correct=0,
                test_total=0,
            )
        )
        session.commit()
        solo = session.scalar(select(Contributor).where(Contributor.x_id == "x-only"))
        assert solo is not None
        assert solo.github_id is None
        assert display_login(solo) == "@solo"
    finally:
        session.close()


def test_sqlite_upgrade_relaxes_github_columns(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    engine = make_engine(f"sqlite+pysqlite:///{db_path}")
    try:
        init_db(engine, corpus_indexes=False)
        _legacy_contributors_only(engine, postgres=False)
        _assert_migrated(engine)
    finally:
        engine.dispose()


def test_postgres_upgrade_relaxes_github_columns():
    url = os.environ.get(
        "PUBLICPAPERS_TEST_DATABASE_URL",
        "postgresql+psycopg://publicpapers:publicpapers@127.0.0.1:5432/publicpapers_test",
    )
    if not url.startswith("postgresql"):
        url = "postgresql+psycopg://publicpapers:publicpapers@127.0.0.1:5432/publicpapers_test"
    engine = make_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
        init_db(engine, corpus_indexes=False)
        _legacy_contributors_only(engine, postgres=True)
        _assert_migrated(engine)
    finally:
        engine.dispose()


def test_new_database_init_allows_x_only_rows(tmp_path: Path):
    engine = make_engine("sqlite+pysqlite:///:memory:")
    init_db(engine, corpus_indexes=False)
    session = make_session_factory(engine)()
    try:
        session.add(
            Contributor(
                id="x-new",
                x_id="42",
                x_username="newbie",
                x_created_at=YOUNG,
                created_at=NOW,
                fields=[],
                kinds=[],
                recency="any",
                test_correct=0,
                test_total=0,
            )
        )
        session.commit()
        row = session.get(Contributor, "x-new")
        assert row.github_id is None
        assert account_created_at(row) == YOUNG
    finally:
        session.close()
        engine.dispose()
