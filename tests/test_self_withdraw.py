"""Contributor self-withdraw of a mistaken submission."""

from datetime import timedelta
from pathlib import Path

from sqlalchemy import func, select

from publicpapers.config import Settings
from publicpapers.models import Contributor, Item, Paper, SiteReport, Submission
from publicpapers.service import (
    WITHDRAW_VOID_PREFIX,
    new_id,
    restore_voided_submissions,
    utcnow,
    void_submission,
)
from publicpapers.withdraw_replay import replay_withdrawals
from tests.test_api import MEAN_OK, add_paper, auth, confirm_model, lease_and_submit, make_user
from tests.test_grimmer_hidden_rescore import GRIM_KEY, GRIM_TEXT, _plant_hidden

REASON = "The extraction grouped rows from different variables."


def _enable(client, **overrides):
    settings = client.app.state.settings
    settings.self_withdraw = True
    for key, value in overrides.items():
        setattr(settings, key, value)
    return settings


def _withdraw(client, name: str, submission_id: str, reason: str = REASON):
    return client.post(
        f"/api/submissions/{submission_id}/withdraw",
        headers=auth(name),
        json={"reason": reason},
    )


def test_defaults_keep_self_withdraw_off():
    settings = Settings()
    assert settings.self_withdraw is False
    assert settings.self_withdraw_hours == 48
    assert settings.self_withdraw_limit == 20


def test_flag_off_withdraw_matches_a_missing_route(client):
    item_id = add_paper(client, doi="10.1/withdraw-off", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "withdraw-off")
    posted = lease_and_submit(
        client,
        "withdraw-off",
        item_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        MEAN_OK,
    )
    assert posted.status_code == 200, posted.text
    submission_id = posted.json()["submission_id"]
    missing = client.post("/api/no-such-withdraw-route", headers=auth("withdraw-off"), json={})
    withdrawn = _withdraw(client, "withdraw-off", submission_id)
    anonymous = client.post(
        f"/api/submissions/{submission_id}/withdraw",
        json={"reason": REASON},
    )
    assert withdrawn.status_code == 404
    assert anonymous.status_code == 404
    assert withdrawn.json() == missing.json()
    assert anonymous.json() == missing.json()
    session = client.app.state.Session()
    try:
        row = session.get(Submission, submission_id)
        assert row is not None
        assert row.voided_at is None
        assert row.void_reason is None
    finally:
        session.close()
    amended = client.post(
        f"/api/submissions/{submission_id}/label",
        headers=auth("withdraw-off"),
        json={"label": "inconsistent"},
    )
    assert amended.status_code == 200, amended.text
    join = client.get("/join.txt").text
    stored = Path("join.txt").read_text(encoding="utf-8")
    assert "Contributor withdrawal is off on this server unless it is enabled." in join
    assert "Contributor withdrawal is off on this server unless it is enabled." in stored
    assert "A label amendment does not change the server outcome of a recomputed item." in join
    assert "prize" not in join.casefold()


def test_owner_can_withdraw_and_the_row_stays(client):
    _enable(client)
    item_id = add_paper(client, doi="10.1/withdraw-on", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "withdraw-owner")
    posted = lease_and_submit(
        client,
        "withdraw-owner",
        item_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        MEAN_OK,
    )
    assert posted.status_code == 200, posted.text
    submission_id = posted.json()["submission_id"]
    withdrawn = _withdraw(client, "withdraw-owner", submission_id)
    assert withdrawn.status_code == 200, withdrawn.text
    body = withdrawn.json()
    assert body["voided"] is True
    assert body["withdrawn"] is True
    assert body["void_reason"].startswith(WITHDRAW_VOID_PREFIX)
    session = client.app.state.Session()
    try:
        row = session.get(Submission, submission_id)
        assert row is not None
        assert row.voided_at is not None
        assert row.void_reason == f"{WITHDRAW_VOID_PREFIX} {REASON}"
        live = session.scalar(
            select(func.count())
            .select_from(Submission)
            .where(Submission.item_id == item_id, Submission.voided_at.is_(None))
        )
        assert live == 0
        restored = restore_voided_submissions(
            session,
            client.app.state.storage,
            client.app.state.settings,
            only_id=submission_id,
        )
        assert restored == 0
        session.refresh(row)
        assert row.voided_at is not None
    finally:
        session.close()
    join = client.get("/join.txt").text
    assert "POST http://localhost:8000/api/submissions/<submission_id>/withdraw" in join
    assert "48 hours" in join
    assert "20 submissions" in join


