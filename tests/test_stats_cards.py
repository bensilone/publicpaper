"""Homepage Stats cards, field tabs, New Research counts, and snapshot rebuilds."""

from datetime import timedelta

from sqlalchemy import select

from publicpapers.homepage import (
    SNAPSHOT_NAME,
    drop_homepage_snapshot_memory,
    payload_is_complete,
    reset_homepage_snapshot_cache,
)
from publicpapers.models import (
    Contributor,
    HomepageSnapshot,
    Item,
    Lead,
    OpenQuestion,
    Paper,
    PaperReview,
)
from publicpapers.service import new_id, utcnow
from tests.test_api import add_paper, lease_and_submit, make_user
from tests.test_stats import _stats_item, _stats_paper


def _contributor(session, login: str) -> Contributor:
    row = Contributor(
        id=new_id(),
        github_id=login,
        github_login=login,
        github_created_at=utcnow() - timedelta(days=800),
        created_at=utcnow() - timedelta(days=40),
        fields=[],
        kinds=[],
        recency="any",
        test_correct=3,
        test_total=3,
    )
    session.add(row)
    session.flush()
    return row


def _review(session, paper: Paper, contributor: Contributor, *, family: str, question: str) -> None:
    session.add(
        PaperReview(
            id=new_id(),
            paper_id=paper.id,
            contributor_id=contributor.id,
            model=family,
            model_family=family,
            study_design="observational",
            claims_match_results="mostly_supported",
            evidence_strength="moderate",
            data_available=True,
            code_available=False,
            preregistered=False,
            conflicts_disclosed=False,
            sample_size_summary="n = 10",
            core_claims=[{"claim": "The printed mean holds.", "quote": "A public check."}],
            key_limitations=[{"category": "sample_size", "note": "The sample is small.", "quote": "A public check."}],
            open_questions=[{"question": question, "quote": "A public check."}],
            key_concepts=["mean", "sample", "integer"],
            created_at=utcnow(),
        )
    )


def test_queued_in_progress_and_confirmed_are_disjoint(client):
    add_paper(
        client,
        doi="10.9/queued-study",
        field="biology",
        texts=[("statistic", "A queued sentence with no submission yet, n = 3.")],
    )
    add_paper(
        client,
        doi="10.9/progress-study",
        field="chemistry",
        texts=[("statistic", "The treated group had a mean score of 5.23 (N = 10) on the integer scale.")],
    )
    make_user(client, "progress-hand")
    session = client.app.state.Session()
    try:
        progress_item = session.scalar(
            select(Item.id).join(Paper, Paper.id == Item.paper_id).where(Paper.doi == "10.9/progress-study")
        )
    finally:
        session.close()
    submitted = lease_and_submit(
        client,
        "progress-hand",
        progress_item,
        {"check": "grim", "mean": "5.23", "n": 10},
        "The treated group had a mean score of 5.23 (N = 10) on the integer scale.",
        label="consistent",
    )
    assert submitted.status_code == 200, submitted.text

    session = client.app.state.Session()
    try:
        confirmed = _stats_paper(session, doi="10.9/confirmed-study", title="Confirmed study", confirmed=True)
        confirmed.field = "medicine"
        _stats_item(session, confirmed, label="consistent")
        session.commit()
    finally:
        session.close()

    body = client.get("/api/stats").json()
    assert body["papers"] == 3
    assert body["papers_queued"] == 1
    assert body["papers_in_progress"] == 1
    assert body["papers_confirmed"] == 1
    assert body["papers_queued"] + body["papers_in_progress"] + body["papers_confirmed"] == body["papers"]
    assert [row["field"] for row in body["fields_queued"]] == ["biology"]
    assert [row["field"] for row in body["fields_in_progress"]] == ["chemistry"]
    assert [row["field"] for row in body["fields_confirmed"]] == ["medicine"]
    page = client.get("/")
    assert page.status_code == 200
    assert "Queued" in page.text
    assert "In progress" in page.text
    assert "Confirmed" in page.text


def test_study_consistent_flagged_splits_and_item_findings(client):
    session = client.app.state.Session()
    try:
        clean = _stats_paper(session, doi="10.9/clean-study", title="Clean study", confirmed=True)
        _stats_item(session, clean, label="consistent")
        flagged = _stats_paper(session, doi="10.9/flag-study", title="Flag study", confirmed=True)
        _stats_item(session, flagged, label="consistent")
        _stats_item(session, flagged, label="inconsistent")
        open_paper = _stats_paper(session, doi="10.9/open-item", title="Open item study")
        _stats_item(session, open_paper, label="consistent")
        session.commit()
    finally:
        session.close()

    body = client.get("/api/stats").json()
    assert body["papers_confirmed"] == 2
    assert body["papers_initially_consistent"] == 1
    assert body["papers_initially_flagged"] == 1
    assert body["papers_initially_consistent"] + body["papers_initially_flagged"] == body["papers_confirmed"]
    # items_confirmed counts labeled confirmed items even before the study clears.
    # findings_* count only items on Layer 1 confirmed studies, so they need not sum
    # to items_confirmed. not_applicable items are also omitted from the split.
    assert body["items_confirmed"] == 4
    assert body["findings_consistent"] == 2
    assert body["findings_flagged"] == 1
    page = client.get("/")
    assert "Consistent 2 · Flagged 1" in page.text
    assert "Consistent 1 · Flagged 1" in page.text


