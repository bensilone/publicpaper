"""GRIMMER hidden-test grading, join instructions, and calibration rescore."""

from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

from publicpapers.fingerprint import fingerprint
from publicpapers.jobs.calibration import main as calibration_main
from publicpapers.jobs.consensus import consensus_paper_ids
from publicpapers.models import Contributor, Item, Paper, Submission
from publicpapers.service import (
    as_utc,
    consensus_fingerprint,
    hidden_extraction_matches,
    new_id,
    rescore_hidden_tests,
    utcnow,
)
from tests.test_api import add_paper, auth, lease_and_submit, make_user

GRIMMER_TEXT = "On the 1-to-5 integer scale the sample had mean 3.00 and SD 1.58 (N = 5)."
GRIMMER_KEY = {
    "check": "grimmer",
    "mean": "3.00",
    "sd": "1.58",
    "n": 5,
    "sd_kind": "sample",
    "low": 1,
    "high": 5,
}
GRIMMER_OMITTED = {"check": "grimmer", "mean": "3.00", "sd": "1.58", "n": 5, "sd_kind": "sample"}
GRIMMER_WRONG_BOUNDS = {
    "check": "grimmer",
    "mean": "3.00",
    "sd": "1.58",
    "n": 5,
    "sd_kind": "sample",
    "low": 0,
    "high": 7,
}
GRIM_TEXT = "Fixture sample C had a mean of 4.00 (N = 8) on the integer scale."
GRIM_KEY = {"check": "grim", "mean": "4.00", "n": 8}


def _calibration_paper(session) -> Paper:
    paper = session.scalar(select(Paper).where(Paper.source == "calibration"))
    assert paper is not None
    return paper


def _plant_hidden(session, *, text: str, answer_key: dict, kind: str = "statistic") -> Item:
    paper = _calibration_paper(session)
    item = Item(
        id=new_id(),
        paper_id=paper.id,
        kind=kind,
        position=80,
        text=text,
        is_hidden_test=True,
        answer_key=answer_key,
    )
    session.add(item)
    session.commit()
    session.refresh(item)
    return item


def _contributor(session, login: str) -> Contributor:
    row = session.scalar(select(Contributor).where(Contributor.github_login == login))
    assert row is not None
    return row


def test_join_says_when_grimmer_answers_include_scale_bounds():
    text = Path("join.txt").read_text(encoding="utf-8")
    assert 'include "low" and' in text
    assert "A GRIMMER" in text
    assert "omits low and high still matches a hidden-test key" in text
    assert "A submission that sends different" in text
    assert "Different bounds are a miss." in text


def test_omitted_grimmer_bounds_match_the_hidden_key(client):
    session = client.app.state.Session()
    try:
        item = _plant_hidden(session, text=GRIMMER_TEXT, answer_key=GRIMMER_KEY)
        assert hidden_extraction_matches(item, GRIMMER_OMITTED) is True
        assert hidden_extraction_matches(item, GRIMMER_KEY) is True
        assert hidden_extraction_matches(item, GRIMMER_WRONG_BOUNDS) is False
        assert fingerprint(GRIMMER_OMITTED, "statistic") != fingerprint(GRIMMER_KEY, "statistic")
    finally:
        session.close()


def test_ordinary_consensus_still_separates_omitted_grimmer_bounds(client):
    """Consensus fingerprints are unchanged: omitted bounds stay a different extraction."""
    omitted = fingerprint(GRIMMER_OMITTED, "statistic")
    bounded = fingerprint(GRIMMER_KEY, "statistic")
    assert omitted != bounded


def test_hidden_grimmer_without_bounds_is_scored_correct(client):
    session = client.app.state.Session()
    try:
        item = _plant_hidden(session, text=GRIMMER_TEXT, answer_key=dict(GRIMMER_KEY))
        item_id = item.id
    finally:
        session.close()
    make_user(client, "grimmer-omit", calibrated=False)
    response = lease_and_submit(client, "grimmer-omit", item_id, GRIMMER_OMITTED, GRIMMER_TEXT)
    assert response.status_code == 200, response.text
    me = client.get("/api/me", headers=auth("grimmer-omit")).json()
    assert me["test_total"] == 1
    session = client.app.state.Session()
    try:
        person = _contributor(session, "grimmer-omit")
        assert person.test_correct == 1
        assert person.test_total == 1
    finally:
        session.close()


