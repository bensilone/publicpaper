"""API keys expire, record last use, and can be rotated without a sudden cutover."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select, text

from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.models import ApiToken, Contributor
from publicpapers.service import TOKEN_TTL_DAYS, issue_token, utcnow
from tests.test_api_tokens import _auth, _oauth_app, _sign_in


def test_new_key_expires_in_ninety_days_and_lists_expiry(tmp_path: Path):
    site = _oauth_app(tmp_path)
    try:
        token, _page = _sign_in(site)
        listed = site.get("/api/me/tokens", headers=_auth(token)).json()["tokens"]
        assert len(listed) == 1
        expires = datetime.fromisoformat(listed[0]["expires_at"])
        created = datetime.fromisoformat(listed[0]["created_at"])
        delta = expires - created
        assert timedelta(days=TOKEN_TTL_DAYS - 1) < delta < timedelta(days=TOKEN_TTL_DAYS + 1)
        me = site.get("/api/me", headers=_auth(token))
        assert me.status_code == 200
        listed = site.get("/api/me/tokens", headers=_auth(token)).json()["tokens"]
        assert listed[0]["last_used_at"]
    finally:
        site.__exit__(None, None, None)


def test_expired_key_returns_token_expired(tmp_path: Path):
    site = _oauth_app(tmp_path)
    try:
        token, _page = _sign_in(site)
        session = site.app.state.Session()
        try:
            row = session.scalar(select(ApiToken))
            row.expires_at = utcnow() - timedelta(seconds=1)
            session.commit()
        finally:
            session.close()
        dead = site.get("/api/me", headers=_auth(token))
        assert dead.status_code == 401
        assert dead.json()["error"] == "token_expired"
    finally:
        site.__exit__(None, None, None)


def test_rotate_issues_a_new_key_and_revokes_the_old_one(tmp_path: Path):
    site = _oauth_app(tmp_path)
    try:
        old, _page = _sign_in(site)
        rotated = site.post("/api/me/tokens/rotate", headers=_auth(old))
        assert rotated.status_code == 200, rotated.text
        body = rotated.json()
        new = body["token"]
        assert new != old
        assert body["revoked_id"]
        assert body["expires_at"]
        assert site.get("/api/me", headers=_auth(old)).status_code == 401
        assert site.get("/api/me", headers=_auth(new)).status_code == 200
        listed = site.get("/api/me/tokens", headers=_auth(new)).json()["tokens"]
        assert len(listed) == 1
        assert listed[0]["is_current"] is True
    finally:
        site.__exit__(None, None, None)


def test_legacy_key_without_expiry_stays_valid_until_boot_backfill(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    engine = make_engine(f"sqlite+pysqlite:///{db_path}")
    init_db(engine, corpus_indexes=False)
    session = make_session_factory(engine)()
    try:
        contributor = Contributor(
            id="legacy-account",
            github_id="4242",
            github_login="octo",
            github_created_at=datetime(2011, 1, 25, tzinfo=timezone.utc),
            created_at=datetime(2011, 1, 25, tzinfo=timezone.utc),
            fields=[],
            kinds=[],
            recency="any",
            payout_account=None,
            test_correct=0,
            test_total=0,
        )
        session.add(contributor)
        session.flush()
        raw = issue_token(session, contributor)
        session.execute(text("UPDATE api_tokens SET expires_at = NULL"))
        session.commit()
        row = session.scalar(select(ApiToken))
        assert row.expires_at is None
    finally:
        session.close()
        engine.dispose()

    engine = make_engine(f"sqlite+pysqlite:///{db_path}")
    init_db(engine, corpus_indexes=False)
    session = make_session_factory(engine)()
    try:
        row = session.scalar(select(ApiToken))
        assert row.expires_at is not None
        expires = row.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        remaining = expires - utcnow()
        assert timedelta(days=TOKEN_TTL_DAYS - 1) < remaining < timedelta(days=TOKEN_TTL_DAYS + 1)
        from publicpapers.config import Settings
        from publicpapers.service import contributor_from_bearer

        settings = Settings(
            database_url=f"sqlite+pysqlite:///{db_path}",
            public_base_url="http://localhost:8000",
            dev_auth=True,
        )
        found = contributor_from_bearer(session, settings, raw)
        assert found.id == "legacy-account"
    finally:
        session.close()
        engine.dispose()


def test_join_documents_expiry_and_rotate(tmp_path: Path):
    site = _oauth_app(tmp_path)
    try:
        join = site.get("/join.txt").text
        assert "Keys expire 90 days" in join
        assert "/api/me/tokens/rotate" in join
        assert "token_expired" in join
        stored = Path("join.txt").read_text(encoding="utf-8")
        assert "Keys expire 90 days" in stored
        assert "/api/me/tokens/rotate" in stored
    finally:
        site.__exit__(None, None, None)
