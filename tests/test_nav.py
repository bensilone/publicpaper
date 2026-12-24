"""Header navigation keeps the primary links visible and groups the rest."""

import re

NAV = re.compile(r'<nav id="site-nav".*?</nav>', re.S)
MORE_MENU = re.compile(r'<div id="nav-more-menu".*?</div>', re.S)

PRIMARY = (
    ('href="/how-it-works"', ">How it works</a>"),
    ('href="/leaderboard"', ">Leaderboard</a>"),
)
GROUPED = (
    ('href="/discoveries"', ">Discoveries</a>"),
    ('href="/lookup"', ">Look up</a>"),
    ('href="/citations"', ">Citations</a>"),
    ('href="/findings"', ">Findings</a>"),
    ('href="/join.txt"', ">join.txt</a>"),
)


def _nav(html: str) -> str:
    match = NAV.search(html)
    assert match, "header nav is missing"
    return match.group(0)


def _more_menu(nav: str) -> str:
    match = MORE_MENU.search(nav)
    assert match, "More menu is missing"
    return match.group(0)


def test_header_keeps_how_it_works_and_leaderboard_visible(client):
    page = client.get("/")
    assert page.status_code == 200
    nav = _nav(page.text)
    menu = _more_menu(nav)
    before_more = nav[: nav.index('id="nav-more-toggle"')]

    for href, label in PRIMARY:
        assert href in before_more
        assert label in before_more
        assert href not in menu

    assert "More" in nav
    assert 'id="nav-more-toggle"' in nav
    assert 'aria-expanded="false"' in nav
    assert 'aria-haspopup="true"' in nav
    assert 'aria-controls="nav-more-menu"' in nav
    assert 'href="/auth/github"' in nav
    assert ">Sign in</a>" in nav
    assert 'href="/me"' not in nav
    assert 'href="/me/confirmed"' not in nav
    assert 'href="/my-submissions"' not in nav


def test_header_groups_the_other_links_in_the_more_menu(client):
    page = client.get("/findings")
    nav = _nav(page.text)
    menu = _more_menu(nav)
    before_more = nav[: nav.index('id="nav-more-toggle"')]

    for href, label in GROUPED:
        assert href in menu
        assert label in menu
        assert href not in before_more

    for path in ("/discoveries", "/lookup", "/citations", "/findings"):
        response = client.get(path)
        assert response.status_code == 200, path
        grouped = _more_menu(_nav(response.text))
        for href, _label in GROUPED:
            assert href in grouped
    join = client.get("/join.txt")
    assert join.status_code == 200


def test_signed_in_header_keeps_account_and_groups_confirmed_studies(client):
    page = client.get("/", headers={"Authorization": "Bearer dev:nav-reader"})
    nav = _nav(page.text)
    menu = _more_menu(nav)
    before_more = nav[: nav.index('id="nav-more-toggle"')]
    assert 'href="/me"' in nav
    assert ">Account</a>" in nav
    assert 'href="/me"' not in menu
    assert 'href="/me/confirmed"' in menu
    assert ">Confirmed studies</a>" in menu
    assert 'href="/my-submissions"' in menu
    assert ">My submissions</a>" in menu
    assert 'href="/my-submissions"' not in before_more


def test_nav_script_and_styles_support_the_more_menu(client):
    script = client.get("/static/site.js").text
    css = client.get("/static/style.css").text
    assert 'getElementById("nav-more-toggle")' in script
    assert 'getElementById("nav-more-menu")' in script
    assert 'setAttribute("aria-expanded"' in script
    assert 'event.key !== "Escape"' in script
    assert "moreWrap.contains(event.target)" in script
    assert 'setAttribute("aria-current", "true")' in script
    assert ".nav-more-menu" in css
    assert ".nav-more.is-open .nav-more-chevron" in css
    assert '.nav-more-toggle[aria-current="true"]' in css
    assert "[data-theme=\"dark\"]" in css
