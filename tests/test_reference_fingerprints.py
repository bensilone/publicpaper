"""Reference items fingerprint as one printed bibliography entry."""

import hashlib
import json

from sqlalchemy import select

from publicpapers.checks.references import ResolvedWork
from publicpapers.fingerprint import canonical_reference_citation, fingerprint
from publicpapers.jobs.consensus import run_consensus
from publicpapers.labels import CONSISTENT, NOT_APPLICABLE, REFERENCE_METADATA_MISMATCH, REFERENCE_UNRESOLVED
from publicpapers.models import Item, Paper, Submission
from publicpapers.resolver import FixedResolver
from publicpapers.service import (
    backfill_normalized_fingerprints,
    canonical_reference_fingerprint,
    recompute_item,
)
from tests.test_api import add_paper, confirm_model, lease_and_submit, make_user
from tests.test_hardening import _store_submission

WEB = (
    "ALZFORUM. Stockholm. Could a Whiff of NAP Nip Brain Inflammation in the Bud? "
    "Alzforum. 2025. https://www.alzforum.org/news/conference-coverage/"
    "could-whiff-nap-nip-brain-inflammation-bud"
)
JOURNAL = (
    "Doe J, Roe A. Sleep and serotonin in healthy adults. Journal of Sleep. 2014. "
    "doi:10.5555/sleep"
)
JOURNAL_WORK = ResolvedWork(
    found=True,
    doi="10.5555/sleep",
    title="Sleep and serotonin in healthy adults",
    authors=["Jane Doe", "Alan Roe"],
    year=2014,
    source="crossref",
)


def _legacy_reference_fingerprint(extraction: dict) -> str:
    payload = canonical_reference_citation(extraction)
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def _use_launch_bars(client) -> None:
    client.app.state.settings.clean_pass_weight = 3
    client.app.state.settings.flag_weight = 4


def test_reference_parses_share_one_fingerprint():
    parses = [
        {
            "check": "reference",
            "title": "Stockholm. Could a Whiff of NAP Nip Brain Inflammation in the Bud?",
        },
        {
            "check": "reference",
            "title": "Could a Whiff of NAP Nip Brain Inflammation in the Bud?",
            "year": 2025,
        },
        {
            "check": "reference",
            "title": "Could a Whiff of NAP Nip Brain Inflammation in the Bud?",
        },
        {
            "check": "reference",
            "title": "Sleep and serotonin in healthy adults",
            "authors": ["Jane Doe", "Alan Roe"],
            "year": 2014,
            "doi": "10.5555/sleep",
        },
        {
            "check": "reference",
            "title": "Sleep and serotonin in healthy adults.",
            "authors": ["Doe, Jane", "Roe A"],
            "year": "2014",
            "doi": "https://doi.org/10.5555/sleep",
        },
    ]
    digest = canonical_reference_fingerprint()
    assert {fingerprint(row, "reference") for row in parses} == {digest}
    assert fingerprint({"check": "grim", "mean": "5.20", "n": 10}, "statistic") != digest
    left = canonical_reference_citation(parses[3])
    right = canonical_reference_citation(parses[4])
    assert left["doi"] == right["doi"]
    assert left["title"] != parses[0]["title"]


def test_unanimous_unresolved_web_citation_confirms_across_parses(client):
    _use_launch_bars(client)
    client.app.state.resolver = FixedResolver(ResolvedWork(found=False))
    item_id = add_paper(
        client,
        doi="10.9/ref-unresolved-split",
        field="biology",
        texts=[("reference", WEB)],
    )[0]
    parses = [
        {
            "check": "reference",
            "title": "Stockholm. Could a Whiff of NAP Nip Brain Inflammation in the Bud?",
        },
        {
            "check": "reference",
            "title": "Could a Whiff of NAP Nip Brain Inflammation in the Bud?",
            "year": 2025,
        },
        {
            "check": "reference",
            "title": "Could a Whiff of NAP Nip Brain Inflammation in the Bud?",
        },
        {
            "check": "reference",
            "title": "Stockholm. Could a Whiff of NAP Nip Brain Inflammation in the Bud?",
            "year": "2025",
        },
        {
            "check": "reference",
            "title": "Could a Whiff of NAP Nip Brain Inflammation in the Bud?",
            "authors": ["ALZFORUM"],
        },
    ]
    assert len({_legacy_reference_fingerprint(row) for row in parses}) > 1
    for index, extraction in enumerate(parses):
        name = f"ref-unresolved-{index}"
        make_user(client, name)
        response = lease_and_submit(
            client,
            name,
            item_id,
            extraction,
            WEB,
            label=REFERENCE_UNRESOLVED,
            model=confirm_model(index),
        )
        assert response.status_code == 200, response.text
        assert response.json()["outcome"] == NOT_APPLICABLE

    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/ref-unresolved-split"))
        stored = list(session.scalars(select(Submission).where(Submission.item_id == item_id)))
        assert {row.fingerprint for row in stored} == {canonical_reference_fingerprint()}
        assert item.confirmed_at is not None
        assert item.confirmed_label == NOT_APPLICABLE
        assert item.confirmed_fingerprint == canonical_reference_fingerprint()
        assert item.supporter_count == 5
        assert paper.confirmed_at is not None
    finally:
        session.close()


