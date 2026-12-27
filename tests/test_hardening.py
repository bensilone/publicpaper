"""Contributor visibility, CORS origins, fingerprints, and ledger seq handling."""

import hashlib
import json
from datetime import timedelta

from sqlalchemy import func, select

from publicpapers.fingerprint import fingerprint
from publicpapers.ledger import (
    _insert_credit,
    append_contribution,
    backfill_confirmed_checks,
    verify_chain,
)
from publicpapers.models import Contribution, Contributor, Item, Lease, Paper, Submission
from publicpapers.service import (
    _pack_rows,
    backfill_normalized_fingerprints,
    canonical_not_applicable_fingerprint,
    new_id,
    recompute_item,
    reevaluate_submissions,
    utcnow,
)
from tests.test_api import add_paper, auth, confirm_model, lease_and_submit, make_user

TABLE = "Model fit\nRMSE | 0.42\nR² | 0.81"
QUOTE = "Model fit"


def _credit_confirmed_check(session, login: str, item_id: str) -> None:
    person = session.scalar(select(Contributor).where(Contributor.github_login == login))
    item = session.get(Item, item_id)
    item.confirmed_at = utcnow()
    item.confirmed_label = "consistent"
    item.confirmed_contributor_ids = [person.id]
    session.commit()
    assert backfill_confirmed_checks(session) == 1
    session.commit()


def test_unconfirmed_paper_stays_off_contributor_profile(client):
    item_ids = add_paper(
        client,
        doi="10.9/profile-open",
        field="biology",
        texts=[
            ("statistic", "The treated group had a mean score of 5.20 (N = 10) on the integer scale."),
            ("statistic", "The control group had a mean score of 4.10 (N = 10) on the integer scale."),
        ],
    )
    make_user(client, "open-hand")
    session = client.app.state.Session()
    try:
        _credit_confirmed_check(session, "open-hand", item_ids[0])
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/profile-open"))
        assert paper.public is True
        assert paper.confirmed_at is None
        assert session.get(Item, item_ids[0]).confirmed_at is not None
    finally:
        session.close()

    hidden = client.get("/api/contributors/open-hand").json()
    assert hidden["checks"] == []
    assert hidden["counts"]["confirmed_check"] == 0
    page = client.get("/contributors/open-hand")
    assert page.status_code == 200
    assert "10.9/profile-open" not in page.text
    assert "No confirmed checks yet." in page.text

    session = client.app.state.Session()
    try:
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/profile-open"))
        other = session.get(Item, item_ids[1])
        other.confirmed_at = utcnow()
        other.confirmed_label = "consistent"
        paper.confirmed_at = utcnow()
        session.commit()
    finally:
        session.close()

    shown = client.get("/api/contributors/open-hand").json()
    assert shown["counts"]["confirmed_check"] == 1
    assert shown["checks"] == [
        {
            "item_id": item_ids[0],
            "doi": "10.9/profile-open",
            "kind": "statistic",
            "label": "consistent",
        }
    ]
    confirmed_page = client.get("/contributors/open-hand")
    assert confirmed_page.status_code == 200
    assert "10.9/profile-open" in confirmed_page.text
    assert "No confirmed checks yet." not in confirmed_page.text


