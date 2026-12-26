"""One account may hold several open leases, each on a distinct item."""

from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from publicpapers.config import Settings
from publicpapers.models import Contributor, Lease, Submission
from publicpapers.service import new_id, utcnow
from tests.test_api import MEAN_OK, add_paper, auth, make_user


def _items(client, count: int, prefix: str) -> list[str]:
    ids: list[str] = []
    for index in range(count):
        ids.extend(
            add_paper(
                client,
                doi=f"10.8/{prefix}-{index}",
                field="biology",
                texts=[("statistic", MEAN_OK)],
            )
        )
    return ids


def _assign(client, name: str):
    return client.post("/api/assignments", headers=auth(name), json={})


def _submit(client, name: str, lease_id: str):
    return client.post(
        "/api/submissions",
        headers=auth(name),
        json={
            "lease_id": lease_id,
            "model": "test-model",
            "quote": "mean score of 5.20 (N = 10)",
            "extraction": {"check": "grim", "mean": "5.20", "n": 10},
            "label": "consistent",
        },
    )


def test_default_parallel_lease_cap_is_five():
    assert Settings.model_fields["max_parallel_leases"].default == 5
    assert Settings.model_fields["max_leases_per_item"].default == 3
    assert Settings.model_fields["lease_minutes"].default == 30
    assert Settings.model_fields["clean_pass_weight"].default == 3
    assert Settings.model_fields["flag_weight"].default == 5
    assert Settings.model_fields["min_model_families"].default == 2
    assert Settings.model_fields["active_frontier_size"].default == 25


def test_five_parallel_leases_are_distinct_items(client):
    item_ids = _items(client, 6, "five")
    make_user(client, "five-bot")
    client.put(
        "/api/me/preferences",
        headers=auth("five-bot"),
        json={"fields": ["biology"], "recency": "any"},
    )
    leased = []
    for _ in range(5):
        response = _assign(client, "five-bot")
        assert response.status_code == 200, response.text
        leased.append(response.json())
    item_seen = [row["item"]["id"] for row in leased]
    lease_seen = [row["lease_id"] for row in leased]
    assert len(set(item_seen)) == 5
    assert len(set(lease_seen)) == 5
    assert set(item_seen).issubset(set(item_ids))
    listed = client.get("/api/me/leases", headers=auth("five-bot"))
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["max_parallel_leases"] == 5
    assert {row["lease_id"] for row in body["open_leases"]} == set(lease_seen)
    me = client.get("/api/me", headers=auth("five-bot")).json()
    assert set(me["open_lease_ids"]) == set(lease_seen)


def test_sixth_lease_is_rejected_at_the_cap(client):
    _items(client, 6, "cap")
    make_user(client, "cap-bot")
    client.put(
        "/api/me/preferences",
        headers=auth("cap-bot"),
        json={"fields": ["biology"], "recency": "any"},
    )
    held = []
    for _ in range(5):
        response = _assign(client, "cap-bot")
        assert response.status_code == 200, response.text
        held.append(response.json()["lease_id"])
    blocked = _assign(client, "cap-bot")
    assert blocked.status_code == 429, blocked.text
    body = blocked.json()
    assert body["error"] == "lease_cap"
    assert body["max_parallel_leases"] == 5
    assert set(body["open_lease_ids"]) == set(held)
    assert "5" in body["message"]
    for lease_id in held:
        assert lease_id in body["message"]


