"""The public name is Public Paper and the public origin is publicpaper.org."""

from pathlib import Path

from fastapi.testclient import TestClient

from publicpapers.app import create_app
from publicpapers.config import CANONICAL_ORIGIN, Settings, origin_for_request


def test_default_origin_is_publicpaper():
    assert Settings.model_fields["public_base_url"].default == CANONICAL_ORIGIN
    assert CANONICAL_ORIGIN == "https://publicpaper.org"


def test_unknown_host_uses_the_configured_origin():
    assert origin_for_request("evil.example", "https", CANONICAL_ORIGIN) == CANONICAL_ORIGIN
    assert origin_for_request("localhost:8000", "http", CANONICAL_ORIGIN) == "http://localhost:8000"
    assert (
        origin_for_request("publicpaper-abc-uc.a.run.app", "http", CANONICAL_ORIGIN)
        == "https://publicpaper-abc-uc.a.run.app"
    )


def test_homepage_title_is_public_paper(client):
    page = client.get("/")
    assert page.status_code == 200
    assert "<title>Public Paper</title>" in page.text
    assert "PublicPapers" not in page.text
    assert "Advancing research, together." in page.text
    assert ">Confirm</h2>" in page.text
    assert ">Discover" in page.text
    docs = client.get("/openapi.json")
    assert docs.json()["info"]["title"] == "Public Paper"
    manifest = client.get("/static/site.webmanifest")
    assert manifest.json()["name"] == "Public Paper"
    assert manifest.json()["short_name"] == "PublicPaper"


def test_oauth_redirect_and_www_use_the_public_origin(tmp_path: Path):
    settings = Settings(
        database_url="sqlite+pysqlite:///:memory:",
        storage_backend="local",
        storage_dir=str(tmp_path),
        dev_auth=False,
        public_base_url=CANONICAL_ORIGIN,
        github_client_id="client-id",
        github_client_secret="client-secret",
    )
    application = create_app(settings)
    with TestClient(application, base_url="https://publicpaper.org") as site:
        page = site.get("/")
        assert '<link rel="canonical" href="https://publicpaper.org/">' in page.text
        assert 'property="og:url" content="https://publicpaper.org/"' in page.text
        robots = site.get("/robots.txt")
        assert "Sitemap: https://publicpaper.org/sitemap.xml" in robots.text
        started = site.get("/auth/github", follow_redirects=False)
        assert started.status_code == 302
        location = started.headers["location"]
        assert "redirect_uri=https%3A%2F%2Fpublicpaper.org%2Fauth%2Fgithub%2Fcallback" in location
        assert "run.app" not in location
    with TestClient(application, base_url="https://publicpaper-abc-uc.a.run.app") as cloud:
        started = cloud.get("/auth/github", follow_redirects=False)
        assert started.status_code == 302
        assert (
            "redirect_uri=https%3A%2F%2Fpublicpaper-abc-uc.a.run.app%2Fauth%2Fgithub%2Fcallback"
            in started.headers["location"]
        )
    with TestClient(application, base_url="https://www.publicpaper.org") as www:
        moved = www.get("/how-it-works", follow_redirects=False)
        assert moved.status_code == 301
        assert moved.headers["location"] == "https://publicpaper.org/how-it-works"
    with TestClient(application, base_url="https://evil.example") as evil:
        blocked = evil.get("/auth/github", follow_redirects=False)
        assert blocked.status_code == 400