def test_fully_confirmed_requires_layer2_consensus(client):
    session = client.app.state.Session()
    try:
        first = _contributor(session, "review-a")
        second = _contributor(session, "review-b")
        third = _contributor(session, "review-c")
        paper = _stats_paper(session, doi="10.9/layer2-full", title="Layer 2 study", confirmed=True)
        _stats_item(session, paper, label="inconsistent")
        _review(session, paper, first, family="claude", question="Does the pattern hold in a larger sample?")
        _review(session, paper, second, family="chatgpt", question="Does the pattern hold in a larger sample?")
        session.commit()
        paper_id = paper.id
    finally:
        session.close()

    before = client.get("/api/stats").json()
    assert before["papers_confirmed"] == 1
    assert before["papers_fully_confirmed"] == 0
    assert before["new_research_items"] == 0

    session = client.app.state.Session()
    try:
        paper = session.get(Paper, paper_id)
        third = session.scalar(select(Contributor).where(Contributor.github_login == "review-c"))
        _review(session, paper, third, family="gemini", question="Does the pattern hold in a larger sample?")
        session.commit()
    finally:
        session.close()

    after = client.get("/api/stats").json()
    assert after["papers_fully_confirmed"] == 1
    assert after["papers_fully_consistent"] == 0
    assert after["papers_fully_flagged"] == 1
    # Layer 2 has no consistent/flagged consensus outcome, so the split reuses
    # the Layer 1 rule: any flagged confirmed item marks the study Flagged.
    assert after["new_research_items"] == 1
    assert after["new_research_confirmed"] == 0
    page = client.get("/new-research")
    assert "Does the pattern hold in a larger sample?" in page.text


def test_new_research_counts_exclude_private_leads(client):
    session = client.app.state.Session()
    try:
        person = _contributor(session, "lead-author")
        paper = _stats_paper(session, doi="10.9/lead-study", title="Lead study", confirmed=True)
        _stats_item(session, paper, label="consistent")
        question = OpenQuestion(
            id=new_id(),
            paper_id=paper.id,
            quote="A public check.",
            question="Does the printed count hold?",
            kind="future_work",
            field="biology",
            status="accepted",
            support_ids=[],
            created_at=utcnow(),
            accepted_at=utcnow(),
        )
        session.add(question)
        session.flush()
        session.add(
            Lead(
                id=new_id(),
                question_id=question.id,
                paper_id=paper.id,
                proposer_id=person.id,
                claim="PRIVATE-LEAD-CLAIM should stay hidden",
                status="private",
                created_at=utcnow(),
            )
        )
        public = Lead(
            id=new_id(),
            question_id=question.id,
            paper_id=paper.id,
            proposer_id=person.id,
            claim="A public reproduced finding.",
            status="public",
            created_at=utcnow(),
            public_at=utcnow(),
        )
        session.add(public)
        session.commit()
        public_id = public.id
    finally:
        session.close()

    stats = client.get("/api/stats")
    body = stats.json()
    assert body["new_research_confirmed"] == 1
    assert body["new_research_items"] == 1
    dumped = stats.text
    assert "PRIVATE-LEAD-CLAIM" not in dumped
    assert "private" not in dumped
    page = client.get("/")
    assert "PRIVATE-LEAD-CLAIM" not in page.text
    listing = client.get("/new-research")
    assert "A public reproduced finding." in listing.text
    assert f'href="/new-research/{public_id}"' in listing.text
    redirected = client.get("/discoveries", follow_redirects=False)
    assert redirected.status_code == 301
    assert redirected.headers["location"].endswith("/new-research")
    moved = client.get(f"/discoveries/{public_id}?from=share", follow_redirects=False)
    assert moved.status_code == 301
    assert moved.headers["location"].endswith(f"/new-research/{public_id}?from=share")
    api = client.get("/api/discoveries")
    assert api.status_code == 200
    assert api.json()["findings"][0]["claim"] == "A public reproduced finding."


def test_incomplete_snapshot_rebuilds_instead_of_erroring(client):
    client.app.state.settings.homepage_snapshot_seconds = 1800
    reset_homepage_snapshot_cache()
    session = client.app.state.Session()
    try:
        session.add(
            HomepageSnapshot(
                name=SNAPSHOT_NAME,
                payload={
                    "stats": {
                        "papers_indexed": 0,
                        "papers": 0,
                        "papers_unchecked": 0,
                        "papers_in_progress": 0,
                        "papers_confirmed": 0,
                        "items_checked": 0,
                        "items_confirmed": 0,
                        "touches": 0,
                        "touches_24h": 0,
                        "contributors": 0,
                        "findings_consistent": 0,
                        "findings_flagged": 0,
                        "fields_indexed": [],
                        "fields_opened": [],
                        "checks_by_model": [],
                        "recent_confirmed": [],
                    },
                    "findings": [],
                    "leaders": [],
                    "leaderboards": {"all": [], "7d": [], "30d": []},
                },
                captured_at=utcnow(),
                refresh_started_at=None,
            )
        )
        session.commit()
    finally:
        session.close()
    drop_homepage_snapshot_memory()

    home = client.get("/")
    stats = client.get("/api/stats")
    assert home.status_code == 200
    assert stats.status_code == 200
    assert 'aria-label="Stats"' in home.text
    assert "papers_queued" in stats.json()
    assert "new_research_items" in stats.json()
    session = client.app.state.Session()
    try:
        row = session.get(HomepageSnapshot, SNAPSHOT_NAME)
        assert row is not None
        assert payload_is_complete(row.payload)
    finally:
        session.close()


def test_nav_and_sitemap_use_new_research(client):
    home = client.get("/")
    assert 'href="/new-research"' in home.text
    assert ">New research</a>" in home.text
    assert 'href="/discoveries"' not in home.text
    sitemap = client.get("/sitemap.xml")
    assert "/new-research" in sitemap.text
    assert "/discoveries" not in sitemap.text
    join = client.get("/join.txt").text
    assert "/new-research" in join
    assert "GET http://localhost:8000/api/discoveries" in join
