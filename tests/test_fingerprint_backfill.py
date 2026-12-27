"""Batched fingerprint backfill and mixed-label consensus recompute."""

import hashlib
import json

from sqlalchemy import select

from publicpapers.fingerprint import fingerprint
from publicpapers.jobs.consensus import run_consensus
from publicpapers.models import Contributor, Item, Paper, Submission
from publicpapers.service import (
    backfill_normalized_fingerprints,
    canonical_not_applicable_fingerprint,
    canonical_reference_fingerprint,
    mixed_label_unconfirmed_paper_ids,
    recompute_item,
    utcnow,
)
from tests.test_api import add_paper, confirm_model, make_user
from tests.test_hardening import _legacy_not_applicable_fingerprint, _store_submission

TABLE = "Model fit\nRMSE | 0.42\nR² | 0.81"
QUOTE = "Model fit"
REFERENCE = "Smith J. Example study. Journal of Results. 2018."
GRIM = {"check": "grim", "mean": "5.20", "n": 10}


def _store_legacy_na(session, *, login: str, item_id: str, reason: str, model: str) -> Submission:
    extraction = {"check": "not_applicable", "reason": reason}
    return _store_submission(
        session,
        login=login,
        item_id=item_id,
        extraction=extraction,
        quote=QUOTE,
        label="not_applicable",
        fingerprint_value=_legacy_not_applicable_fingerprint(reason),
        model=model,
        evidence=extraction,
    )


def test_backfill_pages_in_keyset_batches_and_is_idempotent(client):
    item_ids = add_paper(
        client,
        doi="10.9/fp-batches",
        field="biology",
        texts=[("table", TABLE), ("table", TABLE + " more")],
    )
    session = client.app.state.Session()
    try:
        for index in range(5):
            name = f"fp-batch-{index}"
            make_user(client, name)
            _store_legacy_na(
                session,
                login=name,
                item_id=item_ids[index % 2],
                reason=f"legacy reason {index}",
                model=confirm_model(index),
            )
        session.commit()
        first = backfill_normalized_fingerprints(session, batch_size=2, max_batches=1)
        session.commit()
        stored = list(session.scalars(select(Submission).order_by(Submission.id)))
        rewritten = [
            row for row in stored if row.fingerprint == canonical_not_applicable_fingerprint()
        ]
        pending = [
            row for row in stored if row.fingerprint != canonical_not_applicable_fingerprint()
        ]
        assert len(rewritten) == 2
        assert len(pending) == 3
        assert first
        rest = backfill_normalized_fingerprints(session, batch_size=2)
        session.commit()
        assert rest
        stored = list(session.scalars(select(Submission)))
        assert {row.fingerprint for row in stored} == {canonical_not_applicable_fingerprint()}
        assert backfill_normalized_fingerprints(session, batch_size=2) == set()
    finally:
        session.close()


def test_backfill_commits_each_batch_so_progress_survives(client):
    item_id = add_paper(
        client,
        doi="10.9/fp-commit",
        field="biology",
        texts=[("table", TABLE)],
    )[0]
    session = client.app.state.Session()
    try:
        for index in range(3):
            name = f"fp-commit-{index}"
            make_user(client, name)
            _store_legacy_na(
                session,
                login=name,
                item_id=item_id,
                reason=f"commit reason {index}",
                model=confirm_model(index),
            )
        session.commit()
        changed = backfill_normalized_fingerprints(
            session,
            batch_size=1,
            commit_batches=True,
            max_batches=1,
        )
        assert item_id in changed
    finally:
        session.close()

    reader = client.app.state.Session()
    try:
        stored = list(reader.scalars(select(Submission).where(Submission.item_id == item_id)))
        canonical = [
            row for row in stored if row.fingerprint == canonical_not_applicable_fingerprint()
        ]
        leftover = [
            row for row in stored if row.fingerprint != canonical_not_applicable_fingerprint()
        ]
        assert len(canonical) == 1
        assert len(leftover) == 2
        finished = backfill_normalized_fingerprints(reader, batch_size=1, commit_batches=True)
        assert item_id in finished
        stored = list(reader.scalars(select(Submission).where(Submission.item_id == item_id)))
        assert {row.fingerprint for row in stored} == {canonical_not_applicable_fingerprint()}
        assert backfill_normalized_fingerprints(reader, commit_batches=True) == set()
    finally:
        reader.close()


