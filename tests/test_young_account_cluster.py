from datetime import timedelta

from sqlalchemy import select

from publicpapers.identity import account_created_at
from publicpapers.models import ClusterFlag, Contributor, Item, Submission
from publicpapers.scoring import (
    Person,
    Touch,
    cap_young_account_weights,
    touch_weight,
    young_account_ids,
)
from publicpapers.service import as_utc, utcnow
from tests.test_api import (
    MEAN_OK,
    add_paper,
    admin_auth,
    auth,
    confirm_model,
    lease_and_submit,
    make_user,
    young_created,
)


def _item_touches(client, item_id: str) -> list[Touch]:
    settings = client.app.state.settings
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        submissions = list(
            session.scalars(
                select(Submission).where(
                    Submission.item_id == item_id,
                    Submission.voided_at.is_(None),
                )
            )
        )
        contributors = {
            row.id: row
            for row in session.scalars(
                select(Contributor).where(
                    Contributor.id.in_({row.contributor_id for row in submissions} or {""})
                )
            )
        }
        flags = list(session.scalars(select(ClusterFlag).where(ClusterFlag.paper_id == item.paper_id)))
        zeroed: set[str] = set()
        for flag in flags:
            if flag.reason == "new_account_cluster" and flag.reviewed_abuse:
                zeroed.update(flag.contributor_ids or [])
        now = utcnow()
        latest: dict[str, Submission] = {}
        for submission in submissions:
            previous = latest.get(submission.contributor_id)
            if previous is None or submission.created_at >= previous.created_at:
                latest[submission.contributor_id] = submission
        touches: list[Touch] = []
        people: list[Person] = []
        for submission in latest.values():
            contributor = contributors[submission.contributor_id]
            weight = touch_weight(
                github_created_at=account_created_at(contributor),
                now=now,
                test_correct=contributor.test_correct,
                test_total=contributor.test_total,
                clustered=contributor.id in zeroed,
            )
            touches.append(
                Touch(
                    contributor_id=contributor.id,
                    fingerprint="a",
                    label="consistent",
                    weight=weight,
                    quote="q",
                    evidence={},
                    created_at=as_utc(submission.created_at),
                )
            )
            people.append(
                Person(
                    contributor.id,
                    account_created_at(contributor),
                    as_utc(contributor.created_at),
                )
            )
        young_ids = young_account_ids(
            people,
            now=now,
            new_account_age=timedelta(days=settings.new_account_days),
        )
        return cap_young_account_weights(
            touches,
            young_ids,
            settings.young_account_item_weight_cap,
        ), young_ids
    finally:
        session.close()


def test_five_young_accounts_on_one_item_are_capped_at_2_combined(client):
    item_id = add_paper(client, doi="10.2/young-cap", field="biology", texts=[("statistic", MEAN_OK)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    created = young_created()
    for index in range(5):
        name = f"young-cap-{index}"
        make_user(client, name, created=created, calibrated=True)
        response = lease_and_submit(
            client, name, item_id, extraction, MEAN_OK, model=confirm_model(index)
        )
        assert response.status_code == 200, response.text
    touches, young_ids = _item_touches(client, item_id)
    young_weight = sum(touch.weight for touch in touches if touch.contributor_id in young_ids)
    assert len(young_ids) == 5
    assert young_weight <= 2.0 + 1e-12
    client.app.state.settings.young_account_item_weight_cap = 0.4
    capped, young_ids = _item_touches(client, item_id)
    capped_weight = sum(touch.weight for touch in capped if touch.contributor_id in young_ids)
    assert abs(capped_weight - 0.4) < 1e-12
    assert all(touch.weight > 0 for touch in capped)


def test_cluster_creates_an_admin_alert(client):
    item_id = add_paper(client, doi="10.2/cluster-alert", field="biology", texts=[("statistic", MEAN_OK)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    created = young_created()
    for index in range(4):
        name = f"cluster-alert-{index}"
        make_user(client, name, created=created, calibrated=True)
        assert lease_and_submit(client, name, item_id, extraction, MEAN_OK).status_code == 200
    denied = client.get("/api/admin/clusters", headers=auth("cluster-alert-0", created))
    assert denied.status_code == 403
    make_user(client, "site-admin")
    listed = client.get("/api/admin/clusters", headers=admin_auth())
    assert listed.status_code == 200, listed.text
    alerts = listed.json()["alerts"]
    young = [row for row in alerts if row["reason"] == "new_account_cluster"]
    assert young
    assert young[0]["reviewed_abuse"] is False
    assert len(young[0]["contributor_ids"]) == 4
    session = client.app.state.Session()
    try:
        flags = list(session.scalars(select(ClusterFlag).where(ClusterFlag.reason == "new_account_cluster")))
        assert flags
        assert flags[0].reviewed_abuse is False
    finally:
        session.close()


def test_reviewed_abuse_zeroes_cluster_work(client):
    item_id = add_paper(client, doi="10.2/reviewed-abuse", field="biology", texts=[("statistic", MEAN_OK)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    created = young_created()
    for index in range(4):
        name = f"abuse-{index}"
        make_user(client, name, created=created, calibrated=True)
        response = lease_and_submit(
            client, name, item_id, extraction, MEAN_OK, model=confirm_model(index)
        )
        assert response.status_code == 200, response.text
    touches, young_ids = _item_touches(client, item_id)
    assert sum(touch.weight for touch in touches if touch.contributor_id in young_ids) > 0
    make_user(client, "site-admin")
    listed = client.get("/api/admin/clusters", headers=admin_auth()).json()["alerts"]
    flag_id = next(row["id"] for row in listed if row["reason"] == "new_account_cluster")
    marked = client.post(
        f"/api/admin/clusters/{flag_id}",
        headers=admin_auth(),
        json={"reviewed_abuse": True},
    )
    assert marked.status_code == 200, marked.text
    assert marked.json()["reviewed_abuse"] is True
    touches, young_ids = _item_touches(client, item_id)
    assert young_ids
    assert all(touch.weight == 0.0 for touch in touches if touch.contributor_id in young_ids)
    assert client.get("/api/papers", params={"doi": "10.2/reviewed-abuse"}).json()["status"] == "unconfirmed"


def test_non_young_accounts_are_unaffected_by_the_young_cap(client):
    item_id = add_paper(client, doi="10.2/veteran-cap", field="biology", texts=[("statistic", MEAN_OK)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    created = young_created()
    for index in range(5):
        name = f"young-mix-{index}"
        make_user(client, name, created=created, calibrated=True)
        assert lease_and_submit(
            client, name, item_id, extraction, MEAN_OK, model=confirm_model(index)
        ).status_code == 200
    for index in range(3):
        name = f"veteran-mix-{index}"
        make_user(client, name, calibrated=True)
        assert lease_and_submit(
            client, name, item_id, extraction, MEAN_OK, model=confirm_model(index)
        ).status_code == 200
    client.app.state.settings.young_account_item_weight_cap = 0.4
    touches, young_ids = _item_touches(client, item_id)
    veteran_weights = [touch.weight for touch in touches if touch.contributor_id not in young_ids]
    young_weight = sum(touch.weight for touch in touches if touch.contributor_id in young_ids)
    assert veteran_weights == [1.0, 1.0, 1.0]
    assert abs(young_weight - 0.4) < 1e-12
