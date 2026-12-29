"""Leaderboard score includes Layer 2 reviews and public Discovery outcomes."""

from datetime import timedelta

from sqlalchemy import inspect, select, text

from publicpapers.db import init_db, upgrade_schema
from publicpapers.ledger import append_contribution
from publicpapers.models import (
    Contributor,
    Lead,
    OpenQuestion,
    Paper,
    PaperReview,
)
from publicpapers.service import (
    leaderboard_rows,
    new_id,
    parse_leaderboard_window,
    reset_leaderboard_cache,
    utcnow,
)
from tests.test_leaderboard_cache import _contributor, _item, _paper, _touch


def _review(session, contributor: Contributor, paper: Paper, *, family: str, when=None, voided=False):
    moment = when or utcnow()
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
            sample_size_summary="N = 4",
            created_at=moment,
            voided_at=moment if voided else None,
        )
    )


def _question(session, paper: Paper, *, status: str = "accepted") -> OpenQuestion:
    row = OpenQuestion(
        id=new_id(),
        paper_id=paper.id,
        quote="Whether the same pattern holds in a larger sample is unknown.",
        question="Does the pattern hold in a larger sample?",
        kind="statistic",
        status=status,
        created_at=utcnow(),
        accepted_at=utcnow() if status == "accepted" else None,
    )
    session.add(row)
    session.flush()
    return row


def _lead(session, question: OpenQuestion, proposer: Contributor, *, status: str) -> Lead:
    row = Lead(
        id=new_id(),
        question_id=question.id,
        paper_id=question.paper_id,
        proposer_id=proposer.id,
        claim="The printed mean is stable in a larger sample.",
        status=status,
        created_at=utcnow(),
        public_at=utcnow() if status == "public" else None,
    )
    session.add(row)
    session.flush()
    return row


def _credit(session, contributor: Contributor, *, role: str, target_type: str, target_id: str, when=None):
    row = append_contribution(
        session,
        contributor_id=contributor.id,
        role=role,
        target_type=target_type,
        target_id=target_id,
        summary=role,
    )
    if when is not None:
        row.created_at = when
    session.flush()
    return row


def _row(client, login: str, *, window: str | None = None) -> dict:
    params = {"window": window} if window else None
    board = client.get("/api/leaderboard", params=params).json()["contributors"]
    return next(row for row in board if row["login"] == login)


def test_layer2_review_points_and_consensus_bonus(client):
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/score-layer2")
        first = _contributor(session, "review-a")
        second = _contributor(session, "review-b")
        third = _contributor(session, "review-c")
        _review(session, first, paper, family="claude")
        session.commit()
    finally:
        session.close()

    one = _row(client, "review-a")
    assert one["submissions"] == 0
    assert one["layer2_reviews"] == 1
    assert one["layer2_consensus_reviews"] == 0
    assert one["score"] == 15

    session = client.app.state.Session()
    try:
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/score-layer2"))
        second = session.scalar(select(Contributor).where(Contributor.github_login == "review-b"))
        third = session.scalar(select(Contributor).where(Contributor.github_login == "review-c"))
        _review(session, second, paper, family="chatgpt")
        _review(session, third, paper, family="gemini")
        session.commit()
    finally:
        session.close()

    for login in ("review-a", "review-b", "review-c"):
        row = _row(client, login)
        assert row["layer2_reviews"] == 1
        assert row["layer2_consensus_reviews"] == 1
        assert row["score"] == 45


def test_voided_and_private_paper_reviews_earn_nothing(client):
    session = client.app.state.Session()
    try:
        public_paper = _paper(session, doi="10.9/score-voided")
        private_paper = _paper(session, doi="10.9/score-private-review")
        private_paper.public = False
        voided = _contributor(session, "voided-reviewer")
        hidden = _contributor(session, "private-reviewer")
        _review(session, voided, public_paper, family="claude", voided=True)
        _review(session, hidden, private_paper, family="claude")
        session.commit()
    finally:
        session.close()

    logins = [row["login"] for row in client.get("/api/leaderboard").json()["contributors"]]
    assert "voided-reviewer" not in logins
    assert "private-reviewer" not in logins