def test_backfill_skips_rows_whose_fingerprint_is_already_canonical(client):
    table_id, statistic_id = add_paper(
        client,
        doi="10.9/fp-skip",
        field="biology",
        texts=[
            ("table", TABLE),
            ("statistic", "The treated group had a mean score of 5.20 (N = 10) on the integer scale."),
        ],
    )
    session = client.app.state.Session()
    try:
        make_user(client, "fp-skip-na")
        make_user(client, "fp-skip-grim")
        already = {"check": "not_applicable", "reason": "already canonical"}
        _store_submission(
            session,
            login="fp-skip-na",
            item_id=table_id,
            extraction=already,
            quote=QUOTE,
            label="not_applicable",
            fingerprint_value=canonical_not_applicable_fingerprint(),
            model=confirm_model(0),
            evidence=already,
        )
        grim_fp = fingerprint(GRIM, "statistic")
        _store_submission(
            session,
            login="fp-skip-grim",
            item_id=statistic_id,
            extraction=GRIM,
            quote="The treated group had a mean score of 5.20 (N = 10) on the integer scale.",
            label="consistent",
            fingerprint_value=grim_fp,
            model=confirm_model(1),
            evidence=GRIM,
        )
        session.commit()
        before = {
            row.id: (row.fingerprint, row.touched_at)
            for row in session.scalars(select(Submission))
        }
        assert backfill_normalized_fingerprints(session, batch_size=1) == set()
        session.commit()
        after = {
            row.id: (row.fingerprint, row.touched_at)
            for row in session.scalars(select(Submission))
        }
        assert after == before
        assert session.get(Item, table_id).confirmed_at is None
        assert session.get(Item, statistic_id).confirmed_at is None
    finally:
        session.close()


def test_backfill_rewrites_only_changed_multi_row_fingerprints(client):
    text = "Treated mean 5.20 (N = 10). Control mean 4.10 (N = 10)."
    item_id = add_paper(
        client,
        doi="10.9/fp-rows",
        field="biology",
        texts=[("table", text)],
    )[0]
    first = {"check": "grim", "mean": "5.20", "n": 10}
    second = {"check": "grim", "mean": "4.10", "n": 10}
    ordered = sorted([fingerprint(first, "table"), fingerprint(second, "table")])
    unsorted = hashlib.sha256(
        json.dumps(list(reversed(ordered)), separators=(",", ":")).encode()
    ).hexdigest()
    sorted_digest = hashlib.sha256(
        json.dumps(ordered, separators=(",", ":")).encode()
    ).hexdigest()
    packed = {"check": "grim", "rows": [second, first]}
    session = client.app.state.Session()
    try:
        make_user(client, "fp-rows-legacy")
        make_user(client, "fp-rows-ready")
        _store_submission(
            session,
            login="fp-rows-legacy",
            item_id=item_id,
            extraction=packed,
            quote=text,
            label="consistent",
            fingerprint_value=unsorted,
            model=confirm_model(0),
            evidence={"check": "grim", "rows": []},
        )
        ready = _store_submission(
            session,
            login="fp-rows-ready",
            item_id=item_id,
            extraction=packed,
            quote=text,
            label="consistent",
            fingerprint_value=sorted_digest,
            model=confirm_model(1),
            evidence={"check": "grim", "rows": []},
        )
        session.commit()
        ready_id = ready.id
        changed = backfill_normalized_fingerprints(session, batch_size=1)
        session.commit()
        assert changed == {item_id}
        stored = list(session.scalars(select(Submission).where(Submission.item_id == item_id)))
        assert {row.fingerprint for row in stored} == {sorted_digest}
        ready_row = session.get(Submission, ready_id)
        assert ready_row.fingerprint == sorted_digest
        rewritten = [row for row in stored if row.id != ready_id]
        assert len(rewritten) == 1
        assert rewritten[0].fingerprint == sorted_digest
    finally:
        session.close()


def test_consensus_recomputes_changed_fingerprints_and_confirms_the_paper(client, monkeypatch):
    client.app.state.settings.clean_pass_weight = 3
    item_id = add_paper(
        client,
        doi="10.9/fp-consensus",
        field="biology",
        texts=[("table", TABLE)],
    )[0]
    quiet_id = add_paper(
        client,
        doi="10.9/fp-quiet",
        field="biology",
        texts=[("statistic", "The treated group had a mean score of 5.20 (N = 10) on the integer scale.")],
    )[0]
    session = client.app.state.Session()
    try:
        for index in range(3):
            name = f"fp-consensus-{index}"
            make_user(client, name)
            _store_legacy_na(
                session,
                login=name,
                item_id=item_id,
                reason=f"consensus reason {index}",
                model=confirm_model(index),
            )
        make_user(client, "fp-quiet")
        _store_submission(
            session,
            login="fp-quiet",
            item_id=quiet_id,
            extraction=GRIM,
            quote="The treated group had a mean score of 5.20 (N = 10) on the integer scale.",
            label="consistent",
            fingerprint_value=fingerprint(GRIM, "statistic"),
            model=confirm_model(0),
            evidence=GRIM,
        )
        session.commit()
        assert session.get(Item, item_id).confirmed_at is None
        monkeypatch.setattr(
            "publicpapers.jobs.consensus.consensus_paper_ids",
            lambda session, since: [],
        )
        run_consensus(session, client.app.state.storage, client.app.state.settings, full=False)
        session.expire_all()
        item = session.get(Item, item_id)
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/fp-consensus"))
        quiet = session.get(Item, quiet_id)
        stored = list(session.scalars(select(Submission).where(Submission.item_id == item_id)))
        assert {row.fingerprint for row in stored} == {canonical_not_applicable_fingerprint()}
        assert item.confirmed_at is not None
        assert item.confirmed_label == "not_applicable"
        assert item.confirmed_fingerprint == canonical_not_applicable_fingerprint()
        assert paper.confirmed_at is not None
        assert quiet.confirmed_at is None
        again = backfill_normalized_fingerprints(session)
        assert again == set()
    finally:
        session.close()


