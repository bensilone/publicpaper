from datetime import timedelta

import pytest
from sqlalchemy import inspect, select, text

from publicpapers import __main__ as entrypoint
from publicpapers import service
from publicpapers.db import init_db
from publicpapers.jobs import consensus
from publicpapers.models import Contributor, ContributorQuality, Item, JobWatermark
from publicpapers.quality import AGREEMENT_STATS_VERSION, agreement_is_current
from publicpapers.scoring import hidden_test_factor
from publicpapers.service import utcnow
from publicpapers.suggestions import metadata_vote_weight
from tests.test_api import MEAN_OK, add_paper, auth, confirm_model, lease_and_submit, make_user


def person(session, name):
    return session.scalar(select(Contributor).where(Contributor.github_login == name))


def paper(client, suffix):
    return add_paper(client, doi=f"10.9/agreement-guard-{suffix}", field="biology", texts=[("statistic", MEAN_OK)])[0]


def vote(client, name, item_id, index=0, agreement=True):
    extraction = {"check": "grim", "mean": "5.20" if agreement else "5.40", "n": 10}
    response = lease_and_submit(client, name, item_id, extraction, MEAN_OK, model=confirm_model(index))
    assert response.status_code == 200, response.text


def set_stale(session, contributor_id):
    now = utcnow()
    row = session.get(ContributorQuality, contributor_id)
    if row is None:
        row = ContributorQuality(
            contributor_id=contributor_id,
            skip_count=0,
            lease_count=0,
            not_applicable_count=0,
            submission_count=0,
            updated_at=now,
        )
        session.add(row)
    row.consensus_items = 100
    row.consensus_agreed = 10
    row.consensus_agreement_rate = 0.1
    row.agreement_version = None
    row.agreement_version_at = None
    row.updated_at = now
    session.flush()
    return row


def test_consensus_refreshes_agreement_before_recompute_and_demotion(client, monkeypatch):
    item_id = paper(client, "order")
    for index, name in enumerate(("order-a", "order-b")):
        make_user(client, name)
        vote(client, name, item_id, index)

    with client.app.state.Session() as session:
        ids = list(session.scalars(select(Contributor.id).order_by(Contributor.id)))
        for contributor_id in ids:
            set_stale(session, contributor_id)
        # A saved cursor from an earlier run must not skip older statistics.
        session.add(JobWatermark(name="cons_quality", completed_at=utcnow(), cursor=ids[-1]))
        session.commit()

        events = []
        original_decision = service._decision_for_submissions

        def assert_current():
            rows = list(session.scalars(select(ContributorQuality).where(ContributorQuality.contributor_id.in_(ids))))
            assert len(rows) == len(ids)
            assert all(agreement_is_current(row) for row in rows)
            assert all(row.consensus_agreement_rate != 0.1 for row in rows)

        def decision(*args, **kwargs):
            assert_current()
            events.append("decision")
            return original_decision(*args, **kwargs)

        original_demote = consensus._run_demote

        def demote(*args, **kwargs):
            assert_current()
            events.append("demote")
            return original_demote(*args, **kwargs)

        monkeypatch.setattr(service, "_decision_for_submissions", decision)
        monkeypatch.setattr(consensus, "_run_demote", demote)
        result = consensus.run_consensus(session, client.app.state.storage, client.app.state.settings, full=True)
        assert result["recompute_finished"]
        assert events[0] == "decision"
        assert "demote" in events


@pytest.mark.parametrize("state", ["missing", "legacy", "unknown_version", "rewritten_by_old_revision", "current"])
@pytest.mark.parametrize("tests", [(0, 0), (3, 4)])
def test_submission_and_consensus_ignore_missing_or_old_agreement(client, monkeypatch, state, tests):
    item_id = paper(client, "guard")
    names = ["guard-a", "guard-b"]
    for index, name in enumerate(names):
        make_user(client, name)

    settings = client.app.state.settings
    settings.agreement_weighting = False

    # Create an initial vote, then inspect both a submission and stored consensus scoring.
    vote(client, names[0], item_id, 0)

    with client.app.state.Session() as session:
        for name in names:
            contributor = person(session, name)
            contributor.test_correct, contributor.test_total = tests
            row = set_stale(session, contributor.id)
            if state == "missing":
                session.delete(row)
            elif state == "unknown_version":
                row.agreement_version = 99
                row.agreement_version_at = row.updated_at
            elif state in {"current", "rewritten_by_old_revision"}:
                row.agreement_version = AGREEMENT_STATS_VERSION
                row.agreement_version_at = row.updated_at
                if state == "rewritten_by_old_revision":
                    row.updated_at = row.updated_at + timedelta(seconds=1)
        session.commit()
        ids = {name: person(session, name).id for name in names}

    captured = []
    actual_weight = service.touch_weight

    def weight(**kwargs):
        value = actual_weight(**kwargs)
        captured.append((value, dict(kwargs)))
        return value

    monkeypatch.setattr(service, "touch_weight", weight)

    # Submit through the API so the synchronous submission path uses the guard.
    with client.app.state.Session() as session:
        lease_id = None
        from publicpapers.models import Lease

        lease = Lease(
            id=service.new_id(),
            contributor_id=ids["guard-b"],
            item_id=item_id,
            created_at=utcnow(),
            expires_at=utcnow() + timedelta(minutes=10),
        )
        session.add(lease)
        session.commit()
        lease_id = lease.id

    response = client.post(
        "/api/submissions",
        headers=auth("guard-b"),
        json={
            "lease_id": lease_id,
            "model": confirm_model(1),
            "quote": MEAN_OK,
            "extraction": {"check": "grim", "mean": "5.20", "n": 10},
            "label": "consistent",
        },
    )
    assert response.status_code == 200, response.text

    def check(values):
        assert values
        correct, total = tests
        if total == 0:
            expected = 0.75
        elif state == "current":
            expected = (hidden_test_factor(correct, total) + (0.25 + 0.75 * 0.1)) / 2
        else:
            expected = hidden_test_factor(correct, total)
        for value, kwargs in values:
            assert value == pytest.approx(expected)
            if state != "current":
                assert kwargs["agreement_rate"] is None
                assert kwargs["agreement_items"] == 0
        return expected

    expected = check(list(captured))
    captured.clear()
    with client.app.state.Session() as session:
        item = session.get(Item, item_id)
        service.recompute_papers(session, client.app.state.storage, settings, [item.paper_id], utcnow())
        check(list(captured))
        captured.clear()
        service.recompute_item(session, client.app.state.storage, item, settings, utcnow())
        check(list(captured))
        contributor = session.get(Contributor, ids["guard-a"])
        assert metadata_vote_weight(session, settings, contributor, utcnow()) == pytest.approx(expected)