def test_hidden_grimmer_with_wrong_bounds_is_scored_wrong(client):
    session = client.app.state.Session()
    try:
        item = _plant_hidden(session, text=GRIMMER_TEXT, answer_key=dict(GRIMMER_KEY))
        item_id = item.id
    finally:
        session.close()
    make_user(client, "grimmer-wrong", calibrated=False)
    response = lease_and_submit(client, "grimmer-wrong", item_id, GRIMMER_WRONG_BOUNDS, GRIMMER_TEXT)
    assert response.status_code == 200, response.text
    session = client.app.state.Session()
    try:
        person = _contributor(session, "grimmer-wrong")
        assert person.test_correct == 0
        assert person.test_total == 1
    finally:
        session.close()


def _store_hidden_submission(session, contributor: Contributor, item: Item, extraction: dict) -> Submission:
    from publicpapers.models import Lease

    now = utcnow()
    lease = Lease(
        id=new_id(),
        contributor_id=contributor.id,
        item_id=item.id,
        created_at=now,
        expires_at=now + timedelta(minutes=30),
        submitted_at=now,
    )
    session.add(lease)
    session.flush()
    submission = Submission(
        id=new_id(),
        contributor_id=contributor.id,
        item_id=item.id,
        lease_id=lease.id,
        model="test-model",
        quote=item.text,
        extraction=extraction,
        bot_label="consistent",
        server_label="consistent",
        server_evidence={"check": extraction.get("check")},
        fingerprint=fingerprint(extraction, item.kind),
        created_at=now,
        touched_at=now - timedelta(days=2),
    )
    session.add(submission)
    session.commit()
    session.refresh(submission)
    return submission


def test_rescore_is_idempotent_and_only_changes_affected_contributors(client):
    ordinary_ids = add_paper(
        client,
        doi="10.9/grimmer-rescore",
        field="biology",
        texts=[("statistic", "The treated group had a mean score of 5.20 (N = 10) on the integer scale.")],
    )
    ordinary_id = ordinary_ids[0]
    make_user(client, "rescore-affected", calibrated=False)
    make_user(client, "rescore-unaffected", calibrated=False)
    quoted = "The treated group had a mean score of 5.20 (N = 10) on the integer scale."
    ordinary = lease_and_submit(
        client,
        "rescore-affected",
        ordinary_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        quoted,
    )
    assert ordinary.status_code == 200, ordinary.text

    session = client.app.state.Session()
    try:
        hidden = _plant_hidden(session, text=GRIMMER_TEXT, answer_key=dict(GRIMMER_KEY))
        grim_hidden = _plant_hidden(session, text=GRIM_TEXT, answer_key=dict(GRIM_KEY))
        affected = _contributor(session, "rescore-affected")
        unaffected = _contributor(session, "rescore-unaffected")
        _store_hidden_submission(session, affected, hidden, dict(GRIMMER_OMITTED))
        _store_hidden_submission(session, unaffected, grim_hidden, dict(GRIM_KEY))
        affected.test_correct = 0
        affected.test_total = 1
        unaffected.test_correct = 1
        unaffected.test_total = 1
        ordinary_item = session.get(Item, ordinary_id)
        ordinary_item.confirmed_label = "consistent"
        ordinary_item.confirmed_at = utcnow()
        ordinary_sub = session.scalar(
            select(Submission).where(
                Submission.contributor_id == affected.id,
                Submission.item_id == ordinary_id,
            )
        )
        stale = utcnow() - timedelta(days=3)
        ordinary_sub.touched_at = stale
        session.commit()
        affected_id = affected.id
        unaffected_id = unaffected.id
        ordinary_sub_id = ordinary_sub.id
        paper_id = ordinary_item.paper_id
        before_label = ordinary_item.confirmed_label
    finally:
        session.close()

    session = client.app.state.Session()
    try:
        dry = rescore_hidden_tests(session, dry_run=True)
        session.rollback()
        affected = session.get(Contributor, affected_id)
        assert affected.test_correct == 0
        changed = {row["id"]: row for row in dry if row["changed"]}
        assert affected_id in changed
        assert unaffected_id not in changed
        assert changed[affected_id]["after_correct"] == 1
        assert changed[affected_id]["after_total"] == 1
    finally:
        session.close()

    session = client.app.state.Session()
    try:
        first = rescore_hidden_tests(session, dry_run=False)
        session.commit()
        affected = session.get(Contributor, affected_id)
        unaffected = session.get(Contributor, unaffected_id)
        ordinary_item = session.get(Item, ordinary_id)
        ordinary_sub = session.get(Submission, ordinary_sub_id)
        assert affected.test_correct == 1
        assert affected.test_total == 1
        assert unaffected.test_correct == 1
        assert unaffected.test_total == 1
        assert ordinary_item.confirmed_label == before_label
        assert ordinary_sub.touched_at is not None
        assert as_utc(ordinary_sub.touched_at) > stale
        first_touch = as_utc(ordinary_sub.touched_at)
        queued = consensus_paper_ids(session, stale)
        assert paper_id in queued
        changed_ids = {row["id"] for row in first if row["changed"]}
        assert changed_ids == {affected_id}
    finally:
        session.close()

    session = client.app.state.Session()
    try:
        second = rescore_hidden_tests(session, dry_run=False)
        session.commit()
        affected = session.get(Contributor, affected_id)
        ordinary_sub = session.get(Submission, ordinary_sub_id)
        ordinary_item = session.get(Item, ordinary_id)
        assert affected.test_correct == 1
        assert affected.test_total == 1
        assert as_utc(ordinary_sub.touched_at) == first_touch
        assert ordinary_item.confirmed_label == before_label
        assert all(not row["changed"] for row in second)
    finally:
        session.close()