def test_unanimous_consistent_reference_confirms_across_formatting(client):
    _use_launch_bars(client)
    client.app.state.resolver = FixedResolver(JOURNAL_WORK)
    item_id = add_paper(
        client,
        doi="10.9/ref-consistent-split",
        field="biology",
        texts=[("reference", JOURNAL)],
    )[0]
    parses = [
        {
            "check": "reference",
            "title": "Sleep and serotonin in healthy adults",
            "authors": ["Jane Doe", "Alan Roe"],
            "year": 2014,
            "doi": "10.5555/sleep",
        },
        {
            "check": "reference",
            "title": "Sleep and serotonin in healthy adults.",
            "authors": ["Doe, Jane", "Roe, Alan"],
            "year": "2014",
        },
        {
            "check": "reference",
            "title": "Sleep and serotonin in healthy adults",
            "authors": ["Doe J", "Roe A"],
            "doi": "doi:10.5555/sleep",
        },
    ]
    assert len({_legacy_reference_fingerprint(row) for row in parses}) > 1
    for index, extraction in enumerate(parses):
        name = f"ref-consistent-{index}"
        make_user(client, name)
        response = lease_and_submit(
            client,
            name,
            item_id,
            extraction,
            JOURNAL,
            label=CONSISTENT,
            model=confirm_model(index),
        )
        assert response.status_code == 200, response.text
        assert response.json()["outcome"] == CONSISTENT

    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/ref-consistent-split"))
        stored = list(session.scalars(select(Submission).where(Submission.item_id == item_id)))
        assert {row.fingerprint for row in stored} == {canonical_reference_fingerprint()}
        assert item.confirmed_at is not None
        assert item.confirmed_label == CONSISTENT
        assert item.supporter_count == 3
        assert paper.confirmed_at is not None
    finally:
        session.close()


def test_disagreeing_reference_labels_stay_in_separate_groups(client):
    _use_launch_bars(client)
    item_id = add_paper(
        client,
        doi="10.9/ref-label-split",
        field="biology",
        texts=[("reference", JOURNAL)],
    )[0]
    consistent = {
        "check": "reference",
        "title": "Sleep and serotonin in healthy adults",
        "authors": ["Jane Doe", "Alan Roe"],
        "year": 2014,
        "doi": "10.5555/sleep",
    }
    unresolved = {
        "check": "reference",
        "title": "Sleep and serotonin in healthy adults.",
        "authors": ["Doe J"],
        "year": 2014,
    }
    session = client.app.state.Session()
    try:
        for index in range(3):
            name = f"ref-label-clean-{index}"
            make_user(client, name)
            _store_submission(
                session,
                login=name,
                item_id=item_id,
                extraction=consistent,
                quote=JOURNAL,
                label=CONSISTENT,
                fingerprint_value=_legacy_reference_fingerprint(consistent),
                model=confirm_model(index),
                evidence=consistent,
            )
        for index in range(3):
            name = f"ref-label-flag-{index}"
            make_user(client, name)
            _store_submission(
                session,
                login=name,
                item_id=item_id,
                extraction=unresolved,
                quote=JOURNAL,
                label=REFERENCE_UNRESOLVED,
                fingerprint_value=_legacy_reference_fingerprint(unresolved),
                model=confirm_model(index),
                evidence=unresolved,
            )
        session.commit()
        changed = backfill_normalized_fingerprints(session, batch_size=2)
        session.commit()
        assert item_id in changed
        stored = list(session.scalars(select(Submission).where(Submission.item_id == item_id)))
        assert {row.fingerprint for row in stored} == {canonical_reference_fingerprint()}
        assert {row.server_label for row in stored} == {CONSISTENT, REFERENCE_UNRESOLVED}
        recompute_item(
            session,
            client.app.state.storage,
            session.get(Item, item_id),
            client.app.state.settings,
        )
        session.commit()
        item = session.get(Item, item_id)
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/ref-label-split"))
        assert item.confirmed_at is None
        assert paper.confirmed_at is None
    finally:
        session.close()

    mismatch_id = add_paper(
        client,
        doi="10.9/ref-label-mismatch",
        field="biology",
        texts=[("reference", JOURNAL)],
    )[0]
    session = client.app.state.Session()
    try:
        for index in range(5):
            name = f"ref-mismatch-{index}"
            make_user(client, name)
            extraction = consistent if index % 2 == 0 else unresolved
            _store_submission(
                session,
                login=name,
                item_id=mismatch_id,
                extraction=extraction,
                quote=JOURNAL,
                label=REFERENCE_METADATA_MISMATCH,
                fingerprint_value=_legacy_reference_fingerprint(extraction),
                model=confirm_model(index),
                evidence=extraction,
            )
        make_user(client, "ref-mismatch-clean")
        _store_submission(
            session,
            login="ref-mismatch-clean",
            item_id=mismatch_id,
            extraction=consistent,
            quote=JOURNAL,
            label=CONSISTENT,
            fingerprint_value=_legacy_reference_fingerprint(consistent),
            model="grok-3",
            evidence=consistent,
        )
        session.commit()
        backfill_normalized_fingerprints(session)
        session.commit()
        recompute_item(
            session,
            client.app.state.storage,
            session.get(Item, mismatch_id),
            client.app.state.settings,
        )
        session.commit()
        item = session.get(Item, mismatch_id)
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/ref-label-mismatch"))
        assert item.confirmed_at is not None
        assert item.confirmed_label == REFERENCE_METADATA_MISMATCH
        assert item.supporter_count == 5
        assert paper.confirmed_at is not None
    finally:
        session.close()