def test_withdraw_requires_owner_reason_and_window(client):
    _enable(client)
    item_id = add_paper(client, doi="10.1/withdraw-rules", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "withdraw-a")
    make_user(client, "withdraw-b")
    posted = lease_and_submit(
        client,
        "withdraw-a",
        item_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        MEAN_OK,
    )
    submission_id = posted.json()["submission_id"]
    other = _withdraw(client, "withdraw-b", submission_id)
    assert other.status_code == 404
    short = _withdraw(client, "withdraw-a", submission_id, reason="too short")
    assert short.status_code == 422
    assert short.json()["error"] == "bad_reason"
    session = client.app.state.Session()
    try:
        row = session.get(Submission, submission_id)
        row.created_at = utcnow() - timedelta(hours=49)
        session.commit()
    finally:
        session.close()
    expired = _withdraw(client, "withdraw-a", submission_id)
    assert expired.status_code == 409
    assert expired.json()["error"] == "cannot_withdraw"
    assert expired.json()["message"] == "This submission cannot be withdrawn."


def test_hidden_test_withdraw_uses_the_generic_error(client):
    _enable(client)
    make_user(client, "withdraw-hidden")
    session = client.app.state.Session()
    try:
        item = _plant_hidden(session, text=GRIM_TEXT, answer_key=GRIM_KEY)
        item_id = item.id
    finally:
        session.close()
    posted = lease_and_submit(client, "withdraw-hidden", item_id, GRIM_KEY, GRIM_TEXT)
    assert posted.status_code == 200, posted.text
    hidden = _withdraw(client, "withdraw-hidden", posted.json()["submission_id"])
    item_id = add_paper(client, doi="10.1/withdraw-expired", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "withdraw-expired")
    ordinary = lease_and_submit(
        client,
        "withdraw-expired",
        item_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        MEAN_OK,
    )
    session = client.app.state.Session()
    try:
        row = session.get(Submission, ordinary.json()["submission_id"])
        row.created_at = utcnow() - timedelta(hours=49)
        session.commit()
    finally:
        session.close()
    expired = _withdraw(client, "withdraw-expired", ordinary.json()["submission_id"])
    assert hidden.status_code == expired.status_code == 409
    assert hidden.json() == expired.json()
    assert "hidden" not in hidden.text.casefold()
    assert "test" not in hidden.json()["message"].casefold()


def test_withdraw_limit_is_rolling_twenty_four_hours(client):
    _enable(client, self_withdraw_limit=1)
    first_item = add_paper(client, doi="10.1/withdraw-limit-a", field="biology", texts=[("statistic", MEAN_OK)])[0]
    second_item = add_paper(client, doi="10.1/withdraw-limit-b", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "withdraw-limit")
    first = lease_and_submit(
        client, "withdraw-limit", first_item, {"check": "grim", "mean": "5.20", "n": 10}, MEAN_OK
    )
    second = lease_and_submit(
        client, "withdraw-limit", second_item, {"check": "grim", "mean": "5.20", "n": 10}, MEAN_OK
    )
    assert _withdraw(client, "withdraw-limit", first.json()["submission_id"]).status_code == 200
    blocked = _withdraw(client, "withdraw-limit", second.json()["submission_id"])
    assert blocked.status_code == 429
    assert blocked.json()["error"] == "withdraw_limit"


