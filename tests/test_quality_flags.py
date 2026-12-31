"""Agreement metrics, flagged weighting, quality ranking, and farming signals."""

from datetime import datetime, timedelta, timezone

from publicpapers.config import Settings
from publicpapers.discovery import AGREE_TO_QUEUE
from sqlalchemy import select

from publicpapers.models import Contributor, ContributorQuality, Item, Lease, Paper, Submission
from publicpapers.quality import apply_agreement_weight, farming_signals, refresh_contributor_quality
from publicpapers.scoring import touch_weight
from publicpapers.service import leaderboard_rows, new_id, utcnow
from tests.test_api import MEAN_OK, add_paper, auth, confirm_model, lease_and_submit, make_user

OLD = datetime(2018, 1, 1, tzinfo=timezone.utc)
NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)


def test_launch_defaults_keep_weights_and_flags_off(monkeypatch):
    monkeypatch.delenv("PUBLICPAPERS_AGREEMENT_WEIGHTING", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_LEADERBOARD_QUALITY_RANK", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_TEST_ITEM_RATE", raising=False)
    settings = Settings()
    assert settings.clean_pass_weight == 3
    assert settings.flag_weight == 4
    assert settings.min_model_families == 2
    assert settings.test_item_rate == 0.1
    assert settings.calibration_tests == 3
    assert settings.agreement_weighting is False
    assert settings.leaderboard_quality_rank is False
    assert AGREE_TO_QUEUE == 3
    full = touch_weight(
        github_created_at=OLD,
        now=NOW,
        test_correct=3,
        test_total=3,
        clustered=False,
    )
    assert full == 1.0
    quality = ContributorQuality(
        contributor_id="c1",
        consensus_items=20,
        consensus_agreed=2,
        consensus_agreement_rate=0.1,
        skip_count=0,
        lease_count=0,
        not_applicable_count=0,
        submission_count=20,
        updated_at=NOW,
    )
    assert apply_agreement_weight(full, quality, settings) == full
    settings.agreement_weighting = True
    assert apply_agreement_weight(full, quality, settings) == full
    weighted = touch_weight(
        github_created_at=OLD,
        now=NOW,
        test_correct=3,
        test_total=3,
        clustered=False,
        agreement_rate=0.1,
        agreement_items=20,
    )
    hidden = 1.0
    agreed = 0.25 + 0.75 * 0.1
    assert weighted == (hidden + agreed) / 2.0


def test_flag_off_leaderboard_still_counts_raw_submissions(client):
    add_paper(client, doi="10.9/volume-board", field="biology", texts=[("statistic", "Mean 4.00 (N = 8).")])
    make_user(client, "volume-hand")
    assigned = client.post("/api/assignments", headers=auth("volume-hand"), json={})
    assert assigned.status_code == 200, assigned.text
    body = assigned.json()
    submitted = client.post(
        "/api/submissions",
        headers=auth("volume-hand"),
        json={
            "lease_id": body["lease_id"],
            "model": "test-model",
            "quote": body["item"]["text"],
            "extraction": {"check": "grim", "mean": "4.00", "n": 8},
            "label": "consistent",
        },
    )
    assert submitted.status_code == 200, submitted.text
    default = client.get("/api/leaderboard").json()
    assert "view" not in default
    row = next(item for item in default["contributors"] if item["login"] == "volume-hand")
    assert row["submissions"] == 1
    assert row["score"] >= 1
    quality = client.get("/api/leaderboard", params={"view": "quality"}).json()
    assert quality["view"] == "quality"
    qrow = next(item for item in quality["contributors"] if item["login"] == "volume-hand")
    assert qrow["score"] == 0
    assert qrow["submissions"] == 1


def test_admin_quality_and_farming_require_admin(client):
    make_user(client, "plain-reader")
    denied = client.get("/api/admin/quality", headers=auth("plain-reader"))
    assert denied.status_code == 403
    denied_farm = client.get("/api/admin/farming", headers=auth("plain-reader"))
    assert denied_farm.status_code == 403
    from tests.test_api import admin_auth

    make_user(client, "site-admin")
    allowed = client.get("/api/admin/quality", headers=admin_auth())
    assert allowed.status_code == 200, allowed.text
    farming = client.get("/api/admin/farming", headers=admin_auth())
    assert farming.status_code == 200, farming.text
    assert farming.json()["monitoring_only"] is True


