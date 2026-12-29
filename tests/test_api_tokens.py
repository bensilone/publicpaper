"""Several API keys can stay active for one GitHub account."""

import hashlib
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from publicpapers.app import create_app
from publicpapers.config import Settings
from publicpapers.models import ApiToken, Contributor
from publicpapers.service import TOKEN_CAP, issue_token


class _Response:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class _GitHub:
    def post(self, url, **kwargs):
        assert url == "https://github.com/login/oauth/access_token"
        return _Response({"access_token": "gho_test"})

    def get(self, url, **kwargs):
        assert url == "https://api.github.com/user"
        return _Response({"id": 4242, "login": "octo", "created_at": "2011-01-25T18:44:36Z"})

    def close(self):
        return None


def _oauth_app(tmp_path: Path):
    settings = Settings(
        database_url="sqlite+pysqlite:///:memory:",
        storage_backend="local",
        storage_dir=str(tmp_path),
        dev_auth=True,
        public_base_url="http://localhost:8000",
        github_client_id="client-id",
        github_client_secret="client-secret",
        lookup_notices=False,
        stats_cache_seconds=0,
        homepage_snapshot_seconds=0,
    )
    application = create_app(settings)
    site = TestClient(application, base_url="https://testserver")
    site.__enter__()
    site.app.state.http = _GitHub()
    return site


def _sign_in(site: TestClient) -> tuple[str, str]:
    started = site.get("/auth/github", follow_redirects=False)
    state = started.cookies.get("oauth_state")
    page = site.get("/auth/github/callback", params={"code": "abc", "state": state})
    assert page.status_code == 200, page.text
    token = re.search(r'id="api-key">([^<]+)', page.text).group(1).strip()
    return token, page.text


def _device_token(site: TestClient) -> str:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/device/code":
            return httpx.Response(
                200,
                json={
                    "device_code": "device-keys",
                    "user_code": "WXYZ-1234",
                    "verification_uri": "https://github.com/login/device",
                    "expires_in": 899,
                    "interval": 5,
                },
            )
        if request.url.path == "/login/oauth/access_token":
            return httpx.Response(200, json={"access_token": "gho_device"})
        if request.url.host == "api.github.com":
            return httpx.Response(
                200,
                json={"id": 4242, "login": "octo", "created_at": "2011-01-25T18:44:36Z"},
            )
        return httpx.Response(404, json={"error": "not_found"})

    site.app.state.http = httpx.Client(transport=httpx.MockTransport(handler))
    started = site.post("/api/auth/device", json={})
    assert started.status_code == 200, started.text
    issued = site.post("/api/auth/device/token", json={"device_code": "device-keys"})
    assert issued.status_code == 200, issued.text
    assert "expires in 90 days" in issued.json()["message"]
    return issued.json()["token"]


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def test_web_and_device_keys_stay_active_together(tmp_path: Path):
    site = _oauth_app(tmp_path)
    try:
        web, _page = _sign_in(site)
        device = _device_token(site)
        assert web != device
        assert site.get("/api/me", headers=_auth(web)).status_code == 200
        assert site.get("/api/me", headers=_auth(device)).status_code == 200
        listed = site.get("/api/me/tokens", headers=_auth(device)).json()["tokens"]
        assert len(listed) == 2
        current = [row for row in listed if row["is_current"]]
        assert len(current) == 1
        web_list = site.get("/api/me/tokens", headers=_auth(web)).json()["tokens"]
        assert [row["id"] for row in web_list if row["is_current"]] != [row["id"] for row in current]
    finally:
        site.__exit__(None, None, None)


def test_eleventh_key_drops_only_the_oldest(tmp_path: Path):
    site = _oauth_app(tmp_path)
    try:
        first, _page = _sign_in(site)
        session = site.app.state.Session()
        try:
            contributor = session.scalar(select(Contributor).where(Contributor.github_id == "4242"))
            oldest = session.scalar(select(ApiToken).where(ApiToken.contributor_id == contributor.id))
            base = datetime(2024, 1, 1, tzinfo=timezone.utc)
            oldest.created_at = base
            issued = [first]
            for index in range(1, TOKEN_CAP):
                raw = issue_token(session, contributor)
                row = session.scalar(select(ApiToken).where(ApiToken.token_hash == hashlib.sha256(raw.encode()).hexdigest()))
                row.created_at = base + timedelta(minutes=index)
                issued.append(raw)
            session.commit()
            newest = issue_token(session, contributor)
            session.commit()
        finally:
            session.close()
        assert site.get("/api/me", headers=_auth(first)).status_code == 401
        assert site.get("/api/me", headers=_auth(first)).json()["error"] == "token_invalid"
        assert "was revoked" in site.get("/api/me", headers=_auth(first)).json()["message"]
        for token in issued[1:] + [newest]:
            assert site.get("/api/me", headers=_auth(token)).status_code == 200
        listed = site.get("/api/me/tokens", headers=_auth(newest)).json()["tokens"]
        assert len(listed) == TOKEN_CAP
    finally:
        site.__exit__(None, None, None)


