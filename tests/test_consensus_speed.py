"""Incremental consensus matches a full recompute, and a large pass stays short."""

import logging
import time

from sqlalchemy import select

from publicpapers.jobs.consensus import main, run_consensus
from publicpapers.models import Item, Paper, Submission
from publicpapers.service import new_id, utcnow
from tests.test_api import MEAN_OK, add_paper, lease_and_submit, make_user


def _snapshot(session) -> dict:
    session.expire_all()
    items = {
        item.id: (
            item.confirmed_label,
            item.confirmed_fingerprint,
            item.supporter_count,
            item.confirmed_at is not None,
        )
        for item in session.scalars(select(Item).where(Item.is_hidden_test.is_(False)))
    }
    papers = {
        paper.id: paper.confirmed_at is not None
        for paper in session.scalars(select(Paper).where(Paper.public.is_(True)))
    }
    return {"items": items, "papers": papers}


def test_incremental_matches_full_and_logs_phases(client, caplog):
    client.app.state.settings.clean_pass_weight = 1
    make_user(client, "ada")
    make_user(client, "bea")
    kept = add_paper(client, doi="10.9/cons-kept", field="medicine", texts=[("statistic", MEAN_OK)])[0]
    dropped = add_paper(client, doi="10.9/cons-drop", field="medicine", texts=[("statistic", MEAN_OK)])[0]
    quiet = add_paper(client, doi="10.9/cons-quiet", field="biology", texts=[("statistic", MEAN_OK)])[0]
    for name, item_id in (("ada", kept), ("bea", dropped), ("ada", quiet)):
        posted = lease_and_submit(
            client,
            name,
            item_id,
            {"check": "grim", "mean": "5.20", "n": 10},
            MEAN_OK,
        )
        assert posted.status_code == 200, posted.text

    session = client.app.state.Session()
    try:
        with caplog.at_level(logging.INFO, logger="publicpapers.consensus"):
            first = run_consensus(session, client.app.state.storage, client.app.state.settings, full=True)
        assert first["full"] is True
        assert first["papers"] >= 3
        assert "consensus phase=select" in caplog.text
        assert "consensus phase=recompute" in caplog.text
        assert "consensus phase=suggestions" in caplog.text
        idle = run_consensus(session, client.app.state.storage, client.app.state.settings, full=False)
        assert idle["papers"] == 0
        assert idle["items"] == 0
        assert idle["full"] is False

        session.expire_all()
        doomed = session.scalar(select(Submission).where(Submission.item_id == dropped))
        doomed.voided_at = utcnow()
        doomed.void_reason = "test"
        doomed.touched_at = utcnow()
        kept_row = session.scalar(select(Submission).where(Submission.item_id == kept))
        kept_row.label_amendments = [{"label": "inconsistent", "at": utcnow().isoformat(), "source": "contributor"}]
        kept_row.touched_at = utcnow()
        session.commit()

        changed = run_consensus(session, client.app.state.storage, client.app.state.settings, full=False)
        assert changed["papers"] == 2
        after = _snapshot(session)
        assert after["items"][dropped][0] is None
        assert after["items"][kept][0] == "consistent"
        assert after["items"][quiet][0] == "consistent"
        again = run_consensus(session, client.app.state.storage, client.app.state.settings, full=True)
        assert again["full"] is True
        assert _snapshot(session) == after
    finally:
        session.close()


def test_consensus_help_offers_full():
    try:
        main(["--help"])
    except SystemExit as exc:
        assert exc.code == 0
    else:
        raise AssertionError("help should exit")


def test_full_recompute_of_thirty_thousand_items_is_bounded(client):
    session = client.app.state.Session()
    try:
        now = utcnow()
        papers = []
        items = []
        for index in range(3000):
            paper_id = new_id()
            papers.append(
                Paper(
                    id=paper_id,
                    doi=f"10.9/bench-{index}",
                    title="Bench",
                    authors=[],
                    year=2018,
                    field="medicine",
                    source="pmc_oa",
                    public=True,
                    content_hash="sha256:bench",
                    storage_key="",
                    byte_size=1,
                    created_at=now,
                )
            )
            for position in range(10):
                items.append(
                    Item(
                        id=new_id(),
                        paper_id=paper_id,
                        kind="statistic",
                        position=position,
                        text="The treated group had a mean score of 5.20 (N = 10).",
                        is_hidden_test=False,
                    )
                )
        session.add_all(papers)
        session.flush()
        session.add_all(items)
        session.commit()
        started = time.perf_counter()
        result = run_consensus(session, client.app.state.storage, client.app.state.settings, full=True)
        elapsed = time.perf_counter() - started
        assert result["items"] == 30_000
        assert result["full"] is True
        assert elapsed < 45, f"full recompute of 30000 items took {elapsed:.1f}s"
        follow = run_consensus(session, client.app.state.storage, client.app.state.settings, full=False)
        assert follow["papers"] == 0
        assert follow["items"] == 0
    finally:
        session.close()