def test_rescore_cli_dry_run_and_write(tmp_path, monkeypatch, capsys):
    from fastapi.testclient import TestClient

    from publicpapers.app import create_app
    from publicpapers.config import Settings, get_settings

    database_url = f"sqlite+pysqlite:///{tmp_path / 'rescore.db'}"
    storage_dir = tmp_path / "store"
    settings = Settings(
        database_url=database_url,
        storage_backend="local",
        storage_dir=str(storage_dir),
        dev_auth=True,
        public_base_url="http://localhost:8000",
        clean_pass_weight=5,
        flag_weight=8,
        lease_minutes=30,
        cluster_min_accounts=4,
        cluster_window_hours=24,
        new_account_days=30,
        calibration_tests=3,
        test_item_rate=0,
        discovery_rate=0,
        recency_cutoff_year=2015,
        stats_cache_seconds=0,
        homepage_snapshot_seconds=0,
        lookup_notices=False,
        calibration_bank_path=str(Path(__file__).resolve().parent / "fixtures" / "calibration_sample.json"),
        github_client_id="",
        github_client_secret="",
    )
    application = create_app(settings)
    with TestClient(application) as local:
        make_user(local, "cli-rescore", calibrated=False)
        session = local.app.state.Session()
        try:
            hidden = _plant_hidden(session, text=GRIMMER_TEXT, answer_key=dict(GRIMMER_KEY))
            person = _contributor(session, "cli-rescore")
            _store_hidden_submission(session, person, hidden, dict(GRIMMER_OMITTED))
            person.test_correct = 0
            person.test_total = 1
            session.commit()
            person_id = person.id
        finally:
            session.close()

        monkeypatch.setenv("PUBLICPAPERS_DATABASE_URL", database_url)
        monkeypatch.setenv("PUBLICPAPERS_STORAGE_BACKEND", "local")
        monkeypatch.setenv("PUBLICPAPERS_STORAGE_DIR", str(storage_dir))
        get_settings.cache_clear()
        try:
            assert calibration_main(["rescore", "--dry-run"]) == 0
            printed = capsys.readouterr().out
            assert "cli-rescore" in printed
            assert "0/1 -> 1/1" in printed
            assert "dry-run" in printed
            session = local.app.state.Session()
            try:
                person = session.get(Contributor, person_id)
                assert person.test_correct == 0
            finally:
                session.close()

            assert calibration_main(["rescore"]) == 0
            printed = capsys.readouterr().out
            assert "0/1 -> 1/1" in printed
            session = local.app.state.Session()
            try:
                person = session.get(Contributor, person_id)
                assert person.test_correct == 1
                assert person.test_total == 1
            finally:
                session.close()

            assert calibration_main(["rescore"]) == 0
            printed = capsys.readouterr().out
            assert "1/1 -> 1/1" in printed
            assert "changed=0" in printed
        finally:
            get_settings.cache_clear()


def test_consensus_fingerprint_still_uses_submitted_grimmer_bounds(client):
    ordinary_id = add_paper(
        client,
        doi="10.9/grimmer-consensus",
        field="biology",
        texts=[("statistic", GRIMMER_TEXT)],
    )[0]
    make_user(client, "consensus-bounds")
    response = lease_and_submit(client, "consensus-bounds", ordinary_id, GRIMMER_OMITTED, GRIMMER_TEXT)
    assert response.status_code == 200, response.text
    session = client.app.state.Session()
    try:
        submission = session.scalar(select(Submission).where(Submission.item_id == ordinary_id))
        assert consensus_fingerprint(submission) == fingerprint(GRIMMER_OMITTED, "statistic")
        assert consensus_fingerprint(submission) != fingerprint(GRIMMER_KEY, "statistic")
    finally:
        session.close()
