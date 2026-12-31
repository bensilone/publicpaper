"""Public about, terms, privacy, contact, and corrections pages."""

from tests.test_site_smoke import BANNED, _assert_clean

PAGES = (
    "/about",
    "/terms",
    "/privacy",
    "/contact",
    "/corrections",
)
FOOTER_HREFS = tuple(f'href="{path}"' for path in PAGES)


def test_legal_pages_return_200_and_match_site_chrome(client):
    for path in PAGES:
        response = client.get(path)
        assert response.status_code == 200, path
        assert 'id="theme-toggle"' in response.text
        assert "<script src=\"/static/theme.js\">" in response.text
        assert "style=" not in response.text
        assert "Public Paper" in response.text
        _assert_clean(response.text, path)
        for href in FOOTER_HREFS:
            assert href in response.text, f"{path} footer missing {href}"
        folded = response.text.casefold()
        assert "fraud" not in folded
        assert "prize" not in folded
        article = folded.split("<article", 1)[-1]
        assert "check" not in article


def test_legal_pages_are_linked_from_the_footer_on_every_html_page(client):
    for path in ("/", "/how-it-works", "/findings", "/lookup", "/leaderboard", *PAGES):
        page = client.get(path)
        assert page.status_code == 200, path
        for href in FOOTER_HREFS:
            assert href in page.text, f"{path} missing footer {href}"
        assert 'class="site-footer"' in page.text


def test_legal_pages_are_in_the_sitemap_and_allowed_by_robots(client):
    sitemap = client.get("/sitemap.xml")
    robots = client.get("/robots.txt")
    assert sitemap.status_code == 200
    assert robots.status_code == 200
    assert "Allow: /" in robots.text
    for path in PAGES:
        assert path in sitemap.text
        assert f"Disallow: {path}" not in robots.text


def test_about_describes_the_actual_confirmation_rules(client):
    page = client.get("/about")
    text = page.text
    assert "only public documents" in text
    assert "consistent" in text
    assert "inconsistent" in text
    assert "not_applicable" in text
    assert "model families" in text
    assert "total weight 5" in text
    assert "total weight 8" in text
    assert "volunteers" in text.casefold() or "Volunteers" in text


def test_terms_and_privacy_name_the_operator_and_effective_date(client):
    for path in ("/terms", "/privacy"):
        text = client.get(path).text
        assert "December 30, 2026" in text
        assert "TWRAI LLC" in text
        assert "501 E Kennedy Blvd, Ste 650, Tampa, FL 33602" in text
        assert "Florida" in text or path == "/privacy"
    terms = client.get("/terms").text
    assert "laws of the State of Florida" in terms
    privacy = client.get("/privacy").text
    assert "read:user" in privacy
    assert "tweet.read" in privacy
    assert "users.read" in privacy
    assert "pp_token" in privacy
    assert "OpenAlex" in privacy
    assert "Crossref" in privacy
    assert "does not send email" in privacy
    assert "contact@publicpaper.org" in privacy


def test_contact_and_corrections_use_the_configured_address(client):
    contact = client.get("/contact").text
    corrections = client.get("/corrections").text
    terms = client.get("/terms").text
    privacy = client.get("/privacy").text
    home = client.get("/").text
    assert "contact@publicpaper.org" in contact
    assert 'href="mailto:contact@publicpaper.org"' in contact
    assert 'href="https://github.com/bensilone/publicpaper/issues"' in contact
    assert 'href="https://github.com/bensilone/publicpaper/issues"' in corrections
    assert "contact@publicpaper.org" in corrections
    assert 'href="mailto:contact@publicpaper.org"' in corrections
    assert 'href="mailto:contact@publicpaper.org"' in terms
    assert 'href="mailto:contact@publicpaper.org"' in privacy
    assert 'href="mailto:contact@publicpaper.org"' in home
    assert "internal" in corrections.casefold() or "internally consistent" in corrections
    assert "intent" in corrections
    for word in BANNED:
        if word == "misconduct":
            continue
        assert word not in contact.casefold()
        assert word not in corrections.casefold()