def test_withdraw_can_drop_confirmation_and_allow_resubmit(client):
    _enable(client)
    client.app.state.settings.clean_pass_weight = 3
    client.app.state.settings.flag_weight = 4
    item_id = add_paper(client, doi="10.1/withdraw-confirm", field="biology", texts=[("statistic", MEAN_OK)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    submission_ids = []
    for index in range(3):
        name = f"withdraw-confirm-{index}"
        make_user(client, name)
        posted = lease_and_submit(client, name, item_id, extraction, MEAN_OK, model=confirm_model(index))
        assert posted.status_code == 200, posted.text
        submission_ids.append(posted.json()["submission_id"])
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        assert item.confirmed_at is not None
        paper = session.get(Paper, item.paper_id)
        assert paper.confirmed_at is not None
    finally:
        session.close()
    withdrawn = _withdraw(client, "withdraw-confirm-0", submission_ids[0])
    assert withdrawn.status_code == 200, withdrawn.text
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        assert item.confirmed_at is None
        row = session.get(Submission, submission_ids[0])
        assert row.voided_at is not None
        assert row.in_confirmed_result is False
    finally:
        session.close()
    again = lease_and_submit(
        client,
        "withdraw-confirm-0",
        item_id,
        extraction,
        MEAN_OK,
        model=confirm_model(0),
    )
    assert again.status_code == 200, again.text
    assert again.json()["submission_id"] != submission_ids[0]


def test_operator_void_still_works_when_withdraw_is_off(client):
    item_id = add_paper(client, doi="10.1/withdraw-admin", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "withdraw-admin")
    posted = lease_and_submit(
        client,
        "withdraw-admin",
        item_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        MEAN_OK,
    )
    session = client.app.state.Session()
    try:
        full = void_submission(
            session,
            client.app.state.storage,
            client.app.state.settings,
            posted.json()["submission_id"],
            "operator kept the audit row",
        )
        session.commit()
        row = session.get(Submission, full)
        assert row.void_reason.startswith("admin:")
    finally:
        session.close()


def test_withdraw_replay_is_read_only_and_counts_changes(client):
    client.app.state.settings.clean_pass_weight = 3
    client.app.state.settings.flag_weight = 4
    item_id = add_paper(client, doi="10.1/withdraw-replay", field="biology", texts=[("statistic", MEAN_OK)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    ids = []
    for index in range(3):
        name = f"replay-{index}"
        make_user(client, name)
        posted = lease_and_submit(client, name, item_id, extraction, MEAN_OK, model=confirm_model(index))
        ids.append(posted.json()["submission_id"])
    session = client.app.state.Session()
    try:
        void_submission(
            session,
            client.app.state.storage,
            client.app.state.settings,
            ids[0],
            "replay operator void",
        )
        session.commit()
        item = session.get(Item, item_id)
        assert item.confirmed_at is None
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "replay-1"))
        session.add(
            SiteReport(
                id=new_id(),
                created_at=utcnow(),
                reporter_id=contributor.id,
                kind="other",
                paper_id=item.paper_id,
                item_id=item_id,
                url=None,
                message=f"Please withdraw my mistaken submission {ids[1]}.",
                status="open",
                resolved_at=None,
            )
        )
        session.commit()
        before = session.scalar(select(func.count()).select_from(Submission))
        result = replay_withdrawals(
            session,
            client.app.state.storage,
            client.app.state.settings,
            batch_size=1,
        )
        session.rollback()
        after = session.scalar(select(func.count()).select_from(Submission))
        assert after == before
        row = session.get(Submission, ids[0])
        assert row.voided_at is not None
        assert result["operator_voids"]["items"] >= 1
        assert result["operator_voids"]["confirmations_changed"] >= 1
        assert result["reported_withdrawals"]["submissions"] >= 1
    finally:
        session.close()


def test_enabled_join_documents_withdraw(client):
    _enable(client)
    join = client.get("/join.txt").text
    assert "POST http://localhost:8000/api/submissions/<submission_id>/withdraw" in join
    assert "items" in join