def test_discovery_points_are_public_and_outcome_based(client):
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/score-discovery")
        asker = _contributor(session, "question-hand")
        proposer = _contributor(session, "lead-hand")
        finder = _contributor(session, "finding-hand")
        private = _contributor(session, "private-lead-hand")
        failed = _contributor(session, "failed-hand")
        pending_asker = _contributor(session, "pending-question-hand")
        accepted = _question(session, paper, status="accepted")
        pending = _question(session, paper, status="pending")
        public_lead = _lead(session, accepted, proposer, status="public")
        private_lead = _lead(session, accepted, private, status="private")
        _credit(session, asker, role="raised_question", target_type="open_question", target_id=accepted.id)
        _credit(
            session,
            pending_asker,
            role="raised_question",
            target_type="open_question",
            target_id=pending.id,
        )
        _credit(session, proposer, role="proposed_lead", target_type="lead", target_id=public_lead.id)
        _credit(session, private, role="proposed_lead", target_type="lead", target_id=private_lead.id)
        _credit(session, finder, role="reproduced", target_type="finding", target_id=public_lead.id)
        _credit(session, finder, role="extended", target_type="lead", target_id=public_lead.id)
        _credit(session, finder, role="challenged", target_type="lead", target_id=public_lead.id)
        _credit(session, failed, role="failed_to_reproduce", target_type="lead", target_id=public_lead.id)
        _credit(session, finder, role="reproduced", target_type="finding", target_id=private_lead.id)
        session.commit()
    finally:
        session.close()

    asker = _row(client, "question-hand")
    assert asker["raised_questions"] == 1
    assert asker["discoveries"] == 1
    assert asker["score"] == 20

    proposer = _row(client, "lead-hand")
    assert proposer["public_leads"] == 1
    assert proposer["score"] == 75

    finder = _row(client, "finding-hand")
    assert finder["discovery_findings"] == 3
    assert finder["discoveries"] == 3
    assert finder["score"] == 120

    logins = [row["login"] for row in client.get("/api/leaderboard").json()["contributors"]]
    assert "private-lead-hand" not in logins
    assert "failed-hand" not in logins
    assert "pending-question-hand" not in logins
    page = client.get("/leaderboard").text
    assert "private-lead-hand" not in page
    assert "failed-hand" not in page
    api_text = client.get("/api/leaderboard").text
    assert "private-lead-hand" not in api_text
    assert "failed-hand" not in api_text


def test_layer2_only_and_discovery_only_contributors_appear(client):
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/score-only")
        reviewer = _contributor(session, "layer2-only")
        asker = _contributor(session, "discovery-only")
        question = _question(session, paper)
        _review(session, reviewer, paper, family="claude")
        _credit(session, asker, role="raised_question", target_type="open_question", target_id=question.id)
        session.commit()
    finally:
        session.close()

    board = {row["login"]: row for row in client.get("/api/leaderboard").json()["contributors"]}
    assert board["layer2-only"]["submissions"] == 0
    assert board["layer2-only"]["layer2_reviews"] == 1
    assert board["layer2-only"]["score"] == 15
    assert board["discovery-only"]["submissions"] == 0
    assert board["discovery-only"]["discoveries"] == 1
    assert board["discovery-only"]["score"] == 20
    page = client.get("/leaderboard")
    assert "Layer 2 reviews" in page.text
    assert "New research" in page.text
    assert "layer2-only" in page.text
    assert "discovery-only" in page.text