def _store_reference_submission(
    session,
    *,
    login: str,
    item_id: str,
    label: str,
    fingerprint_value: str,
    model: str,
) -> Submission:
    extraction = {
        "check": "reference",
        "title": "Example study",
        "authors": ["Smith J"],
        "year": 2018,
    }
    return _store_submission(
        session,
        login=login,
        item_id=item_id,
        extraction=extraction,
        quote=REFERENCE,
        label=label,
        fingerprint_value=fingerprint_value,
        model=model,
        evidence=extraction,
    )


def test_consensus_recomputes_unconfirmed_mixed_label_items(client, monkeypatch):
    client.app.state.settings.clean_pass_weight = 3
    client.app.state.settings.flag_weight = 5
    item_id = add_paper(
        client,
        doi="10.9/mixed-label",
        field="biology",
        texts=[("reference", REFERENCE)],
    )[0]
    fingerprint_value = "ab" * 32
    session = client.app.state.Session()
    try:
        for index in range(6):
            name = f"mixed-clean-{index}"
            make_user(client, name)
            _store_reference_submission(
                session,
                login=name,
                item_id=item_id,
                label="consistent",
                fingerprint_value=fingerprint_value,
                model=confirm_model(index),
            )
        make_user(client, "mixed-dissent")
        _store_reference_submission(
            session,
            login="mixed-dissent",
            item_id=item_id,
            label="reference_unresolved",
            fingerprint_value=fingerprint_value,
            model="grok-3",
        )
        session.commit()
        item = session.get(Item, item_id)
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/mixed-label"))
        assert item.confirmed_at is None
        paper_ids = mixed_label_unconfirmed_paper_ids(session, batch_size=1)
        assert paper.id in paper_ids
        monkeypatch.setattr(
            "publicpapers.jobs.consensus.consensus_paper_ids",
            lambda session, since: [],
        )
        run_consensus(session, client.app.state.storage, client.app.state.settings, full=False)
        session.expire_all()
        item = session.get(Item, item_id)
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/mixed-label"))
        assert item.confirmed_at is not None
        assert item.confirmed_label == "consistent"
        assert item.confirmed_fingerprint == canonical_reference_fingerprint()
        assert item.supporter_count == 6
        dissent = session.scalar(
            select(Contributor).where(Contributor.github_login == "mixed-dissent")
        )
        assert dissent.id not in (item.confirmed_contributor_ids or [])
        assert paper.confirmed_at is not None
        assert mixed_label_unconfirmed_paper_ids(session) == []
    finally:
        session.close()


def test_mixed_label_scan_ignores_items_already_confirmed(client):
    item_id = add_paper(
        client,
        doi="10.9/mixed-confirmed",
        field="biology",
        texts=[("reference", REFERENCE)],
    )[0]
    session = client.app.state.Session()
    try:
        make_user(client, "mixed-confirmed")
        _store_reference_submission(
            session,
            login="mixed-confirmed",
            item_id=item_id,
            label="consistent",
            fingerprint_value="cd" * 32,
            model=confirm_model(0),
        )
        item = session.get(Item, item_id)
        item.confirmed_at = utcnow()
        item.confirmed_label = "consistent"
        session.commit()
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/mixed-confirmed"))
        assert paper.id not in mixed_label_unconfirmed_paper_ids(session)
    finally:
        session.close()


def test_recompute_after_backfill_uses_the_rewritten_fingerprint(client):
    client.app.state.settings.clean_pass_weight = 3
    item_id = add_paper(
        client,
        doi="10.9/fp-recompute",
        field="biology",
        texts=[("table", TABLE)],
    )[0]
    session = client.app.state.Session()
    try:
        for index in range(3):
            name = f"fp-recompute-{index}"
            make_user(client, name)
            _store_legacy_na(
                session,
                login=name,
                item_id=item_id,
                reason=f"recompute reason {index}",
                model=confirm_model(index),
            )
        session.commit()
        changed = backfill_normalized_fingerprints(session, batch_size=2)
        session.commit()
        assert changed == {item_id}
        recompute_item(
            session,
            client.app.state.storage,
            session.get(Item, item_id),
            client.app.state.settings,
        )
        session.commit()
        item = session.get(Item, item_id)
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/fp-recompute"))
        assert item.confirmed_fingerprint == canonical_not_applicable_fingerprint()
        assert paper.confirmed_at is not None
    finally:
        session.close()
