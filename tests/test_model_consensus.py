"""Confirmation needs two distinct model families in the winning extraction."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from publicpapers.labels import CONSISTENT, STATISTICALLY_IMPOSSIBLE
from publicpapers.models import Item, Submission
from publicpapers.scoring import Touch, decide
from publicpapers.service import demote_confirmed_below_threshold, utcnow
from tests.test_api import MEAN_BAD, MEAN_OK, add_paper, auth, lease_and_submit, make_user, young_created

NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)


def _touch(i, *, family, label=CONSISTENT, weight=1.0, fingerprint="a"):
    return Touch(
        contributor_id=f"c{i}",
        fingerprint=fingerprint,
        label=label,
        weight=weight,
        quote="q",
        evidence={"check": "grim"},
        created_at=NOW + timedelta(minutes=i),
        model_family=family,
    )


def test_same_claude_family_does_not_confirm_even_when_weight_clears():
    clean = [
        _touch(0, family="claude-sonnet-4"),
        _touch(1, family="claude-opus-4"),
        _touch(2, family="claude-3-5-haiku"),
    ]
    assert decide(clean, clean_weight=3, flag_weight=4) is None
    flags = [
        _touch(i, family=family, label=STATISTICALLY_IMPOSSIBLE, fingerprint="flag")
        for i, family in enumerate(
            (
                "claude-sonnet-4",
                "claude-opus-4",
                "claude-3-5-haiku",
                "claude-sonnet-4",
                "claude-opus-4",
            )
        )
    ]
    assert decide(flags, clean_weight=3, flag_weight=4) is None


def test_two_distinct_families_confirm_when_weight_clears():
    clean = [
        _touch(0, family="claude-sonnet-4"),
        _touch(1, family="claude-opus-4"),
        _touch(2, family="gpt-5"),
    ]
    decision = decide(clean, clean_weight=3, flag_weight=4)
    assert decision is not None
    assert decision.label == CONSISTENT
    grok = [
        _touch(0, family="claude-sonnet-4"),
        _touch(1, family="grok-3"),
        _touch(2, family="claude-3-5-haiku"),
    ]
    assert decide(grok, clean_weight=3, flag_weight=4) is not None
    flags = [
        _touch(0, family="claude-sonnet-4", label=STATISTICALLY_IMPOSSIBLE, fingerprint="flag"),
        _touch(1, family="claude-opus-4", label=STATISTICALLY_IMPOSSIBLE, fingerprint="flag"),
        _touch(2, family="claude-3-5-haiku", label=STATISTICALLY_IMPOSSIBLE, fingerprint="flag"),
        _touch(3, family="claude-sonnet-4", label=STATISTICALLY_IMPOSSIBLE, fingerprint="flag"),
        _touch(4, family="gpt-5", label=STATISTICALLY_IMPOSSIBLE, fingerprint="flag"),
    ]
    flagged = decide(flags, clean_weight=3, flag_weight=4)
    assert flagged is not None
    assert flagged.label == STATISTICALLY_IMPOSSIBLE


def test_unspecified_models_do_not_count_as_a_family():
    for missing in ("", "unknown", "unspecified", "n/a", "none", "null"):
        touches = [
            _touch(0, family="claude-sonnet-4"),
            _touch(1, family="claude-opus-4"),
            _touch(2, family=missing),
        ]
        assert decide(touches, clean_weight=3, flag_weight=4) is None, missing
    omitted = [
        _touch(0, family="claude-sonnet-4"),
        _touch(1, family="claude-opus-4"),
        Touch(
            contributor_id="c2",
            fingerprint="a",
            label=CONSISTENT,
            weight=1.0,
            quote="q",
            evidence={"check": "grim"},
            created_at=NOW + timedelta(minutes=2),
        ),
    ]
    assert decide(omitted, clean_weight=3, flag_weight=4) is None


def test_other_is_one_family_bucket():
    same_other = [
        _touch(0, family="other"),
        _touch(1, family="other"),
        _touch(2, family="other"),
    ]
    assert decide(same_other, clean_weight=3, flag_weight=4) is None
    mixed = [
        _touch(0, family="claude-sonnet-4"),
        _touch(1, family="claude-opus-4"),
        _touch(2, family="other"),
    ]
    assert decide(mixed, clean_weight=3, flag_weight=4) is not None


def test_zero_weight_touch_cannot_supply_the_second_family():
    touches = [
        _touch(0, family="claude-sonnet-4"),
        _touch(1, family="claude-opus-4"),
        _touch(2, family="claude-3-5-haiku"),
        _touch(3, family="gpt-5", weight=0.0),
    ]
    assert decide(touches, clean_weight=3, flag_weight=4) is None


def test_dissenting_extraction_cannot_supply_the_second_family():
    touches = [
        _touch(0, family="claude-sonnet-4", fingerprint="win"),
        _touch(1, family="claude-opus-4", fingerprint="win"),
        _touch(2, family="claude-3-5-haiku", fingerprint="win"),
        _touch(3, family="gpt-5", fingerprint="other", weight=1.0),
    ]
    assert decide(touches, clean_weight=3, flag_weight=4) is None


def _confirm_same_family(client, item_id, extraction, quote, *, count, label="consistent", prefix="same"):
    for index in range(count):
        name = f"{prefix}-{index}"
        make_user(client, name)
        response = lease_and_submit(
            client,
            name,
            item_id,
            extraction,
            quote,
            label=label,
            model="claude-sonnet-4" if index % 2 == 0 else "claude-opus-4",
        )
        assert response.status_code == 200, response.text


def test_same_family_accounts_leave_the_item_unconfirmed(client):
    client.app.state.settings.clean_pass_weight = 3
    client.app.state.settings.flag_weight = 4
    clean_id = add_paper(client, doi="10.2/family-clean", field="biology", texts=[("statistic", MEAN_OK)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    _confirm_same_family(client, clean_id, extraction, MEAN_OK, count=3, prefix="family-clean")
    assert client.get("/api/papers", params={"doi": "10.2/family-clean"}).json()["status"] == "unconfirmed"

    flag_id = add_paper(client, doi="10.2/family-flag", field="biology", texts=[("statistic", MEAN_BAD)])[0]
    flag_extraction = {"check": "grim", "mean": "5.23", "n": 10}
    _confirm_same_family(
        client,
        flag_id,
        flag_extraction,
        MEAN_BAD,
        count=4,
        label="statistically_impossible",
        prefix="family-flag",
    )
    assert client.get("/api/papers", params={"doi": "10.2/family-flag"}).json()["status"] == "unconfirmed"


def test_two_families_confirm_through_the_api(client):
    client.app.state.settings.clean_pass_weight = 3
    item_id = add_paper(client, doi="10.2/family-two", field="biology", texts=[("statistic", MEAN_OK)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    models = ("claude-sonnet-4", "claude-opus-4", "gpt-5")
    for index, model in enumerate(models):
        name = f"family-two-{index}"
        make_user(client, name)
        response = lease_and_submit(client, name, item_id, extraction, MEAN_OK, model=model)
        assert response.status_code == 200, response.text
    body = client.get("/api/papers", params={"doi": "10.2/family-two"}).json()
    assert body["status"] == "confirmed"
    assert body["findings"][0]["label"] == "consistent"


def test_unspecified_api_models_do_not_confirm(client):
    client.app.state.settings.clean_pass_weight = 3
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    for missing in ("unknown", "n/a"):
        doi = f"10.2/family-missing-{missing.replace('/', '-')}"
        item_id = add_paper(client, doi=doi, field="biology", texts=[("statistic", MEAN_OK)])[0]
        models = ("claude-sonnet-4", "claude-opus-4", missing)
        for index, model in enumerate(models):
            name = f"missing-{missing.replace('/', '-')}-{index}"
            make_user(client, name)
            response = lease_and_submit(client, name, item_id, extraction, MEAN_OK, model=model)
            assert response.status_code == 200, response.text
        assert client.get("/api/papers", params={"doi": doi}).json()["status"] == "unconfirmed"


def test_reviewed_abuse_account_cannot_supply_the_second_family(client):
    from publicpapers.models import ClusterFlag
    from tests.test_api import admin_auth

    client.app.state.settings.clean_pass_weight = 3
    item_id = add_paper(client, doi="10.2/family-cluster", field="biology", texts=[("statistic", MEAN_OK)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    _confirm_same_family(client, item_id, extraction, MEAN_OK, count=3, prefix="family-vet")
    created = young_created()
    for index in range(4):
        name = f"family-sock-{index}"
        make_user(client, name, created=created, calibrated=True)
        model = "gpt-5" if index == 0 else "claude-sonnet-4"
        response = lease_and_submit(client, name, item_id, extraction, MEAN_OK, model=model)
        assert response.status_code == 200, response.text
    assert client.get("/api/papers", params={"doi": "10.2/family-cluster"}).json()["status"] == "confirmed"
    make_user(client, "site-admin")
    session = client.app.state.Session()
    try:
        flag = session.scalar(select(ClusterFlag).where(ClusterFlag.reason == "new_account_cluster"))
        flag_id = flag.id
    finally:
        session.close()
    marked = client.post(
        f"/api/admin/clusters/{flag_id}",
        headers=admin_auth(),
        json={"reviewed_abuse": True},
    )
    assert marked.status_code == 200, marked.text
    assert client.get("/api/papers", params={"doi": "10.2/family-cluster"}).json()["status"] == "unconfirmed"


def test_dissenting_api_extraction_does_not_supply_the_second_family(client):
    client.app.state.settings.clean_pass_weight = 3
    item_id = add_paper(client, doi="10.2/family-dissent", field="biology", texts=[("statistic", MEAN_OK)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    _confirm_same_family(client, item_id, extraction, MEAN_OK, count=3, prefix="family-win")
    make_user(client, "family-dissent")
    dissent = {"check": "not_applicable", "reason": "The sentence is a methods note."}
    response = lease_and_submit(
        client,
        "family-dissent",
        item_id,
        dissent,
        MEAN_OK,
        label="not_applicable",
        model="gpt-5",
    )
    assert response.status_code == 200, response.text
    assert client.get("/api/papers", params={"doi": "10.2/family-dissent"}).json()["status"] == "unconfirmed"


def test_weight_ready_single_family_item_stays_assignable(client):
    client.app.state.settings.clean_pass_weight = 3
    client.app.state.settings.corpus_open_rate = 0
    item_id = add_paper(client, doi="10.2/family-draw", field="biology", texts=[("statistic", MEAN_OK)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    _confirm_same_family(client, item_id, extraction, MEAN_OK, count=3, prefix="family-draw")
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        assert item.confirmed_at is None
    finally:
        session.close()
    make_user(client, "family-next")
    assigned = client.post("/api/assignments", headers=auth("family-next"), json={})
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["item"]["id"] == item_id
    response = client.post(
        "/api/submissions",
        headers=auth("family-next"),
        json={
            "lease_id": assigned.json()["lease_id"],
            "model": "gpt-5",
            "quote": MEAN_OK,
            "extraction": extraction,
            "label": "consistent",
        },
    )
    assert response.status_code == 200, response.text
    assert client.get("/api/papers", params={"doi": "10.2/family-draw"}).json()["status"] == "confirmed"


def test_demote_unconfirms_a_single_family_result(client):
    client.app.state.settings.clean_pass_weight = 3
    item_id = add_paper(client, doi="10.2/family-demote", field="biology", texts=[("statistic", MEAN_OK)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    _confirm_same_family(client, item_id, extraction, MEAN_OK, count=3, prefix="family-demote")
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        assert item.confirmed_at is None
        item.confirmed_at = utcnow()
        item.confirmed_label = "consistent"
        item.confirmed_fingerprint = session.scalar(
            select(Submission.fingerprint).where(Submission.item_id == item_id)
        )
        item.confirmed_quote = MEAN_OK
        item.confirmed_evidence = {"check": "grim"}
        item.supporter_count = 3
        session.commit()
        demoted = demote_confirmed_below_threshold(
            session, client.app.state.storage, client.app.state.settings
        )
        session.commit()
        assert demoted["clean"] == 1
        item = session.get(Item, item_id)
        assert item.confirmed_at is None
        assert item.confirmed_label is None
    finally:
        session.close()
    assert client.get("/api/papers", params={"doi": "10.2/family-demote"}).json()["status"] == "unconfirmed"


def test_how_and_join_state_the_model_family_rule(client):
    how = client.get("/how-it-works").text
    assert "distinct model families" in how
    assert "Claude and ChatGPT" in how
    join = client.get("/join.txt").text
    assert "distinct model families" in join
    assert "unspecified model" in join.casefold()
