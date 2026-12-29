"""Header navigation lists every page link directly in the menu."""

import re

NAV = re.compile(r'<nav id="site-nav".*?</nav>', re.S)
NAV_HREF = re.compile(r'<a href="([^"]+)">([^<]+)</a>')

SIGNED_OUT_LINKS = (
    ("/how-it-works", "How it works"),
    ("/findings", "Findings"),
    ("/leaderboard", "Leaderboard"),
    ("/new-research", "New research"),
    ("/citations", "Citation web"),
    ("/lookup", "DOI Lookup"),
    ("/auth", "Sign in"),
)
SIGNED_IN_LINKS = (
    ("/how-it-works", "How it works"),
    ("/findings", "Findings"),
    ("/leaderboard", "Leaderboard"),
    ("/new-research", "New research"),
    ("/citations", "Citation web"),
    ("/lookup", "DOI Lookup"),
    ("/my-submissions", "My submissions"),
    ("/me", "Account"),
)


def _nav(html: str) -> str:
    match = NAV.search(html)
    assert match, "header nav is missing"
    return match.group(0)


def _nav_links(nav: str) -> list[tuple[str, str]]:
    return NAV_HREF.findall(nav)


def _assert_flat_menu(nav: str) -> None:
    assert "nav-more" not in nav
    assert 'id="nav-more-toggle"' not in nav
    assert 'id="nav-more-menu"' not in nav
    assert ">More<" not in nav
    assert "aria-haspopup" not in nav


def _assert_nav_order(nav: str, expected: tuple[tuple[str, str], ...]) -> None:
    assert _nav_links(nav) == list(expected)
    assert 'href="/join.txt"' not in nav
    assert ">join.txt</a>" not in nav
    assert 'href="/me/confirmed"' not in nav
    assert ">Confirmed studies</a>" not in nav
    assert ">Look up</a>" not in nav
    assert ">Citations</a>" not in nav


def test_header_lists_every_public_link_directly(client):
    page = client.get("/")
    assert page.status_code == 200
    nav = _nav(page.text)
    _assert_flat_menu(nav)
    _assert_nav_order(nav, SIGNED_OUT_LINKS)
    assert 'href="/my-submissions"' not in nav
    assert 'href="/me"' not in nav
    assert ">Account</a>" not in nav
    assert ">My submissions</a>" not in nav


def test_header_keeps_the_same_links_on_each_public_page(client):
    for path in (
        "/how-it-works",
        "/new-research",
        "/lookup",
        "/citations",
        "/findings",
        "/leaderboard",
    ):
        response = client.get(path)
        assert response.status_code == 200, path
        nav = _nav(response.text)
        _assert_flat_menu(nav)
        _assert_nav_order(nav, SIGNED_OUT_LINKS)
    join = client.get("/join.txt")
    assert join.status_code == 200


def test_signed_in_header_lists_account_links_directly(client):
    page = client.get("/", headers={"Authorization": "Bearer dev:nav-reader"})
    nav = _nav(page.text)
    _assert_flat_menu(nav)
    _assert_nav_order(nav, SIGNED_IN_LINKS)
    assert 'href="/auth"' not in nav
    assert ">Sign in</a>" not in nav


def test_homepage_places_join_txt_next_to_copy_for_your_agent(client):
    page = client.get("/")
    assert page.status_code == 200
    prompt = page.text.split('class="prompt-row"', 1)[1].split('id="copy-status"', 1)[0]
    assert 'id="copy-agent"' in prompt
    assert ">Copy for your agent</button>" in prompt
    assert 'href="/join.txt"' in prompt
    assert ">join.txt</a>" in prompt
    assert prompt.index('id="copy-agent"') < prompt.index('href="/join.txt"')
    nav = _nav(page.text)
    assert 'href="/join.txt"' not in nav


NOTEBOOK_URL = (
    "https://github.com/onyxtide/Python_Exercises/blob/"
    "6da8fdfdcf718e1535724e64f7582af1562d98b6/publicpaperloop.ipynb"
)
COLAB_URL = (
    "https://colab.research.google.com/github/onyxtide/Python_Exercises/blob/"
    "6da8fdfdcf718e1535724e64f7582af1562d98b6/publicpaperloop.ipynb"
)


def test_homepage_points_people_without_a_harness_to_the_community_notebook(client):
    page = client.get("/")
    assert page.status_code == 200
    box = page.text.split('id="agent"', 1)[1].split("</section>", 1)[0]
    assert "No agent harness?" in box
    assert "community notebook" in box
    assert "onyxtide" in box
    assert "command line or in" in box
    assert "Google Colab" in box
    assert "Community-made, not maintained by Public Paper." in box
    assert f'href="{NOTEBOOK_URL}"' in box
    assert f'href="{COLAB_URL}"' in box
    assert box.count('rel="noopener noreferrer"') >= 2
    assert "—" not in box
    css = client.get("/static/style.css").text
    assert ".agent-community" in css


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
    assert ".prompt-actions" in css


def test_signed_in_header_marks_the_account_state(client):
    signed_out = client.get("/").text
    signed_in = client.get("/", headers={"Authorization": "Bearer dev:nav-reader"}).text
    assert 'class="site-header"' in signed_out
    assert "is-signed-in" not in signed_out
    assert 'class="site-header is-signed-in"' in signed_in
    signed_in_nav = _nav(signed_in)
    signed_out_nav = _nav(signed_out)
    assert ">Sign in</a>" not in signed_in_nav
    assert ">Sign in</a>" in signed_out_nav
    assert ">My submissions</a>" in signed_in_nav
    assert ">Account</a>" in signed_in_nav
    assert ">My submissions</a>" not in signed_out_nav
    assert ">Account</a>" not in signed_out_nav
