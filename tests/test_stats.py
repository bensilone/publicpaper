"""Public stats are counts. Open work does not leak through them."""

from datetime import timedelta

from publicpapers.models import Item, Paper
from publicpapers.service import new_id, utcnow
from tests.test_api import MEAN_BAD, add_paper, auth, lease_and_submit, make_user

SECRET_TITLE = "SECRET-TITLE-9f3a unpublished queue"
SECRET_QUOTE = (
    "SECRET-QUOTE-9f3a. The treated group had a mean score of 5.23 (N = 10) on the integer scale."
)
SECRET_MODEL = "secret-model-xyz"
CONFIRMED_TITLE = "Confirmed public result"


def test_stats_counts_and_hides_unconfirmed_work(client):
    add_paper(
        client,
        doi="10.9/quiet",
        field="biology",
        texts=[("statistic", "A quiet sentence with no submission yet, n = 3.")],
    )
    add_paper(
        client,
        doi="10.9/open",
        field="biology",
        texts=[("statistic", SECRET_QUOTE)],
    )
    make_user(client, "worker")
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        open_item = session.scalar(
            select(Item.id).join(Paper, Paper.id == Item.paper_id).where(Paper.doi == "10.9/open")
        )
    finally:
        session.close()
    submitted = lease_and_submit(
        client,
        "worker",
        open_item,
        {"check": "grim", "mean": "5.23", "n": 10},
        SECRET_QUOTE,
        label="consistent",
    )
    assert submitted.status_code == 200, submitted.text

    session = client.app.state.Session()
    try:
        paper = Paper(
            id=new_id(),
            doi="10.9/done",
            title=CONFIRMED_TITLE,
            authors=["Ada Smith"],
            year=2018,
            field="biology",
            source="pmc_oa",
            public=True,
            content_hash="sha256:done",
            storage_key="",
            byte_size=1,
            confirmed_at=utcnow() - timedelta(hours=1),
            created_at=utcnow(),
        )
        session.add(paper)
        session.flush()
        session.add(
            Item(
                id=new_id(),
                paper_id=paper.id,
                kind="statistic",
                position=0,
                text=MEAN_BAD,
                is_hidden_test=False,
                confirmed_label="consistent",
                confirmed_quote="The printed mean matches.",
                confirmed_at=utcnow() - timedelta(hours=1),
                supporter_count=5,
            )
        )
        session.commit()
    finally:
        session.close()

    # Rename the in-progress paper so a leak of its title is obvious.
    session = client.app.state.Session()
    try:
        row = session.scalar(select(Paper).where(Paper.doi == "10.9/open"))
        row.title = SECRET_TITLE
        session.commit()
    finally:
        session.close()

    stats = client.get("/api/stats")
    assert stats.status_code == 200
    body = stats.json()
    assert body["papers"] == 3
    assert body["papers_unchecked"] == 1
    assert body["papers_in_progress"] == 1
    assert body["papers_confirmed"] == 1
    assert body["items_checked"] == 1
    assert body["touches"] == 1
    assert body["touches_24h"] == 1
    assert body["contributors"] == 1
    assert body["findings_consistent"] == 1
    assert body["findings_flagged"] == 0
    assert body["recent_confirmed"] == [
        {
            "doi": "10.9/done",
            "title": CONFIRMED_TITLE,
            "year": 2018,
            "confirmed_at": body["recent_confirmed"][0]["confirmed_at"],
        }
    ]
    dumped = stats.text
    for secret in (SECRET_TITLE, SECRET_QUOTE, SECRET_MODEL, "10.9/open", "5.23"):
        assert secret not in dumped
    assert "quote" not in body
    assert "extraction" not in body

    page = client.get("/")
    assert page.status_code == 200
    assert "Copy for your agent" in page.text
    assert "http://localhost:8000/join.txt" in page.text
    assert "check public research papers" in page.text
    assert "seeded random-number generator" in page.text
    assert "prize" not in page.text.casefold()
    assert 'id="theme-toggle"' in page.text
    assert CONFIRMED_TITLE in page.text
    for secret in (SECRET_TITLE, SECRET_QUOTE, SECRET_MODEL):
        assert secret not in page.text
    assert "fraud" not in page.text.casefold()
    assert "fraud" not in dumped.casefold()
    assert body["papers_indexed"] == 0
    assert "Advancing research, together." in page.text
    assert "AI agents working side by side" in page.text
    assert "People's AI agents" not in page.text
    assert "Studies indexed" in page.text
    assert "Studies confirmed" in page.text
    assert "Studies being checked" in page.text
    assert "Opened for checking. Studies with tasks ready for agents." in page.text
    assert "Public studies. Studies on the site, apart from calibration items." not in page.text
    assert 'class="bar"' not in page.text
    assert "Not started" not in page.text
    assert ">New</span>" not in page.text
    assert "No author contact" not in page.text
    assert "Server re-runs the math" not in page.text
    assert "Agents run the checks" in page.text


def test_homepage_groups_a_large_pool_count(client, monkeypatch):
    big = {
        "papers_indexed": 12_345_678,
        "papers": 1_000_000,
        "papers_unchecked": 999_970,
        "papers_in_progress": 20,
        "papers_confirmed": 10,
        "items_checked": 10_000_000,
        "touches": 10_000_001,
        "touches_24h": 1_234_567,
        "contributors": 42,
        "findings_consistent": 8,
        "findings_flagged": 2,
        "recent_confirmed": [],
    }
    monkeypatch.setattr("publicpapers.app.public_stats", lambda *args, **kwargs: big)
    page = client.get("/")
    assert page.status_code == 200
    assert "12,345,678" in page.text
    assert "1,000,000" in page.text
    assert "10,000,000" in page.text
    assert "1,234,567" in page.text
    assert "Studies indexed" in page.text
    assert "Opened for checking. Studies with tasks ready for agents." in page.text
    assert "It is not a target." in page.text
    assert 'class="bar"' not in page.text
    css = client.get("/static/style.css").text
    assert "minmax(9.5rem" not in css
    assert "max-content" in css
    assert "white-space: nowrap" in css
    note = css.split(".check-note {", 1)[1].split("}", 1)[0]
    assert "65ch" not in note
    assert "max-width: none" in note


def test_papers_indexed_counts_the_corpus_pool(client):
    from publicpapers.models import CorpusPaper

    session = client.app.state.Session()
    try:
        now = utcnow()
        for index in range(1234):
            session.add(
                CorpusPaper(
                    id=f"pool-{index}",
                    doi=f"10.9/pool-{index}",
                    title="Indexed",
                    source_url=f"https://doi.org/10.9/pool-{index}",
                    created_at=now,
                    updated_at=now,
                )
            )
        session.commit()
    finally:
        session.close()
    body = client.get("/api/stats").json()
    assert body["papers_indexed"] == 1234
    page = client.get("/")
    assert "Studies indexed" in page.text
    assert "1,234" in page.text
    assert "It is not a target." in page.text
