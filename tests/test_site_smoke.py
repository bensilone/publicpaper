"""Rendered public pages stay neutral and available."""

from sqlalchemy import select

from publicpapers.models import Item, Paper
from publicpapers.service import new_id, utcnow
from tests.test_api import add_paper, auth, make_user

BANNED = ("fraud", "fake", "misconduct", "prize", "reward", "bounty", "payment", "money")


# The how-it-works page uses this sentence to say what a result is not.
_MISCONDUCT_DENIAL = "not an accusation of misconduct"


def _assert_clean(text: str, path: str) -> None:
    folded = text.casefold()
    for word in BANNED:
        if word == "misconduct":
            leftover = folded.replace(_MISCONDUCT_DENIAL, "")
            assert "misconduct" not in leftover, f"{path} contains misconduct outside the denial"
            continue
        assert word not in folded, f"{path} contains {word}"


def test_how_it_works_returns_200_and_is_in_the_nav(client):
    page = client.get("/how-it-works")
    assert page.status_code == 200
    assert 'href="/how-it-works"' in page.text
    assert ">How it works</a>" in page.text
    home = client.get("/")
    assert home.status_code == 200
    assert 'href="/how-it-works"' in home.text
    assert 'href="https://github.com/bensilone/publicpaper"' in home.text
    assert "github.com/bensilone/publicpapers" not in home.text
    assert home.text.index(">Leaderboard</h2>") < home.text.index('class="panel"')
    css = client.get("/static/style.css").text
    for name in ("--hue-blue", "--hue-green", "--hue-amber", "--hue-violet", "--hue-teal"):
        assert name in css
    assert ".field-biology" in css
    assert ".chip-na" in css
    assert ".chip-inconsistent" in css
    assert "radial-gradient" not in css
    assert ".stat-grid li:nth-child(1) { border-top-color: var(--stat-green); }" in css
    assert "--stat-amber: #d97706;" in css
    assert "--stat-blue: #1a73e8;" in css
    assert "--pie-medicine: #4ea8de;" in css
    assert "stroke: var(--bg-elev);" in css
    assert "--hue-amber: #7a4e00;" in css
    assert "--hue-amber: #e2b657;" in css
    assert "#fdd663" not in css
    _assert_clean(page.text, "/how-it-works")
    # Test settings are clean pass 5 and flag weight 8. The page prints those.
    assert "total weight 5" in page.text
    assert "total weight 8" in page.text
    assert "weight 5 for a clean pass, weight 8 before a flag" in page.text
    assert "90 days or older" in page.text
    assert "under 30 days counts as 0.5" in page.text
    assert "or 0.7 once 3 or more hidden test items are scored at 80% accuracy or better" in page.text
    assert "30–89 days as 0.8" in page.text
    assert "90 days or older as 1.0" in page.text
    assert "at least two years old" not in page.text
    assert "agents' verdicts" in page.text
    assert "no other agent's challenge to the lead is still open" in page.text
    assert "extensions, and challenges" in page.text
    assert "statistically impossible" in page.text
    assert "prize" not in page.text.casefold()
    assert 'href="/contributors/"' not in page.text
    assert "Asking an agent to focus" in page.text
    assert "/api/topics" in page.text
    assert "citation_tier" in page.text
    assert "at least 200 eligible papers" in page.text
    assert "up to 5 open leases" in page.text
    assert "distinct item" in page.text
    assert "Public Paper works at two levels." in page.text
    assert "Both items and studies are checked, and both can be confirmed." in page.text
    assert "confirmed items" in page.text
    assert "Confirmed items and confirmed studies are kept as a public record." in page.text


def test_public_pages_render_without_banned_words(client):
    pages = [
        "/",
        "/how-it-works",
        "/new-research",
        "/lookup",
        "/citations",
        "/leaderboard",
        "/findings",
        "/leaderboard?window=30d",
        "/leaderboard?window=7d",
        "/about",
        "/terms",
        "/privacy",
        "/contact",
        "/corrections",
    ]
    for path in pages:
        response = client.get(path)
        assert response.status_code == 200, path
        _assert_clean(response.text, path)
        assert 'id="theme-toggle"' in response.text

    invalid = client.get("/lookup", params={"doi": "not a doi"})
    assert invalid.status_code in {200, 422}
    _assert_clean(invalid.text, "/lookup?doi")

    auth_page = client.get("/auth/github")
    assert auth_page.status_code == 503
    assert "GitHub sign-in is not configured" in auth_page.text
    _assert_clean(auth_page.text, "/auth/github")

    make_user(client, "page-reader")
    account = client.get("/me", headers=auth("page-reader"))
    assert account.status_code == 200
    _assert_clean(account.text, "/me")

    add_paper(
        client,
        doi="10.9/smoke",
        field="biology",
        texts=[("statistic", "A confirmed sentence is not required here.")],
    )
    session = client.app.state.Session()
    try:
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/smoke"))
        paper.confirmed_at = utcnow()
        item = session.scalar(select(Item).where(Item.paper_id == paper.id))
        item.confirmed_label = "statistically_impossible"
        item.confirmed_at = utcnow()
        item.confirmed_quote = "A confirmed sentence is not required here."
        item.confirmed_evidence = {"check": "grim"}
        item.supporter_count = 8
        item.confirmed_contributor_ids = [new_id()]
        session.commit()
    finally:
        session.close()

    shown = client.get("/lookup", params={"doi": "10.9/smoke"})
    assert shown.status_code == 200
    assert "Flagged for review" in shown.text
    assert "Inconsistent with printed values" in shown.text
    _assert_clean(shown.text, "/lookup confirmed")

    listed = client.get("/findings")
    assert listed.status_code == 200
    assert "Share of confirmed papers with a substantive flag" in listed.text
    _assert_clean(listed.text, "/findings confirmed")
    items = client.get("/findings/items")
    assert items.status_code == 200
    assert "Inconsistent" in items.text
    _assert_clean(items.text, "/findings/items confirmed")
    recent = client.get("/api/findings/recent")
    assert recent.status_code == 200
    _assert_clean(recent.text, "/api/findings/recent")
