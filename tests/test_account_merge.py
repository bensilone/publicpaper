"""Empty identity transfer, confirmed account merge, and sign-in prevention."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

from publicpapers.ledger import append_contribution, verify_chain
from publicpapers.merge import merge_contributors
from publicpapers.models import (
    ApiToken,
    ClusterFlag,
    Contribution,
    Contributor,
    Item,
    Lead,
    Lease,
    MetadataSuggestion,
    MetadataVote,
    OpenQuestion,
    Paper,
    PaperReview,
    PendingMerge,
    PrivateLog,
    SiteReport,
    Submission,
)
from publicpapers.service import new_id, utcnow
from tests.test_api import add_paper
from tests.test_x_auth import _OAuth, _app, _github_sign_in, _x_sign_in


def _ids(site):
    session = site.app.state.Session()
    try:
        github = session.scalar(select(Contributor).where(Contributor.github_id == "4242"))
        x_row = session.scalar(select(Contributor).where(Contributor.x_id == "9988"))
        return (
            None if github is None else github.id,
            None if x_row is None else x_row.id,
        )
    finally:
        session.close()


def _confirm(site, page):
    nonce = None
    marker = 'name="nonce" value="'
    start = page.text.find(marker)
    assert start != -1, page.text
    nonce = page.text[start + len(marker) :].split('"', 1)[0]
    return site.post("/auth/merge/confirm", data={"nonce": nonce}, follow_redirects=False)


def _add_submission(session, contributor_id, item_id, *, created_at=None, fingerprint="fp"):
    when = created_at or utcnow()
    lease = Lease(
        id=new_id(),
        contributor_id=contributor_id,
        item_id=item_id,
        created_at=when,
        expires_at=when + timedelta(minutes=30),
        submitted_at=when,
    )
    session.add(lease)
    session.flush()
    row = Submission(
        id=new_id(),
        contributor_id=contributor_id,
        item_id=item_id,
        lease_id=lease.id,
        model="tester",
        quote="quote",
        extraction={"n": 10},
        bot_label="consistent",
        server_label="consistent",
        server_evidence={"check": "grim"},
        fingerprint=fingerprint,
        created_at=when,
        touched_at=when,
    )
    session.add(row)
    session.flush()
    return row


def test_empty_transfer_x_into_github(tmp_path: Path):
    site, _mock = _app(tmp_path)
    try:
        _x_sign_in(site)
        site.cookies.clear()
        github_token = _github_sign_in(site)
        started = site.get("/auth/x?link=1", follow_redirects=False)
        page = site.get("/auth/x/callback", params={"code": "x-code", "state": started.cookies.get("x_oauth_state")})
        assert page.status_code == 200, page.text
        assert "Transfer unused identity" in page.text
        confirmed = _confirm(site, page)
        assert confirmed.status_code == 303, confirmed.text
        me = site.get("/api/me", headers={"Authorization": f"Bearer {github_token}"}).json()
        assert me["github"]["id"] == "4242"
        assert me["x"]["id"] == "9988"
        session = site.app.state.Session()
        try:
            github = session.scalar(select(Contributor).where(Contributor.github_id == "4242"))
            leftover = session.scalar(select(Contributor).where(Contributor.x_id == "9988"))
            assert leftover is not None and leftover.id == github.id
            assert session.scalar(select(Contributor).where(Contributor.x_username == "olderbird", Contributor.github_id.is_(None))) is None
            logs = list(session.scalars(select(PrivateLog).where(PrivateLog.kind == "contributor_merge")))
            assert logs and logs[-1].payload["mode"] == "empty_transfer"
        finally:
            session.close()
    finally:
        site.__exit__(None, None, None)


def test_empty_transfer_github_into_x(tmp_path: Path):
    site, _mock = _app(tmp_path)
    try:
        _github_sign_in(site)
        site.cookies.clear()
        x_token = _x_sign_in(site)
        started = site.get("/auth/github?link=1", follow_redirects=False)
        page = site.get(
            "/auth/github/callback",
            params={"code": "abc", "state": started.cookies.get("oauth_state")},
        )
        assert page.status_code == 200, page.text
        assert "Transfer unused identity" in page.text
        confirmed = _confirm(site, page)
        assert confirmed.status_code == 303, confirmed.text
        me = site.get("/api/me", headers={"Authorization": f"Bearer {x_token}"}).json()
        assert me["x"]["id"] == "9988"
        assert me["github"]["id"] == "4242"
        assert me["account_created_at"].startswith("2010-03-21")
    finally:
        site.__exit__(None, None, None)


def test_signed_in_other_provider_signin_links_instead_of_creating(tmp_path: Path):
    oauth = _OAuth()
    site, _mock = _app(tmp_path, oauth)
    try:
        token = _github_sign_in(site)
        started = site.get("/auth/x", follow_redirects=False)
        linked = site.get("/auth/x/callback", params={"code": "x-code", "state": started.cookies.get("x_oauth_state")})
        assert linked.status_code == 200, linked.text
        me = site.get("/api/me", headers={"Authorization": f"Bearer {token}"}).json()
        assert me["github"]["id"] == "4242"
        assert me["x"]["id"] == "9988"
        session = site.app.state.Session()
        try:
            rows = list(session.scalars(select(Contributor).where(Contributor.merged_into_id.is_(None))))
            assert len(rows) == 1
        finally:
            session.close()
        choose = site.get("/auth")
        assert "original provider" in choose.text
        join = site.get("/join.txt").text
        assert "original provider" in join
        assert "/me" in join
    finally:
        site.__exit__(None, None, None)


def test_empty_transfer_rejects_activity_between_page_and_confirm(tmp_path: Path):
    site, _mock = _app(tmp_path)
    try:
        _x_sign_in(site)
        site.cookies.clear()
        _github_sign_in(site)
        started = site.get("/auth/x?link=1", follow_redirects=False)
        page = site.get("/auth/x/callback", params={"code": "x-code", "state": started.cookies.get("x_oauth_state")})
        assert "Transfer unused identity" in page.text
        item_ids = add_paper(site, doi="10.9/merge-empty", field="biology", texts=[("statistic", "Mean 5.20 (N = 10).")])
        session = site.app.state.Session()
        try:
            x_owner = session.scalar(select(Contributor).where(Contributor.x_id == "9988"))
            _add_submission(session, x_owner.id, item_ids[0])
            session.commit()
        finally:
            session.close()
        rejected = _confirm(site, page)
        assert rejected.status_code == 409, rejected.text
        assert "activity" in rejected.text
        session = site.app.state.Session()
        try:
            github = session.scalar(select(Contributor).where(Contributor.github_id == "4242"))
            x_owner = session.scalar(select(Contributor).where(Contributor.x_id == "9988"))
            assert github.id != x_owner.id
            assert github.x_id is None
        finally:
            session.close()
    finally:
        site.__exit__(None, None, None)


def test_merge_confirm_requires_session_and_csrf_nonce(tmp_path: Path):
    site, _mock = _app(tmp_path)
    try:
        _x_sign_in(site)
        site.cookies.clear()
        _github_sign_in(site)
        started = site.get("/auth/x?link=1", follow_redirects=False)
        page = site.get("/auth/x/callback", params={"code": "x-code", "state": started.cookies.get("x_oauth_state")})
        missing_nonce = site.post("/auth/merge/confirm", data={"nonce": "nope"}, follow_redirects=False)
        assert missing_nonce.status_code == 403
        token = site.cookies.get("pp_token")
        pending = site.cookies.get("merge_pending")
        site.cookies.clear()
        no_session = site.post("/auth/merge/confirm", data={"nonce": "x"}, follow_redirects=False)
        assert no_session.status_code == 401
        site.cookies.set("pp_token", token)
        site.cookies.set("merge_pending", pending)
        marker = 'name="nonce" value="'
        nonce = page.text[page.text.find(marker) + len(marker) :].split('"', 1)[0]
        ok = site.post("/auth/merge/confirm", data={"nonce": nonce}, follow_redirects=False)
        assert ok.status_code == 303
    finally:
        site.__exit__(None, None, None)


def _merge_nonce(page) -> str:
    marker = 'name="nonce" value="'
    return page.text[page.text.find(marker) + len(marker) :].split('"', 1)[0]


def _start_empty_x_merge(site):
    _x_sign_in(site)
    site.cookies.clear()
    github_token = _github_sign_in(site)
    started = site.get("/auth/x?link=1", follow_redirects=False)
    page = site.get("/auth/x/callback", params={"code": "x-code", "state": started.cookies.get("x_oauth_state")})
    assert page.status_code == 200, page.text
    return github_token, page, _merge_nonce(page)


def test_merge_confirm_rejects_tampered_replayed_expired_and_foreign_session(tmp_path: Path):
    site, _mock = _app(tmp_path)
    try:
        github_token, page, nonce = _start_empty_x_merge(site)
        pending_cookie = site.cookies.get("merge_pending")
        assert pending_cookie == nonce
        assert "|" not in pending_cookie

        site.cookies.set("merge_pending", "forged-token-value")
        tampered = site.post("/auth/merge/confirm", data={"nonce": "forged-token-value"}, follow_redirects=False)
        assert tampered.status_code in {400, 403, 409}
        session = site.app.state.Session()
        try:
            github = session.scalar(select(Contributor).where(Contributor.github_id == "4242"))
            x_owner = session.scalar(select(Contributor).where(Contributor.x_id == "9988"))
            assert github.x_id is None
            assert x_owner.id != github.id
        finally:
            session.close()

        site.cookies.set("merge_pending", pending_cookie)
        site.cookies.set("pp_token", github_token)
        first = site.post("/auth/merge/confirm", data={"nonce": nonce}, follow_redirects=False)
        assert first.status_code == 303, first.text
        replay = site.post("/auth/merge/confirm", data={"nonce": nonce}, follow_redirects=False)
        assert replay.status_code in {400, 403, 409}
    finally:
        site.__exit__(None, None, None)

    site, _mock = _app(tmp_path / "expired")
    try:
        _github_token, page, nonce = _start_empty_x_merge(site)
        session = site.app.state.Session()
        try:
            row = session.scalar(select(PendingMerge))
            row.expires_at = utcnow() - timedelta(minutes=1)
            session.commit()
        finally:
            session.close()
        expired = site.post("/auth/merge/confirm", data={"nonce": nonce}, follow_redirects=False)
        assert expired.status_code in {400, 403, 409}
        session = site.app.state.Session()
        try:
            github = session.scalar(select(Contributor).where(Contributor.github_id == "4242"))
            assert github.x_id is None
        finally:
            session.close()
    finally:
        site.__exit__(None, None, None)

    site, _mock = _app(tmp_path / "session")
    try:
        github_token, page, nonce = _start_empty_x_merge(site)
        pending_cookie = site.cookies.get("merge_pending")
        started = site.get("/auth/github", follow_redirects=False)
        resigned = site.get("/auth/github/callback", params={"code": "abc", "state": started.cookies.get("oauth_state")})
        assert resigned.status_code == 200
        new_token = resigned.cookies.get("pp_token") or site.cookies.get("pp_token")
        assert new_token and new_token != github_token
        site.cookies.set("merge_pending", pending_cookie)
        foreign = site.post("/auth/merge/confirm", data={"nonce": nonce}, follow_redirects=False)
        assert foreign.status_code in {400, 403, 409}
        session = site.app.state.Session()
        try:
            github = session.scalar(select(Contributor).where(Contributor.github_id == "4242"))
            assert github.x_id is None
        finally:
            session.close()
    finally:
        site.__exit__(None, None, None)


def _seed_full_activity(session, contributor_id, item_id, paper_id, other_id):
    append_contribution(
        session,
        contributor_id=contributor_id,
        role="confirmed_check",
        target_type="check",
        target_id=item_id,
        summary="Confirmed a check",
    )
    suggestion = MetadataSuggestion(
        id=new_id(),
        item_id=item_id,
        paper_id=paper_id,
        suggester_id=contributor_id,
        kind="field",
        proposed_value="biology",
        reason="wrong field",
        evidence="title",
        status="open",
        created_at=utcnow(),
    )
    session.add(suggestion)
    session.flush()
    session.add(
        MetadataVote(
            id=new_id(),
            suggestion_id=suggestion.id,
            contributor_id=other_id,
            vote="agree",
            created_at=utcnow(),
        )
    )
    question = OpenQuestion(
        id=new_id(),
        paper_id=paper_id,
        quote="quote",
        question="why?",
        kind="future_work",
        support_ids=[contributor_id],
        created_at=utcnow(),
    )
    session.add(question)
    session.flush()
    session.add(
        Lead(
            id=new_id(),
            question_id=question.id,
            paper_id=paper_id,
            proposer_id=contributor_id,
            claim="claim",
            created_at=utcnow(),
        )
    )
    session.add(
        SiteReport(
            id=new_id(),
            created_at=utcnow(),
            reporter_id=contributor_id,
            kind="bug",
            message="The page failed to load.",
            status="open",
        )
    )
    session.add(
        PaperReview(
            id=new_id(),
            paper_id=paper_id,
            contributor_id=contributor_id,
            model="tester",
            model_family="other",
            study_design="observational",
            claims_match_results="supported",
            evidence_strength="moderate",
            created_at=utcnow(),
        )
    )
    session.add(
        ClusterFlag(
            id=new_id(),
            paper_id=paper_id,
            reason="new_account_cluster",
            contributor_ids=[contributor_id, other_id],
            created_at=utcnow(),
        )
    )
    item = session.get(Item, item_id)
    item.confirmed_contributor_ids = [contributor_id]
    session.flush()
    return suggestion


def test_full_merge_overlapping_items_ledger_and_dry_run(tmp_path: Path):
    site, _mock = _app(tmp_path)
    try:
        _x_sign_in(site)
        session = site.app.state.Session()
        try:
            x_owner = session.scalar(select(Contributor).where(Contributor.x_id == "9988"))
            x_owner.test_correct = 1
            x_owner.test_total = 2
            x_id = x_owner.id
            session.commit()
        finally:
            session.close()
        site.cookies.clear()
        github_token = _github_sign_in(site)
        item_ids = add_paper(site, doi="10.9/merge-full", field="biology", texts=[("statistic", "Mean 5.20 (N = 10).")])
        session = site.app.state.Session()
        try:
            github = session.scalar(select(Contributor).where(Contributor.github_id == "4242"))
            paper = session.scalar(select(Paper).where(Paper.doi == "10.9/merge-full"))
            github.test_correct = 2
            github.test_total = 3
            earlier = utcnow() - timedelta(minutes=5)
            kept = _add_submission(session, github.id, item_ids[0], created_at=earlier, fingerprint="keep")
            later = _add_submission(session, x_id, item_ids[0], fingerprint="drop")
            _seed_full_activity(session, x_id, item_ids[0], paper.id, github.id)
            github_id = github.id
            kept_id = kept.id
            later_id = later.id
            session.commit()
        finally:
            session.close()

        started = site.get("/auth/x?link=1", follow_redirects=False)
        page = site.get("/auth/x/callback", params={"code": "x-code", "state": started.cookies.get("x_oauth_state")})
        assert page.status_code == 200, page.text
        assert "Merge into this account" in page.text
        assert "Ledger entries" in page.text

        session = site.app.state.Session()
        try:
            dry = merge_contributors(
                session,
                site.app.state.storage,
                site.app.state.settings,
                source_id=x_id,
                target_id=github_id,
                dry_run=True,
            )
            session.rollback()
            assert dry["dry_run"] is True
            assert dry["voided_submissions"]
            still = session.get(Contributor, x_id)
            assert still.x_id == "9988"
            assert still.merged_into_id is None
        finally:
            session.close()

        confirmed = _confirm(site, page)
        assert confirmed.status_code == 303, confirmed.text
        me = site.get("/api/me", headers={"Authorization": f"Bearer {github_token}"}).json()
        assert me["x"]["id"] == "9988"
        assert me["test_total"] == 5
        session = site.app.state.Session()
        try:
            github = session.get(Contributor, github_id)
            source = session.get(Contributor, x_id)
            assert github.x_id == "9988"
            assert source.merged_into_id == github_id
            assert source.x_id is None
            kept_row = session.get(Submission, kept_id)
            later_row = session.get(Submission, later_id)
            assert kept_row.contributor_id == github_id
            assert kept_row.voided_at is None
            assert later_row.contributor_id == github_id
            assert later_row.voided_at is not None
            assert "account merge" in (later_row.void_reason or "")
            live = list(
                session.scalars(
                    select(Submission).where(
                        Submission.contributor_id == github_id,
                        Submission.item_id == item_ids[0],
                        Submission.voided_at.is_(None),
                    )
                )
            )
            assert len(live) == 1
            originals = list(session.scalars(select(Contribution).where(Contribution.contributor_id == x_id)))
            assert originals
            copied = list(
                session.scalars(
                    select(Contribution).where(
                        Contribution.contributor_id == github_id,
                        Contribution.role == "confirmed_check",
                    )
                )
            )
            assert copied
            assert verify_chain(session)
            item = session.get(Item, item_ids[0])
            assert x_id not in (item.confirmed_contributor_ids or [])
            if item.confirmed_contributor_ids:
                assert github_id in item.confirmed_contributor_ids
            flag = session.scalar(select(ClusterFlag))
            assert github_id in (flag.contributor_ids or [])
            assert x_id not in (flag.contributor_ids or [])
            votes = list(session.scalars(select(MetadataVote)))
            assert all(vote.contributor_id == github_id for vote in votes)
            tokens = list(session.scalars(select(ApiToken).where(ApiToken.contributor_id == github_id)))
            assert 1 <= len(tokens) <= 10
        finally:
            session.close()
    finally:
        site.__exit__(None, None, None)


def test_cli_merge_dry_run_prints_plan(tmp_path: Path, monkeypatch, capsys):
    from publicpapers.config import get_settings
    from publicpapers.db import init_db, make_engine, make_session_factory
    from publicpapers.jobs.contributors import main as contributors_main

    db_path = tmp_path / "cli.db"
    url = f"sqlite+pysqlite:///{db_path}"
    engine = make_engine(url)
    init_db(engine, corpus_indexes=False)
    session = make_session_factory(engine)()
    try:
        source = Contributor(
            id="src-cli",
            x_id="55",
            x_username="fromx",
            x_created_at=utcnow(),
            created_at=utcnow(),
            fields=[],
            kinds=[],
            recency="any",
            test_correct=0,
            test_total=0,
        )
        target = Contributor(
            id="dst-cli",
            github_id="77",
            github_login="intogh",
            github_created_at=utcnow(),
            created_at=utcnow(),
            fields=[],
            kinds=[],
            recency="any",
            test_correct=0,
            test_total=0,
        )
        session.add_all([source, target])
        session.commit()
    finally:
        session.close()
        engine.dispose()
    monkeypatch.setenv("PUBLICPAPERS_DATABASE_URL", url)
    monkeypatch.setenv("PUBLICPAPERS_STORAGE_DIR", str(tmp_path / "cli-store"))
    get_settings.cache_clear()

    def _no_init(*_args, **_kwargs):
        raise AssertionError("dry-run must not run init_db or migrations")

    monkeypatch.setattr("publicpapers.jobs.contributors.init_db", _no_init)
    try:
        code = contributors_main(["merge", "--from", "src-cli", "--into", "dst-cli", "--dry-run"])
        assert code == 0
        printed = capsys.readouterr().out
        assert "dry-run merge src-cli -> dst-cli" in printed
        assert "no changes written" in printed
        engine = make_engine(url)
        session = make_session_factory(engine)()
        try:
            source = session.get(Contributor, "src-cli")
            target = session.get(Contributor, "dst-cli")
            assert source.x_id == "55"
            assert source.merged_into_id is None
            assert target.github_id == "77"
            assert target.x_id is None
        finally:
            session.close()
            engine.dispose()
    finally:
        get_settings.cache_clear()