def test_agreement_threshold_is_twenty_items():
    from publicpapers.scoring import reliability_factor

    row = ContributorQuality(
        contributor_id="c",
        consensus_items=19,
        consensus_agreed=0,
        consensus_agreement_rate=0.0,
        updated_at=utcnow(),
        agreement_version=AGREEMENT_STATS_VERSION,
    )
    row.agreement_version_at = row.updated_at
    from publicpapers.quality import agreement_weight_inputs

    assert reliability_factor(test_correct=3, test_total=3, **agreement_weight_inputs(row)) == 1.0
    row.consensus_items = 20
    assert reliability_factor(test_correct=3, test_total=3, **agreement_weight_inputs(row)) == pytest.approx(0.625)


@pytest.mark.parametrize("database_upgrade", [False, True])
def test_refresh_agreement_cli_is_idempotent_and_includes_decisive_votes(
    client, monkeypatch, database_upgrade
):
    item_id = paper(client, "cli")
    names = ["cli-agree-a", "cli-agree-b", "cli-agree-c", "cli-agree-d", "cli-agree-e", "cli-agree-f"]
    for index, name in enumerate(names):
        make_user(client, name)
        vote(client, name, item_id, index)
    make_user(client, "cli-agree-empty")

    engine = client.app.state.engine
    settings = client.app.state.settings
    with client.app.state.Session() as session:
        item = session.get(Item, item_id)
        assert item.confirmed_at is not None
        before_item = (item.confirmed_at, item.confirmed_label)
        for contributor in session.scalars(select(Contributor)):
            set_stale(session, contributor.id)
        session.commit()
        ids = set(session.scalars(select(Contributor.id)))

    if database_upgrade:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE contributor_quality DROP COLUMN agreement_version"))
            conn.execute(text("ALTER TABLE contributor_quality DROP COLUMN agreement_version_at"))

    monkeypatch.setattr("publicpapers.jobs.contributors.get_settings", lambda: settings)
    # Use the application's test database engine without disposing the shared fixture engine.
    class EngineProxy:
        def __getattr__(self, name):
            return getattr(engine, name)

        def dispose(self):
            pass

    proxy = EngineProxy()
    monkeypatch.setattr("publicpapers.jobs.contributors.make_engine", lambda *_args, **_kwargs: proxy)
    monkeypatch.setattr(
        "publicpapers.jobs.contributors.init_db",
        lambda _engine, **kwargs: init_db(engine, **kwargs),
    )
    monkeypatch.setattr(
        "publicpapers.jobs.contributors.make_session_factory",
        lambda _engine: client.app.state.Session,
    )

    snapshots = []
    for _ in range(2):
        with pytest.raises(SystemExit) as exited:
            entrypoint.main(["contributors", "refresh-agreement"])
        assert exited.value.code == 0
        with client.app.state.Session() as session:
            rows = list(session.scalars(select(ContributorQuality)))
            assert {row.contributor_id for row in rows} == ids
            assert all(agreement_is_current(row) for row in rows)
            snapshots.append(
                {
                    row.contributor_id: (
                        row.consensus_items,
                        row.consensus_agreed,
                        row.consensus_agreement_rate,
                        row.agreement_version,
                    )
                    for row in rows
                }
            )
            for name in names:
                row = session.get(ContributorQuality, person(session, name).id)
                assert (row.consensus_items, row.consensus_agreed, row.consensus_agreement_rate) == (1, 1, 1.0)
            item = session.get(Item, item_id)
            assert service.as_utc(item.confirmed_at) == service.as_utc(before_item[0])
            assert item.confirmed_label == before_item[1]
    assert snapshots[0] == snapshots[1]
    columns = {column["name"] for column in inspect(engine).get_columns("contributor_quality")}
    assert {"agreement_version", "agreement_version_at"} <= columns