def test_windows_use_each_source_timestamp(client):
    now = utcnow()
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/score-window")
        mixed = _contributor(session, "window-mixed")
        stale = _contributor(session, "window-stale")
        item = _item(session, paper, text="Window scoring item.")
        _touch(session, mixed, item, when=now - timedelta(days=10))
        _review(session, mixed, paper, family="claude", when=now - timedelta(days=1))
        question = _question(session, paper)
        _credit(
            session,
            mixed,
            role="raised_question",
            target_type="open_question",
            target_id=question.id,
            when=now - timedelta(days=1),
        )
        _review(session, stale, paper, family="chatgpt", when=now - timedelta(days=10))
        session.commit()
    finally:
        session.close()

    week = {row["login"]: row for row in client.get("/api/leaderboard", params={"window": "7d"}).json()["contributors"]}
    assert set(week) == {"window-mixed"}
    assert week["window-mixed"]["submissions"] == 0
    assert week["window-mixed"]["layer2_reviews"] == 1
    assert week["window-mixed"]["raised_questions"] == 1
    assert week["window-mixed"]["score"] == 15 + 20

    month = {row["login"]: row for row in client.get("/api/leaderboard", params={"window": "30d"}).json()["contributors"]}
    assert set(month) == {"window-mixed", "window-stale"}
    assert month["window-mixed"]["submissions"] == 1
    assert month["window-mixed"]["confirmed_checks"] == 1
    assert month["window-mixed"]["papers_helped"] == 1
    assert month["window-mixed"]["score"] == 36 + 15 + 20
    assert month["window-stale"]["layer2_reviews"] == 1
    assert month["window-stale"]["score"] == 15

    all_time = {row["login"]: row for row in client.get("/api/leaderboard").json()["contributors"]}
    assert all_time["window-mixed"]["score"] == 36 + 15 + 20
    assert all_time["window-stale"]["score"] == 15

    reset_leaderboard_cache()
    session = client.app.state.Session()
    try:
        name, since = parse_leaderboard_window("7d", now=now)
        rows = leaderboard_rows(session, since=since, window=name, cache_seconds=0)
    finally:
        session.close()
    assert [row["login"] for row in rows] == ["window-mixed"]


def test_existing_api_fields_stay_and_new_fields_are_present(client):
    session = client.app.state.Session()
    try:
        person = _contributor(session, "compat-hand")
        paper = _paper(session, doi="10.9/score-compat")
        item = _item(session, paper, text="Compat item.")
        _touch(session, person, item)
        session.commit()
    finally:
        session.close()

    row = _row(client, "compat-hand")
    for key in (
        "login",
        "submissions",
        "confirmed_checks",
        "papers_helped",
        "score",
        "github_since",
        "account_since",
        "profile_url",
        "avatar_url",
        "test_accuracy",
    ):
        assert key in row
    assert row["layer2_reviews"] == 0
    assert row["discoveries"] == 0
    assert row["score"] == 36


def test_snapshot_refresh_shows_new_layer2_and_discovery_scores(client):
    from publicpapers.homepage import wait_for_homepage_refresh

    client.app.state.settings.homepage_snapshot_seconds = 1800
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/score-snap")
        reviewer = _contributor(session, "snap-reviewer")
        _review(session, reviewer, paper, family="claude")
        session.commit()
    finally:
        session.close()

    first = client.get("/api/leaderboard").json()["contributors"]
    assert first[0]["login"] == "snap-reviewer"
    assert first[0]["score"] == 15

    session = client.app.state.Session()
    try:
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/score-snap"))
        asker = _contributor(session, "snap-asker")
        question = _question(session, paper)
        _credit(session, asker, role="raised_question", target_type="open_question", target_id=question.id)
        session.commit()
    finally:
        session.close()

    stale = {row["login"] for row in client.get("/api/leaderboard").json()["contributors"]}
    assert stale == {"snap-reviewer"}

    session = client.app.state.Session()
    try:
        from publicpapers.models import HomepageSnapshot
        from publicpapers.homepage import SNAPSHOT_NAME, drop_homepage_snapshot_memory

        row = session.get(HomepageSnapshot, SNAPSHOT_NAME)
        assert row is not None
        row.captured_at = utcnow() - timedelta(hours=1)
        session.commit()
    finally:
        session.close()
    drop_homepage_snapshot_memory()
    refreshed = client.get("/api/leaderboard").json()["contributors"]
    wait_for_homepage_refresh(timeout=5)
    refreshed = client.get("/api/leaderboard").json()["contributors"]
    logins = {row["login"] for row in refreshed}
    assert "snap-reviewer" in logins
    assert "snap-asker" in logins
    asker = next(row for row in refreshed if row["login"] == "snap-asker")
    assert asker["score"] == 20


def test_leaderboard_indexes_are_created_idempotently(client):
    engine = client.app.state.engine
    init_db(engine, corpus_indexes=False)
    upgrade_schema(engine, corpus_indexes=False)
    upgrade_schema(engine, corpus_indexes=False)
    with engine.connect() as conn:
        if engine.dialect.name == "sqlite":
            names = {
                row[0]
                for row in conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'index'"))
            }
        else:
            names = {
                row[0]
                for row in conn.execute(text("SELECT indexname FROM pg_indexes"))
            }
    assert "ix_paper_reviews_live_contributor_created" in names
    assert "ix_contributions_role_created" in names
    assert inspect(engine).get_table_names()