def test_cors_allows_publicpaper_and_rejects_foreign_cloud_run(client):
    allowed = client.options(
        "/health",
        headers={
            "Origin": "https://publicpaper.org",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert allowed.headers.get("access-control-allow-origin") == "https://publicpaper.org"

    simple = client.get("/health", headers={"Origin": "https://publicpaper.org"})
    assert simple.status_code == 200
    assert simple.headers.get("access-control-allow-origin") == "https://publicpaper.org"

    foreign = client.options(
        "/health",
        headers={
            "Origin": "https://evil-12345.us-east1.run.app",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert foreign.headers.get("access-control-allow-origin") != "https://evil-12345.us-east1.run.app"
    blocked = client.get("/health", headers={"Origin": "https://evil-12345.us-east1.run.app"})
    assert blocked.headers.get("access-control-allow-origin") != "https://evil-12345.us-east1.run.app"


def test_not_applicable_reasons_share_a_fingerprint_and_confirm(client):
    left = {"check": "not_applicable", "reason": "no n or df printed"}
    right = {"check": "not_applicable", "reason": "sample size not reported"}
    assert fingerprint(left, "table") == fingerprint(right, "table")

    table_id = add_paper(
        client,
        doi="10.9/na-reason",
        field="biology",
        texts=[("table", TABLE)],
    )[0]
    reasons = [
        "no n or df printed",
        "sample size not reported",
        "The table prints RMSE and R² only.",
        "nothing checkable in this table",
        "no integer mean with N",
    ]
    for index, reason in enumerate(reasons):
        name = f"na-reason-{index}"
        make_user(client, name)
        response = lease_and_submit(
            client,
            name,
            table_id,
            {"check": "not_applicable", "reason": reason},
            QUOTE,
            label="not_applicable",
            model=confirm_model(index),
        )
        assert response.status_code == 200, response.text

    session = client.app.state.Session()
    try:
        item = session.get(Item, table_id)
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/na-reason"))
        assert item.confirmed_at is not None
        assert item.confirmed_label == "not_applicable"
        assert paper.confirmed_at is not None
    finally:
        session.close()


def test_pack_rows_bundle_fingerprint_ignores_row_order():
    first = {
        "label": "consistent",
        "evidence": {"mean": "5.20"},
        "fingerprint": "aaa111",
        "normalized": {"check": "grim", "mean": "5.20", "n": 10},
        "check": "grim",
    }
    second = {
        "label": "consistent",
        "evidence": {"mean": "4.10"},
        "fingerprint": "bbb222",
        "normalized": {"check": "grim", "mean": "4.10", "n": 12},
        "check": "grim",
    }
    _label, _evidence, digest, _stored = _pack_rows([first, second])
    _label_r, _evidence_r, digest_r, _stored_r = _pack_rows([second, first])
    assert digest == digest_r


def test_duplicate_credit_is_ignored_and_seq_collision_is_retried(client, monkeypatch):
    make_user(client, "ledger-seq")
    session = client.app.state.Session()
    try:
        person = session.scalar(select(Contributor).where(Contributor.github_login == "ledger-seq"))
        first_target = new_id()
        assert _insert_credit(
            session,
            contributor_id=person.id,
            role="confirmed_check",
            target_type="check",
            target_id=first_target,
            summary="Confirmed check statistic",
        )
        session.commit()
        assert (
            _insert_credit(
                session,
                contributor_id=person.id,
                role="confirmed_check",
                target_type="check",
                target_id=first_target,
                summary="Confirmed check statistic",
            )
            is False
        )
        session.commit()
        assert session.scalar(select(func.count()).select_from(Contribution)) == 1

        from publicpapers import ledger

        real_next = ledger._next_link
        calls = {"n": 0}

        def stale_once(active):
            seq, prev = real_next(active)
            if calls["n"] == 0:
                calls["n"] += 1
                last = active.scalar(select(Contribution).order_by(Contribution.seq.desc()).limit(1))
                return last.seq, last.prev_hash
            return seq, prev

        monkeypatch.setattr(ledger, "_next_link", stale_once)
        second = append_contribution(
            session,
            contributor_id=person.id,
            role="confirmed_check",
            target_type="check",
            target_id=new_id(),
            summary="Confirmed another check",
        )
        session.commit()
        assert calls["n"] == 1
        assert second.seq == 2
        assert session.scalar(select(func.count()).select_from(Contribution)) == 2
        assert verify_chain(session)

        monkeypatch.setattr(ledger, "_next_link", real_next)
        third_target = new_id()
        calls["n"] = 0
        monkeypatch.setattr(ledger, "_next_link", stale_once)
        assert _insert_credit(
            session,
            contributor_id=person.id,
            role="confirmed_check",
            target_type="check",
            target_id=third_target,
            summary="Confirmed a third check",
        )
        session.commit()
        assert session.scalar(select(func.count()).select_from(Contribution)) == 3
        assert verify_chain(session)
        assert (
            session.scalar(
                select(Contribution).where(
                    Contribution.contributor_id == person.id,
                    Contribution.target_id == third_target,
                )
            )
            is not None
        )
    finally:
        session.close()


def _legacy_not_applicable_fingerprint(reason: str) -> str:
    payload = {"check": "not_applicable", "reason": reason.strip()}
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def _store_submission(
    session,
    *,
    login: str,
    item_id: str,
    extraction: dict,
    quote: str,
    label: str,
    fingerprint_value: str,
    model: str,
    evidence: dict | None = None,
) -> Submission:
    person = session.scalar(select(Contributor).where(Contributor.github_login == login))
    now = utcnow()
    lease = Lease(
        id=new_id(),
        contributor_id=person.id,
        item_id=item_id,
        created_at=now,
        expires_at=now + timedelta(minutes=30),
        submitted_at=now,
    )
    session.add(lease)
    session.flush()
    row = Submission(
        id=new_id(),
        contributor_id=person.id,
        item_id=item_id,
        lease_id=lease.id,
        model=model,
        quote=quote,
        extraction=extraction,
        bot_label=label,
        server_label=label,
        server_evidence=evidence or dict(extraction),
        fingerprint=fingerprint_value,
        created_at=now,
        touched_at=now,
    )
    session.add(row)
    session.flush()
    return row


def test_legacy_not_applicable_fingerprint_agrees_and_backfill_rewrites_it(client):
    table_id = add_paper(
        client,
        doi="10.9/na-legacy",
        field="biology",
        texts=[("table", TABLE)],
    )[0]
    reasons = [
        "no n or df printed",
        "sample size not reported",
        "The table prints RMSE and R² only.",
        "nothing checkable in this table",
    ]
    session = client.app.state.Session()
    try:
        for index, reason in enumerate(reasons):
            name = f"na-legacy-{index}"
            make_user(client, name)
            extraction = {"check": "not_applicable", "reason": reason}
            _store_submission(
                session,
                login=name,
                item_id=table_id,
                extraction=extraction,
                quote=QUOTE,
                label="not_applicable",
                fingerprint_value=_legacy_not_applicable_fingerprint(reason),
                model=confirm_model(index),
                evidence=extraction,
            )
        session.commit()
        stored = list(session.scalars(select(Submission).where(Submission.item_id == table_id)))
        assert {row.fingerprint for row in stored} != {canonical_not_applicable_fingerprint()}
        assert session.get(Item, table_id).confirmed_at is None
    finally:
        session.close()

    make_user(client, "na-legacy-new")
    response = lease_and_submit(
        client,
        "na-legacy-new",
        table_id,
        {"check": "not_applicable", "reason": "no integer mean with N"},
        QUOTE,
        label="not_applicable",
        model=confirm_model(4),
    )
    assert response.status_code == 200, response.text
    session = client.app.state.Session()
    try:
        item = session.get(Item, table_id)
        assert item.confirmed_at is not None
        assert item.confirmed_label == "not_applicable"
        assert item.confirmed_fingerprint == canonical_not_applicable_fingerprint()
        changed = backfill_normalized_fingerprints(session)
        session.commit()
        assert table_id in changed
        stored = list(session.scalars(select(Submission).where(Submission.item_id == table_id)))
        assert {row.fingerprint for row in stored} == {canonical_not_applicable_fingerprint()}
        assert backfill_normalized_fingerprints(session) == set()
    finally:
        session.close()


def test_legacy_multi_row_fingerprint_backfill_agrees_with_reversed_rows(client):
    text = "Treated mean 5.20 (N = 10). Control mean 4.10 (N = 10)."
    item_id = add_paper(
        client,
        doi="10.9/rows-legacy",
        field="biology",
        texts=[("table", text)],
    )[0]
    first = {"check": "grim", "mean": "5.20", "n": 10}
    second = {"check": "grim", "mean": "4.10", "n": 10}
    first_fp = fingerprint(first, "table")
    second_fp = fingerprint(second, "table")
    ordered = sorted([first_fp, second_fp])
    unsorted = hashlib.sha256(
        json.dumps(list(reversed(ordered)), separators=(",", ":")).encode()
    ).hexdigest()
    sorted_digest = hashlib.sha256(
        json.dumps(ordered, separators=(",", ":")).encode()
    ).hexdigest()
    assert unsorted != sorted_digest
    packed_rows = [second, first] if second_fp == ordered[-1] else [first, second]
    packed = {"check": "grim", "rows": packed_rows}
    session = client.app.state.Session()
    try:
        for index in range(4):
            name = f"rows-legacy-{index}"
            make_user(client, name)
            _store_submission(
                session,
                login=name,
                item_id=item_id,
                extraction=packed,
                quote=text,
                label="consistent",
                fingerprint_value=unsorted,
                model=confirm_model(index),
                evidence={"check": "grim", "rows": []},
            )
        session.commit()
    finally:
        session.close()

    session = client.app.state.Session()
    try:
        changed = backfill_normalized_fingerprints(session)
        session.commit()
        assert item_id in changed
        stored = list(session.scalars(select(Submission).where(Submission.item_id == item_id)))
        assert {row.fingerprint for row in stored} == {sorted_digest}
        recompute_item(session, client.app.state.storage, session.get(Item, item_id), client.app.state.settings)
        session.commit()
        assert backfill_normalized_fingerprints(session) == set()
    finally:
        session.close()

    make_user(client, "rows-legacy-new")
    posted = client.post(
        "/api/submissions",
        headers=auth("rows-legacy-new"),
        json={
            "lease_id": _open_lease(client, "rows-legacy-new", item_id),
            "model": confirm_model(4),
            "quote": text,
            "extractions": [first, second],
            "label": "consistent",
        },
    )
    assert posted.status_code == 200, posted.text
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/rows-legacy"))
        assert item.confirmed_at is not None
        assert item.confirmed_fingerprint == sorted_digest
        assert paper.confirmed_at is not None
        newest = session.scalar(
            select(Submission).where(
                Submission.item_id == item_id,
                Submission.fingerprint == sorted_digest,
            )
        )
        assert newest is not None
    finally:
        session.close()


def _open_lease(client, name: str, item_id: str) -> str:
    session = client.app.state.Session()
    try:
        person = session.scalar(select(Contributor).where(Contributor.github_login == name))
        lease = Lease(
            id=new_id(),
            contributor_id=person.id,
            item_id=item_id,
            created_at=utcnow(),
            expires_at=utcnow() + timedelta(minutes=30),
        )
        session.add(lease)
        session.commit()
        return lease.id
    finally:
        session.close()


def test_reevaluate_persists_updated_fingerprints(client):
    table_id = add_paper(
        client,
        doi="10.9/reeval-fp",
        field="biology",
        texts=[("table", TABLE)],
    )[0]
    make_user(client, "reeval-fp")
    extraction = {"check": "not_applicable", "reason": "The table prints RMSE and R² only."}
    session = client.app.state.Session()
    try:
        row = _store_submission(
            session,
            login="reeval-fp",
            item_id=table_id,
            extraction=extraction,
            quote=QUOTE,
            label="not_applicable",
            fingerprint_value=_legacy_not_applicable_fingerprint(extraction["reason"]),
            model="test-model",
            evidence=extraction,
        )
        session.commit()
        changed = reevaluate_submissions(
            session,
            client.app.state.storage,
            client.app.state.settings,
            check="all",
        )
        session.commit()
        stored = session.get(Submission, row.id)
        assert changed >= 1
        assert stored.fingerprint == canonical_not_applicable_fingerprint()
        again = reevaluate_submissions(
            session,
            client.app.state.storage,
            client.app.state.settings,
            check="all",
        )
        assert again == 0
        assert session.get(Submission, row.id).fingerprint == canonical_not_applicable_fingerprint()
    finally:
        session.close()


def test_join_text_asks_for_every_applicable_table_row(client):
    text = client.get("/join.txt").text
    assert "Prefer the first row that prints a mean" not in text
    assert "Include every row that the same check" in text
    assert "Send those rows together" in text
