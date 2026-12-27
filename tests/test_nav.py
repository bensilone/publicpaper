"""Header navigation lists every page link directly in the menu."""

import re

NAV = re.compile(r'<nav id="site-nav".*?</nav>', re.S)

PUBLIC_LINKS = (
    ('href="/how-it-works"', ">How it works</a>"),
    ('href="/discoveries"', ">Discoveries</a>"),
    ('href="/lookup"', ">Look up</a>"),
    ('href="/citations"', ">Citations</a>"),
    ('href="/findings"', ">Findings</a>"),
    ('href="/leaderboard"', ">Leaderboard</a>"),
    ('href="/join.txt"', ">join.txt</a>"),
    ('href="/auth/github"', ">Sign in</a>"),
)
SIGNED_IN_LINKS = (
    ('href="/my-submissions"', ">My submissions</a>"),
    ('href="/me/confirmed"', ">Confirmed studies</a>"),
    ('href="/me"', ">Account</a>"),
)


def _nav(html: str) -> str:
    match = NAV.search(html)
    assert match, "header nav is missing"
    return match.group(0)


def _assert_flat_menu(nav: str) -> None:
    assert "nav-more" not in nav
    assert 'id="nav-more-toggle"' not in nav
    assert 'id="nav-more-menu"' not in nav
    assert ">More<" not in nav
    assert "aria-haspopup" not in nav


def test_header_lists_every_public_link_directly(client):
    page = client.get("/")
    assert page.status_code == 200
    nav = _nav(page.text)
    _assert_flat_menu(nav)

    for href, label in PUBLIC_LINKS:
        assert href in nav
        assert label in nav

    for href, _label in SIGNED_IN_LINKS:
        assert href not in nav


def test_header_keeps_the_same_links_on_each_public_page(client):
    for path in (
        "/how-it-works",
        "/discoveries",
        "/lookup",
        "/citations",
        "/findings",
        "/leaderboard",
    ):
        response = client.get(path)
        assert response.status_code == 200, path
        nav = _nav(response.text)
        _assert_flat_menu(nav)
        for href, label in PUBLIC_LINKS:
            assert href in nav
            assert label in nav
    join = client.get("/join.txt")
    assert join.status_code == 200


def test_signed_in_header_lists_account_links_directly(client):
    page = client.get("/", headers={"Authorization": "Bearer dev:nav-reader"})
    nav = _nav(page.text)
    _assert_flat_menu(nav)
    for href, label in PUBLIC_LINKS + SIGNED_IN_LINKS:
        assert href in nav
        assert label in nav


def test_nav_script_and_styles_support_the_flat_menu(client):
    home = client.get("/").text
    script = client.get("/static/site.js").text
    css = client.get("/static/style.css").text
    assert 'id="nav-toggle"' in home
    assert 'aria-controls="site-nav"' in home
    assert 'getElementById("nav-toggle")' in script
    assert 'getElementById("nav-more-toggle")' not in script
    assert 'getElementById("nav-more-menu")' not in script
    assert "nav-more" not in script
    assert 'setAttribute("aria-expanded"' in script
    assert 'event.key !== "Escape"' in script
    assert 'setAttribute("aria-current", "page")' in script
    assert "href.length > bestLength" in script
    assert ".nav-more" not in css
    assert "width: min(88rem, calc(100% - 2rem));" in css
    assert ".nav-more-menu" not in css
    assert ".nav-more-toggle" not in css
    assert ".site-nav a[aria-current=\"page\"]" in css
    assert "@media (max-width: 1100px)" in css
    assert "@media (max-width: 1400px)" in css
    assert ".site-header.is-signed-in" in css
    assert "[data-theme=\"dark\"]" in css


def test_signed_in_header_marks_the_account_state(client):
    signed_out = client.get("/").text
    signed_in = client.get("/", headers={"Authorization": "Bearer dev:nav-reader"}).text
    assert 'class="site-header"' in signed_out
    assert "is-signed-in" not in signed_out
    assert 'class="site-header is-signed-in"' in signed_in