def test_backfill_rewrites_legacy_reference_fingerprints_and_confirms(client, monkeypatch):
    _use_launch_bars(client)
    item_id = add_paper(
        client,
        doi="10.9/ref-backfill",
        field="biology",
        texts=[("reference", WEB)],
    )[0]
    parses = [
        {
            "check": "reference",
            "title": "Stockholm. Could a Whiff of NAP Nip Brain Inflammation in the Bud?",
        },
        {
            "check": "reference",
            "title": "Could a Whiff of NAP Nip Brain Inflammation in the Bud?",
            "year": 2025,
        },
        {
            "check": "reference",
            "title": "Could a Whiff of NAP Nip Brain Inflammation in the Bud?",
        },
        {
            "check": "reference",
            "title": "Stockholm. Could a Whiff of NAP Nip Brain Inflammation in the Bud?",
            "year": 2025,
        },
        {
            "check": "reference",
            "title": "Could a Whiff of NAP Nip Brain Inflammation in the Bud?",
            "authors": ["ALZFORUM"],
            "year": "2025",
        },
    ]
    legacy = [_legacy_reference_fingerprint(row) for row in parses]
    assert len(set(legacy)) > 1
    session = client.app.state.Session()
    try:
        for index, extraction in enumerate(parses):
            name = f"ref-backfill-{index}"
            make_user(client, name)
            _store_submission(
                session,
                login=name,
                item_id=item_id,
                extraction=extraction,
                quote=WEB,
                label=REFERENCE_UNRESOLVED,
                fingerprint_value=legacy[index],
                model=confirm_model(index),
                evidence=extraction,
            )
        session.commit()
        item = session.get(Item, item_id)
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/ref-backfill"))
        assert item.confirmed_at is None
        stored = list(session.scalars(select(Submission).where(Submission.item_id == item_id)))
        assert {row.fingerprint for row in stored} == set(legacy)
        monkeypatch.setattr(
            "publicpapers.jobs.consensus.consensus_paper_ids",
            lambda session, since: [],
        )
        run_consensus(session, client.app.state.storage, client.app.state.settings, full=False)
        session.expire_all()
        item = session.get(Item, item_id)
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/ref-backfill"))
        assert item.confirmed_at is not None
        assert item.confirmed_label == REFERENCE_UNRESOLVED
        assert item.confirmed_fingerprint == canonical_reference_fingerprint()
        assert paper.confirmed_at is not None
        stored = list(session.scalars(select(Submission).where(Submission.item_id == item_id)))
        assert {row.fingerprint for row in stored} == {canonical_reference_fingerprint()}
        assert backfill_normalized_fingerprints(session, batch_size=2) == set()
    finally:
        session.close()


def test_backfill_skips_canonical_reference_fingerprints(client):
    item_id = add_paper(
        client,
        doi="10.9/ref-skip",
        field="biology",
        texts=[("reference", JOURNAL)],
    )[0]
    extraction = {
        "check": "reference",
        "title": "Sleep and serotonin in healthy adults",
        "authors": ["Jane Doe"],
        "year": 2014,
        "doi": "10.5555/sleep",
    }
    session = client.app.state.Session()
    try:
        make_user(client, "ref-skip")
        _store_submission(
            session,
            login="ref-skip",
            item_id=item_id,
            extraction=extraction,
            quote=JOURNAL,
            label=CONSISTENT,
            fingerprint_value=canonical_reference_fingerprint(),
            model=confirm_model(0),
            evidence=extraction,
        )
        session.commit()
        before = {
            row.id: (row.fingerprint, row.touched_at)
            for row in session.scalars(select(Submission).where(Submission.item_id == item_id))
        }
        assert backfill_normalized_fingerprints(session, batch_size=1) == set()
        session.commit()
        after = {
            row.id: (row.fingerprint, row.touched_at)
            for row in session.scalars(select(Submission).where(Submission.item_id == item_id))
        }
        assert after == before
    finally:
        session.close()