def test_token_list_marks_the_current_key_and_hides_secrets(tmp_path: Path):
    site = _oauth_app(tmp_path)
    try:
        first, _page = _sign_in(site)
        second, _page = _sign_in(site)
        response = site.get("/api/me/tokens", headers=_auth(second))
        assert response.status_code == 200
        body = response.json()
        assert set(body) == {"tokens"}
        rows = body["tokens"]
        assert len(rows) == 2
        assert rows[0]["created_at"] >= rows[1]["created_at"]
        assert rows[0]["is_current"] is True
        assert rows[1]["is_current"] is False
        dumped = response.text
        assert "token_hash" not in dumped
        assert first not in dumped
        assert second not in dumped
        for row in rows:
            assert set(row) == {"id", "created_at", "expires_at", "last_used_at", "is_current"}
            assert row["expires_at"]
        session = site.app.state.Session()
        try:
            hashes = list(session.scalars(select(ApiToken.token_hash)))
        finally:
            session.close()
        for digest in hashes:
            assert digest not in dumped
        older = site.get("/api/me/tokens", headers=_auth(first)).json()["tokens"]
        assert [row["id"] for row in older if row["is_current"]] == [rows[1]["id"]]
    finally:
        site.__exit__(None, None, None)


def test_revoke_one_key_and_hide_another_account(tmp_path: Path):
    site = _oauth_app(tmp_path)
    try:
        mine, _page = _sign_in(site)
        other_site_settings = site.app.state.settings
        del other_site_settings
        session = site.app.state.Session()
        try:
            stranger = Contributor(
                id="stranger-account",
                github_id="9999",
                github_login="other",
                github_created_at=datetime(2012, 1, 1, tzinfo=timezone.utc),
                created_at=datetime(2012, 1, 1, tzinfo=timezone.utc),
                fields=[],
                kinds=[],
                recency="any",
                payout_account=None,
                test_correct=0,
                test_total=0,
            )
            session.add(stranger)
            session.flush()
            stranger_token = issue_token(session, stranger)
            stranger_id = session.scalar(select(ApiToken.id).where(ApiToken.contributor_id == stranger.id))
            session.commit()
        finally:
            session.close()
        listed = site.get("/api/me/tokens", headers=_auth(mine)).json()["tokens"]
        mine_id = listed[0]["id"]
        hidden = site.delete(f"/api/me/tokens/{stranger_id}", headers=_auth(mine))
        assert hidden.status_code == 404
        assert hidden.json()["error"] == "token_not_found"
        assert site.get("/api/me", headers=_auth(stranger_token)).status_code == 200
        missing = site.delete("/api/me/tokens/does-not-exist", headers=_auth(mine))
        assert missing.status_code == 404
        revoked = site.delete(f"/api/me/tokens/{mine_id}", headers=_auth(mine))
        assert revoked.status_code == 200
        assert revoked.json() == {"revoked": 1}
        dead = site.get("/api/me", headers=_auth(mine))
        assert dead.status_code == 401
        assert dead.json()["error"] == "token_invalid"
    finally:
        site.__exit__(None, None, None)


def test_revoke_all_can_keep_or_drop_the_current_key(tmp_path: Path):
    site = _oauth_app(tmp_path)
    try:
        first, _page = _sign_in(site)
        second, _page = _sign_in(site)
        third, _page = _sign_in(site)
        kept = site.delete("/api/me/tokens?keep_current=true", headers=_auth(third))
        assert kept.status_code == 200
        assert kept.json() == {"revoked": 2}
        assert site.get("/api/me", headers=_auth(third)).status_code == 200
        assert site.get("/api/me", headers=_auth(first)).status_code == 401
        assert site.get("/api/me", headers=_auth(second)).status_code == 401
        listed = site.get("/api/me/tokens", headers=_auth(third)).json()["tokens"]
        assert len(listed) == 1
        assert listed[0]["is_current"] is True

        fourth, _page = _sign_in(site)
        dropped = site.delete("/api/me/tokens", headers=_auth(fourth))
        assert dropped.status_code == 200
        assert dropped.json() == {"revoked": 2}
        assert site.get("/api/me", headers=_auth(fourth)).status_code == 401
        assert site.get("/api/me", headers=_auth(third)).status_code == 401
    finally:
        site.__exit__(None, None, None)


def test_sign_in_page_lists_keys_and_revoke_controls(tmp_path: Path):
    site = _oauth_app(tmp_path)
    try:
        first, first_page = _sign_in(site)
        assert 'id="copy-api-key"' in first_page
        assert "Keys expire 90 days" in first_page
        assert "up to 10" in first_page
        assert "shown only once" in first_page
        assert "This key" in first_page
        assert ">Revoke<" in first_page
        assert "Revoke all other keys" in first_page
        assert 'id="revoke-other-keys"' in first_page
        assert "hidden" in first_page
        second, page = _sign_in(site)
        assert second in page
        assert first not in page
        assert page.count(">Revoke<") == 2
        assert "This key" in page
        assert 'id="revoke-other-keys"' in page
        assert 'class="key-actions" hidden' not in page
        session = site.app.state.Session()
        try:
            rows = list(session.scalars(select(ApiToken)))
        finally:
            session.close()
        assert len(rows) == 2
        for row in rows:
            assert row.id[:8] in page
            assert row.token_hash not in page
        script = site.get("/static/site.js").text
        assert 'Authorization: "Bearer "' in script
        assert "/api/me/tokens" in script
        assert "keep_current=true" in script
        css = site.get("/static/style.css").text
        assert ".key-badge" in css
        assert ".key-row" in css
    finally:
        site.__exit__(None, None, None)
