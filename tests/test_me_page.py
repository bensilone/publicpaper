"""Signed-out HTML account pages redirect; /api/me stays JSON 401."""

from sqlalchemy import select

from publicpapers.models import Contributor
from publicpapers.service import issue_token
from tests.test_api import auth, make_user

CREATED = "2014-09-26T00:00:00+00:00"


def test_signed_out_html_account_pages_redirect_to_auth(client):
    for path in ("/me", "/me/confirmed", "/my-submissions"):
        page = client.get(path, follow_redirects=False)
        assert page.status_code == 302, path
        assert page.headers["location"].endswith("/auth"), path
        assert "token_missing" not in page.text
        assert "No API token was sent" not in page.text
        bad = client.get(
            path,
            headers={"Authorization": "Bearer not-a-real-token"},
            follow_redirects=False,
        )
        assert bad.status_code == 302, path
        assert bad.headers["location"].endswith("/auth"), path
        assert "token_invalid" not in bad.text

    missing = client.get("/api/me")
    assert missing.status_code == 401
    assert missing.json()["error"] == "token_missing"
    invalid = client.get("/api/me", headers={"Authorization": "Bearer not-a-real-token"})
    assert invalid.status_code == 401
    assert invalid.json()["error"] == "token_invalid"


def test_signed_in_me_page_returns_200_and_formats_dates(client):
    make_user(client, "dated-reader", CREATED)
    page = client.get("/me", headers=auth("dated-reader", CREATED))
    assert page.status_code == 200
    assert "dated-reader" in page.text
    assert "Effective account created Sep 26, 2014" in page.text
    assert "created Sep 26, 2014" in page.text
    assert "2014-09-26T" not in page.text

    api = client.get("/api/me", headers=auth("dated-reader", CREATED))
    assert api.status_code == 200
    body = api.json()
    assert body["account_created_at"].startswith("2014-09-26T")
    assert body["github"]["created_at"].startswith("2014-09-26T")
    assert body["github_created_at"].startswith("2014-09-26T")


def test_cookie_session_can_open_me_page(client):
    make_user(client, "cookie-reader", CREATED)
    session = client.app.state.Session()
    try:
        helper = session.scalar(select(Contributor).where(Contributor.github_login == "cookie-reader"))
        raw = issue_token(session, helper)
        session.commit()
    finally:
        session.close()
    client.cookies.set("pp_token", raw)
    page = client.get("/me")
    assert page.status_code == 200
    assert "cookie-reader" in page.text
    client.cookies.clear()
    signed_out = client.get("/me", follow_redirects=False)
    assert signed_out.status_code == 302
    assert signed_out.headers["location"].endswith("/auth")
