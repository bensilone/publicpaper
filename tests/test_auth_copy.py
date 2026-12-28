"""The sign-in page shows a copy button next to the API key."""

import re
from pathlib import Path

from fastapi.testclient import TestClient

from publicpapers.app import create_app
from publicpapers.config import Settings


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


def _signed_in(tmp_path: Path):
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
    original = site.app.state.http
    site.app.state.http = _GitHub()
    started = site.get("/auth/github", follow_redirects=False)
    state = started.cookies.get("oauth_state")
    page = site.get("/auth/github/callback", params={"code": "abc", "state": state})
    site.app.state.http = original
    return site, page


def test_callback_renders_a_copy_button_beside_the_api_key(tmp_path: Path):
    site, page = _signed_in(tmp_path)
    try:
        assert page.status_code == 200, page.text
        text = page.text
        assert text.index('id="api-key"') < text.index('id="copy-api-key"')
        assert 'aria-label="Copy API key"' in text
        assert 'title="Copy API key"' in text
        assert 'id="copy-api-key-status"' in text
        assert 'aria-live="polite"' in text
        assert ">Copied<" in text
        assert "icon-copy" in text
        assert "icon-check" in text
        token = re.search(r'id="api-key">([^<]+)', text).group(1).strip()
        assert token.startswith("pp_")
        assert token not in str(page.url)
        assert "console.log" not in text
        for href in re.findall(r'href="([^"]*)"', text):
            assert token not in href
        script = site.get("/static/site.js").text
        assert "navigator.clipboard.writeText" in script
        assert 'execCommand("copy")' in script
        assert "console.log" not in script
        css = site.get("/static/style.css").text
        assert ".token-row" in css
        assert ".icon-button.is-copied" in css
    finally:
        site.__exit__(None, None, None)


def test_the_copy_button_is_absent_before_a_key_exists(client):
    page = client.get("/auth/github")
    assert page.status_code == 503
    assert "copy-api-key" not in page.text
    assert "api-key" not in page.text