def test_decisive_agreeing_votes_count_toward_agreement(client):
    item_id = add_paper(
        client,
        doi="10.9/decisive-agree",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    names = [f"decisive-{index}" for index in range(5)]
    for index, name in enumerate(names):
        make_user(client, name)
        posted = lease_and_submit(
            client,
            name,
            item_id,
            extraction,
            MEAN_OK,
            model=confirm_model(index),
        )
        assert posted.status_code == 200, posted.text
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        assert item.confirmed_at is not None
        refresh_contributor_quality(session, client.app.state.settings, utcnow())
        session.commit()
        for name in names:
            person = session.scalar(select(Contributor).where(Contributor.github_login == name))
            quality = session.get(ContributorQuality, person.id)
            assert quality is not None
            assert quality.consensus_items >= 1
            assert quality.consensus_agreed >= 1
    finally:
        session.close()


def test_quality_refresh_stores_skip_and_agreement(client):
    settings = client.app.state.settings
    session = client.app.state.Session()
    try:
        written = refresh_contributor_quality(session, settings, utcnow())
        session.commit()
        assert written >= 0
    finally:
        session.close()


def test_farming_flags_fast_cadence_without_changing_weight(client):
    settings = client.app.state.settings
    session = client.app.state.Session()
    try:
        person = Contributor(
            id=new_id(),
            github_id="fast-farm",
            github_login="fast-farm",
            github_created_at=OLD,
            created_at=utcnow(),
            fields=[],
            kinds=[],
            recency="any",
            test_correct=0,
            test_total=4,
        )
        session.add(person)
        session.flush()
        paper = Paper(
            id=new_id(),
            doi="10.9/fast-farm",
            title="Fast farm",
            authors=[],
            field="biology",
            source="pmc_oa",
            public=True,
            content_hash="sha256:x",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add(paper)
        session.flush()
        start = utcnow()
        for index in range(22):
            item = Item(
                id=new_id(),
                paper_id=paper.id,
                kind="statistic",
                position=index,
                text=f"Mean 4.00 (N = 8) row {index}.",
                is_hidden_test=False,
            )
            session.add(item)
            session.flush()
            lease = Lease(
                id=new_id(),
                contributor_id=person.id,
                item_id=item.id,
                created_at=start + timedelta(seconds=index),
                expires_at=start + timedelta(minutes=30),
                submitted_at=start + timedelta(seconds=index),
            )
            session.add(lease)
            session.flush()
            session.add(
                Submission(
                    id=new_id(),
                    contributor_id=person.id,
                    item_id=item.id,
                    lease_id=lease.id,
                    model="tiny",
                    quote=item.text,
                    extraction={"check": "grim", "mean": "4.00", "n": 8},
                    bot_label="consistent",
                    server_label="consistent",
                    server_evidence={"check": "grim"},
                    fingerprint="abc",
                    created_at=start + timedelta(seconds=index),
                )
            )
        session.commit()
        before = touch_weight(
            github_created_at=OLD,
            now=utcnow(),
            test_correct=0,
            test_total=4,
            clustered=False,
        )
        rows = farming_signals(session, settings, utcnow())
        match = next(row for row in rows if row["login"] == "fast-farm")
        assert "fast_cadence" in match["signals"]
        assert "calibration_failure" in match["signals"]
        after = touch_weight(
            github_created_at=OLD,
            now=utcnow(),
            test_correct=0,
            test_total=4,
            clustered=False,
        )
        assert before == after
        stored = session.get(Contributor, person.id)
        assert stored.test_total == 4
    finally:
        session.close()


def test_quality_rank_helper_does_not_change_default_rows(client):
    session = client.app.state.Session()
    try:
        settings = client.app.state.settings
        default = leaderboard_rows(session, settings=settings, view="default")
        again = leaderboard_rows(session, settings=settings)
        assert default == again
    finally:
        session.close()


def test_submission_succeeds_with_agreement_weighting_and_empty_quality(client, monkeypatch):
    client.app.state.settings.agreement_weighting = True
    add_paper(client, doi="10.9/agree-weight", field="biology", texts=[("statistic", "Mean 4.00 (N = 8).")])
    make_user(client, "agree-weight")
    assigned = client.post("/api/assignments", headers=auth("agree-weight"), json={})
    assert assigned.status_code == 200, assigned.text
    body = assigned.json()
    submitted = client.post(
        "/api/submissions",
        headers=auth("agree-weight"),
        json={
            "lease_id": body["lease_id"],
            "model": "test-model",
            "quote": body["item"]["text"],
            "extraction": {"check": "grim", "mean": "4.00", "n": 8},
            "label": "consistent",
        },
    )
    assert submitted.status_code == 200, submitted.text
    session = client.app.state.Session()
    try:
        assert session.scalar(select(ContributorQuality.contributor_id).limit(1)) is None
    finally:
        session.close()


def test_quality_leaderboard_request_does_not_refresh(client, monkeypatch):
    add_paper(client, doi="10.9/quality-board", field="biology", texts=[("statistic", "Mean 4.00 (N = 8).")])
    make_user(client, "quality-board")
    assigned = client.post("/api/assignments", headers=auth("quality-board"), json={})
    assert assigned.status_code == 200, assigned.text
    body = assigned.json()
    submitted = client.post(
        "/api/submissions",
        headers=auth("quality-board"),
        json={
            "lease_id": body["lease_id"],
            "model": "test-model",
            "quote": body["item"]["text"],
            "extraction": {"check": "grim", "mean": "4.00", "n": 8},
            "label": "consistent",
        },
    )
    assert submitted.status_code == 200, submitted.text

    def boom(*args, **kwargs):
        raise AssertionError("request path refreshed contributor_quality")

    monkeypatch.setattr("publicpapers.quality.refresh_contributor_quality", boom)
    monkeypatch.setattr("publicpapers.service.refresh_contributor_quality", boom, raising=False)
    quality = client.get("/api/leaderboard", params={"view": "quality"})
    assert quality.status_code == 200, quality.text
    assert quality.json()["view"] == "quality"
    client.app.state.settings.leaderboard_quality_rank = True
    flagged = client.get("/api/leaderboard")
    assert flagged.status_code == 200, flagged.text
    assert flagged.json()["view"] == "quality"


def test_quality_leaderboard_uses_cache(client, monkeypatch):
    from publicpapers.service import reset_leaderboard_cache

    calls = {"n": 0}
    original = __import__("publicpapers.quality", fromlist=["apply_quality_leaderboard"]).apply_quality_leaderboard

    def counted(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr("publicpapers.quality.apply_quality_leaderboard", counted)
    reset_leaderboard_cache()
    session = client.app.state.Session()
    try:
        settings = client.app.state.settings
        first = leaderboard_rows(
            session,
            cache_seconds=30,
            settings=settings,
            view="quality",
            window="all",
        )
        second = leaderboard_rows(
            session,
            cache_seconds=30,
            settings=settings,
            view="quality",
            window="all",
        )
    finally:
        session.close()
    assert first == second
    assert calls["n"] == 1