def test_submit_or_release_frees_a_slot_for_a_new_item(client):
    item_ids = _items(client, 7, "slot")
    make_user(client, "slot-bot")
    client.put(
        "/api/me/preferences",
        headers=auth("slot-bot"),
        json={"fields": ["biology"], "recency": "any"},
    )
    held = []
    for _ in range(5):
        response = _assign(client, "slot-bot")
        assert response.status_code == 200, response.text
        held.append(response.json())
    submitted = _submit(client, "slot-bot", held[0]["lease_id"])
    assert submitted.status_code == 200, submitted.text
    after_submit = _assign(client, "slot-bot")
    assert after_submit.status_code == 200, after_submit.text
    new_item = after_submit.json()["item"]["id"]
    held_items = {row["item"]["id"] for row in held}
    assert new_item not in held_items
    assert new_item in item_ids
    released = client.post(
        f"/api/assignments/{held[1]['lease_id']}/release",
        headers=auth("slot-bot"),
        json={"reason": "skip"},
    )
    assert released.status_code == 200, released.text
    session = client.app.state.Session()
    try:
        lease = session.get(Lease, held[1]["lease_id"])
        lease.released_at = utcnow() - timedelta(hours=2)
        session.commit()
    finally:
        session.close()
    after_release = _assign(client, "slot-bot")
    assert after_release.status_code == 200, after_release.text
    assert after_release.json()["item"]["id"] not in (held_items - {held[1]["item"]["id"]}) | {new_item}


def test_same_account_cannot_hold_two_open_leases_on_one_item(client):
    item_id = add_paper(
        client,
        doi="10.8/one-item",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "one-bot")
    client.put(
        "/api/me/preferences",
        headers=auth("one-bot"),
        json={"fields": ["biology"], "recency": "any"},
    )
    first = _assign(client, "one-bot")
    assert first.status_code == 200, first.text
    assert first.json()["item"]["id"] == item_id
    second = _assign(client, "one-bot")
    assert second.status_code == 404, second.text
    assert second.json()["error"] == "no_items"
    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "one-bot"))
        open_rows = list(
            session.scalars(
                select(Lease).where(
                    Lease.contributor_id == contributor.id,
                    Lease.item_id == item_id,
                    Lease.submitted_at.is_(None),
                    Lease.released_at.is_(None),
                )
            )
        )
        assert len(open_rows) == 1
        session.add(
            Lease(
                id=new_id(),
                contributor_id=contributor.id,
                item_id=item_id,
                created_at=utcnow(),
                expires_at=utcnow() + timedelta(minutes=30),
            )
        )
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()
    finally:
        session.close()


def test_same_account_cannot_submit_the_same_item_twice(client):
    item_id = add_paper(
        client,
        doi="10.8/twice",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "twice-bot")
    first = _assign(client, "twice-bot")
    assert first.status_code == 200, first.text
    posted = _submit(client, "twice-bot", first.json()["lease_id"])
    assert posted.status_code == 200, posted.text
    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "twice-bot"))
        extra = Lease(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item_id,
            created_at=utcnow(),
            expires_at=utcnow() + timedelta(minutes=30),
        )
        session.add(extra)
        session.commit()
        extra_id = extra.id
    finally:
        session.close()
    again = _submit(client, "twice-bot", extra_id)
    assert again.status_code == 409, again.text
    assert again.json()["error"] == "already_submitted"
    session = client.app.state.Session()
    try:
        live = list(
            session.scalars(
                select(Submission).where(
                    Submission.item_id == item_id,
                    Submission.voided_at.is_(None),
                )
            )
        )
        assert len(live) == 1
    finally:
        session.close()


def test_parallel_submits_of_one_lease_store_one_check(client):
    add_paper(client, doi="10.8/parallel-submit", field="biology", texts=[("statistic", MEAN_OK)])
    make_user(client, "parallel-bot")
    assigned = _assign(client, "parallel-bot")
    assert assigned.status_code == 200, assigned.text
    lease_id = assigned.json()["lease_id"]
    first = _submit(client, "parallel-bot", lease_id)
    second = _submit(client, "parallel-bot", lease_id)
    assert first.status_code == 200, first.text
    assert second.status_code == 409, second.text
    assert second.json()["error"] in {"lease_already_submitted", "already_submitted"}
    session = client.app.state.Session()
    try:
        live = list(session.scalars(select(Submission).where(Submission.voided_at.is_(None))))
        assert len(live) == 1
        assert live[0].lease_id == lease_id
    finally:
        session.close()


