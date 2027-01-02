"""GRIMMER inconclusive is a stored not_applicable result, not a 503 retry."""

from sqlalchemy import select

from publicpapers.labels import GRIMMER_INCONCLUSIVE, NOT_APPLICABLE
from publicpapers.models import Contributor, Item, Submission
from publicpapers.service import recompute_item, submission_skips_consensus, utcnow
from tests.test_api import add_paper, auth, lease_and_submit, make_user

GRIMMER_TEXT = "On the 1-to-5 integer scale the sample had mean 3.00 and SD 1.58 (N = 5)."
GRIMMER_EXTRACTION = {
    "check": "grimmer",
    "mean": "3.00",
    "sd": "1.58",
    "n": 5,
    "sd_kind": "sample",
    "low": 1,
    "high": 5,
}


def test_inconclusive_grimmer_submission_is_accepted(client, monkeypatch):
    monkeypatch.setattr("publicpapers.checks.grimmer._NODE_CAP", 1)
    item_id = add_paper(
        client,
        doi="10.1/grimmer-inconclusive",
        field="biology",
        texts=[("statistic", GRIMMER_TEXT)],
    )[0]
    make_user(client, "grimmer-a")
    response = lease_and_submit(
        client,
        "grimmer-a",
        item_id,
        GRIMMER_EXTRACTION,
        GRIMMER_TEXT,
        label="not_applicable",
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["accepted"] is True
    assert body["outcome"] == NOT_APPLICABLE
    assert body["computed"]["reason"] == GRIMMER_INCONCLUSIVE
    assert body["computed"]["note"] == GRIMMER_INCONCLUSIVE

    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        assert item is not None
        assert item.confirmed_label != "inconsistent"
        assert item.confirmed_label != "statistically_impossible"
        submission = session.scalar(select(Submission).where(Submission.item_id == item_id))
        assert submission is not None
        assert submission.server_label == NOT_APPLICABLE
        assert submission_skips_consensus(submission)
        paper = item.paper_id
        from publicpapers.models import Paper

        stored_paper = session.get(Paper, paper)
        recompute_item(
            session,
            client.app.state.storage,
            item,
            client.app.state.settings,
            utcnow(),
        )
        session.commit()
        session.refresh(item)
        assert item.confirmed_label is None
        assert stored_paper is not None
    finally:
        session.close()


def test_inconclusive_hidden_grimmer_does_not_change_accuracy(client, monkeypatch):
    monkeypatch.setattr("publicpapers.checks.grimmer._NODE_CAP", 1)
    make_user(client, "grimmer-hidden", calibrated=False)
    session = client.app.state.Session()
    try:
        from publicpapers.models import Paper
        from publicpapers.service import new_id

        calibration = session.scalar(select(Paper).where(Paper.source == "calibration"))
        assert calibration is not None
        item = Item(
            id=new_id(),
            paper_id=calibration.id,
            kind="statistic",
            position=91,
            text=GRIMMER_TEXT,
            is_hidden_test=True,
            answer_key=GRIMMER_EXTRACTION,
        )
        session.add(item)
        session.commit()
        item_id = item.id
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "grimmer-hidden"))
        before_total = int(contributor.test_total or 0)
        before_correct = int(contributor.test_correct or 0)
    finally:
        session.close()

    response = lease_and_submit(
        client,
        "grimmer-hidden",
        item_id,
        GRIMMER_EXTRACTION,
        GRIMMER_TEXT,
        label="not_applicable",
    )
    assert response.status_code == 200, response.text
    assert response.json()["outcome"] == NOT_APPLICABLE

    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "grimmer-hidden"))
        assert int(contributor.test_total or 0) == before_total
        assert int(contributor.test_correct or 0) == before_correct
    finally:
        session.close()