def test_reopen_lease_is_handed_once(client):
    from publicpapers.service import reopen_for_resubmission
    from tests.test_retest_00020 import RATIO

    text = "Table 4. OR 2.00 (1.00 to 4.00), p 0.80."
    item_id = add_paper(client, doi="10.8/reopen-once", field="biology", texts=[("table", text)])[0]
    make_user(client, "reopen-bot")
    assigned = _assign(client, "reopen-bot")
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["item"]["id"] == item_id
    posted = client.post(
        "/api/submissions",
        headers=auth("reopen-bot"),
        json={
            "lease_id": assigned.json()["lease_id"],
            "model": "test-model",
            "quote": text,
            "extraction": RATIO,
            "label": "consistent",
        },
    )
    assert posted.status_code == 200, posted.text
    submission_id = posted.json()["submission_id"]
    session = client.app.state.Session()
    try:
        result = reopen_for_resubmission(
            session,
            client.app.state.storage,
            client.app.state.settings,
            submission_id,
            for_original=True,
        )
        session.commit()
        reopen_lease_id = result["lease_id"]
    finally:
        session.close()
    add_paper(client, doi="10.8/reopen-other", field="biology", texts=[("statistic", MEAN_OK)])
    first = _assign(client, "reopen-bot")
    assert first.status_code == 200, first.text
    assert first.json()["lease_id"] == reopen_lease_id
    assert first.json()["item"]["id"] == item_id
    second = _assign(client, "reopen-bot")
    assert second.status_code == 200, second.text
    assert second.json()["lease_id"] != reopen_lease_id
    assert second.json()["item"]["id"] != item_id


def test_second_reopen_succeeds_after_the_reopen_lease_expires(client):
    from publicpapers.service import reopen_for_resubmission
    from tests.test_retest_00020 import RATIO

    text = "Table 4. OR 2.00 (1.00 to 4.00), p 0.80."
    item_id = add_paper(client, doi="10.8/reopen-expired", field="biology", texts=[("table", text)])[0]
    make_user(client, "reopen-expire")
    assigned = _assign(client, "reopen-expire")
    assert assigned.status_code == 200, assigned.text
    posted = client.post(
        "/api/submissions",
        headers=auth("reopen-expire"),
        json={
            "lease_id": assigned.json()["lease_id"],
            "model": "test-model",
            "quote": text,
            "extraction": RATIO,
            "label": "consistent",
        },
    )
    assert posted.status_code == 200, posted.text
    submission_id = posted.json()["submission_id"]
    session = client.app.state.Session()
    try:
        first = reopen_for_resubmission(
            session,
            client.app.state.storage,
            client.app.state.settings,
            submission_id,
            for_original=True,
        )
        session.commit()
        first_lease_id = first["lease_id"]
        lease = session.get(Lease, first_lease_id)
        lease.expires_at = utcnow() - timedelta(minutes=1)
        session.commit()
        second = reopen_for_resubmission(
            session,
            client.app.state.storage,
            client.app.state.settings,
            submission_id,
            for_original=True,
        )
        session.commit()
        assert second["lease_id"]
        assert second["lease_id"] != first_lease_id
        expired = session.get(Lease, first_lease_id)
        assert expired.released_at is not None
        assert expired.release_reason == "expired"
        new_lease_id = second["lease_id"]
    finally:
        session.close()
    handed = _assign(client, "reopen-expire")
    assert handed.status_code == 200, handed.text
    assert handed.json()["lease_id"] == new_lease_id
    assert handed.json()["item"]["id"] == item_id


def test_expired_lease_does_not_block_the_same_item(client):
    item_id = add_paper(
        client,
        doi="10.8/expired-again",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "expire-bot")
    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "expire-bot"))
        session.add(
            Lease(
                id=new_id(),
                contributor_id=contributor.id,
                item_id=item_id,
                created_at=utcnow() - timedelta(hours=2),
                expires_at=utcnow() - timedelta(minutes=1),
            )
        )
        session.commit()
    finally:
        session.close()
    assigned = _assign(client, "expire-bot")
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["item"]["id"] == item_id
