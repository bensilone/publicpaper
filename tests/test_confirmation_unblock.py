"""Assignment skips confirmed items, near-complete studies, and fingerprint aliases."""

from __future__ import annotations

import hashlib
import json
import threading

import pytest
from sqlalchemy import select

from publicpapers.checks.pvalues import canonical_test_name, pvalue_result
from publicpapers.fingerprint import fingerprint
from publicpapers.fingerprint_recompute import (
    apply_fingerprint_normalization_batched,
    preview_fingerprint_normalization,
)
from publicpapers.models import Contributor, Item, Lease, Submission
from publicpapers.service import (
    _contributor_advisory_key,
    canonical_not_applicable_fingerprint,
    consensus_fingerprint,
    new_id,
    utcnow,
)
from tests.test_api import MEAN_OK, add_paper, auth, confirm_model, make_user
from tests.test_frontier import _draw, _submit
from tests.test_hardening import _store_submission

REFERENCE = "Jane Doe. Sleep and serotonin in healthy adults. 2014."
PVALUE_QUOTE = "The contrast was chi-square(1) = 3.84, p = 0.05."
CODE_NA = {
    "check": "code_consistency",
    "verdict": "not_applicable",
    "explanation": "The pinned record has no code that states this.",
}
GENERIC_NA = {"check": "not_applicable", "reason": "no n or df printed"}


def _legacy_pvalue_fingerprint(extraction: dict) -> str:
    payload = {
        "check": "pvalue",
        "test": str(extraction.get("test") or "").strip().lower(),
        "statistic": extraction.get("statistic"),
        "p": extraction.get("p"),
        "comparison": str(extraction.get("comparison") or "="),
        "tails": extraction.get("tails", 2),
    }
    if extraction.get("df") is not None:
        payload["df"] = extraction.get("df") if isinstance(extraction.get("df"), str) else str(extraction.get("df"))
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def test_canonical_aliases_and_not_applicable_fingerprints_match():
    assert canonical_test_name("chi2") == "chi_square"
    assert canonical_test_name("chi-squared") == "chi_square"
    assert canonical_test_name("χ²") == "chi_square"
    assert canonical_test_name("t_test") == "t"
    assert canonical_test_name("student_t") == "t"
    assert canonical_test_name("f_test") == "f"
    assert canonical_test_name("anova") == "f"
    assert canonical_test_name("pearson") == "r"
    left = {
        "check": "pvalue",
        "test": "chi2",
        "statistic": "3.84",
        "df": 1,
        "p": "0.05",
        "comparison": "=",
    }
    right = {**left, "test": "chi_square", "tails": 1}
    assert fingerprint(left, "statistic") == fingerprint(right, "statistic")
    assert fingerprint(CODE_NA, "code_consistency") == fingerprint(GENERIC_NA, "statistic")
    assert fingerprint(CODE_NA, "code_consistency") == canonical_not_applicable_fingerprint()
    label, _evidence = pvalue_result({**left, "test": "χ²"})
    assert label in {"consistent", "p_value_mismatch", "significance_threshold_mismatch"}


def test_confirmed_item_is_not_assigned_and_late_submission_is_accepted(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    settings.test_item_rate = 0
    items = add_paper(
        client,
        doi="10.9/skip-confirmed",
        field="biology",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_OK + " Open.")],
    )
    make_user(client, "late-holder")
    assigned = client.post("/api/assignments", headers=auth("late-holder"), json={})
    assert assigned.status_code == 200, assigned.text
    held_id = assigned.json()["item"]["id"]
    submitted = client.post(
        "/api/submissions",
        headers=auth("late-holder"),
        json={
            "lease_id": assigned.json()["lease_id"],
            "model": "test-model",
            "quote": MEAN_OK if held_id == items[0] else MEAN_OK + " Open.",
            "extraction": {"check": "grim", "mean": "5.20", "n": 10},
            "label": "consistent",
        },
    )
    assert submitted.status_code == 200, submitted.text
    session = client.app.state.Session()
    try:
        held = session.get(Item, held_id)
        held.confirmed_at = utcnow()
        held.confirmed_label = "consistent"
        session.commit()
    finally:
        session.close()
    make_user(client, "skip-confirmed")
    drawn = {_draw(client, "skip-confirmed")["id"] for _ in range(6)}
    confirmed = held_id
    open_id = items[0] if items[1] == confirmed else items[1]
    assert confirmed not in drawn
    assert drawn == {open_id}


def test_hidden_tests_still_draw_when_public_items_are_confirmed(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.test_item_rate = 1.0
    settings.calibration_tests = 3
    item_id = add_paper(
        client,
        doi="10.9/hidden-still",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        item.confirmed_at = utcnow()
        item.confirmed_label = "consistent"
        session.commit()
        hidden_ids = set(session.scalars(select(Item.id).where(Item.is_hidden_test.is_(True))))
    finally:
        session.close()
    make_user(client, "hidden-reader", calibrated=False)
    drawn = client.post("/api/assignments", headers=auth("hidden-reader"), json={})
    assert drawn.status_code == 200, drawn.text
    assert drawn.json()["item"]["id"] in hidden_ids


def test_near_complete_study_prefers_untouched_references(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    settings.active_frontier_size = 25
    leftover = add_paper(
        client,
        doi="10.9/refs-left",
        field="biology",
        texts=[
            ("statistic", MEAN_OK),
            ("reference", REFERENCE),
            ("reference", "John Smith. Another cited work. 2012."),
        ],
    )
    disputed = add_paper(
        client,
        doi="10.9/disputed-stat",
        field="biology",
        texts=[("statistic", MEAN_OK + " Disputed."), ("statistic", MEAN_OK + " Other.")],
    )
    make_user(client, "near-seed")
    _submit(client, "near-seed", leftover[0])
    _submit(client, "near-seed", disputed[0])
    session = client.app.state.Session()
    try:
        item = session.get(Item, leftover[0])
        item.confirmed_at = utcnow()
        item.confirmed_label = "consistent"
        session.commit()
    finally:
        session.close()
    make_user(client, "near-reader")
    drawn = [_draw(client, "near-reader")["id"] for _ in range(8)]
    assert set(drawn) <= {leftover[1], leftover[2]}
    assert disputed[0] not in drawn


def _release_cannot_process(client, login: str, item_id: str) -> None:
    make_user(client, login)
    session = client.app.state.Session()
    try:
        person = session.scalar(select(Contributor).where(Contributor.github_login == login))
        session.add(
            Lease(
                id=new_id(),
                contributor_id=person.id,
                item_id=item_id,
                created_at=utcnow(),
                expires_at=utcnow(),
                released_at=utcnow(),
                release_reason="cannot_process",
            )
        )
        session.commit()
    finally:
        session.close()


def test_unprocessable_references_are_not_boosted(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    settings.active_frontier_size = 25
    leftover = add_paper(
        client,
        doi="10.9/blocked-refs",
        field="biology",
        texts=[
            ("statistic", MEAN_OK),
            ("reference", REFERENCE),
            ("reference", "John Smith. Another cited work. 2012."),
        ],
    )
    disputed = add_paper(
        client,
        doi="10.9/open-stat",
        field="biology",
        texts=[("statistic", MEAN_OK + " Disputed."), ("statistic", MEAN_OK + " Other.")],
    )
    make_user(client, "block-seed")
    _submit(client, "block-seed", leftover[0])
    _submit(client, "block-seed", disputed[0])
    session = client.app.state.Session()
    try:
        item = session.get(Item, leftover[0])
        item.confirmed_at = utcnow()
        item.confirmed_label = "consistent"
        session.commit()
    finally:
        session.close()
    for item_id in leftover[1:]:
        _release_cannot_process(client, f"block-a-{item_id[:8]}", item_id)
        _release_cannot_process(client, f"block-b-{item_id[:8]}", item_id)
    make_user(client, "block-reader")
    drawn = {_draw(client, "block-reader")["id"] for _ in range(8)}
    assert leftover[1] not in drawn
    assert leftover[2] not in drawn
    assert disputed[0] in drawn


def test_alias_and_code_na_fingerprints_confirm_after_recompute(client):
    item_ids = add_paper(
        client,
        doi="10.9/alias-confirm",
        field="biology",
        texts=[("statistic", PVALUE_QUOTE)],
    )
    chi_a = {
        "check": "pvalue",
        "test": "chi2",
        "statistic": "3.84",
        "df": 1,
        "p": "0.05",
        "comparison": "=",
        "tails": 1,
    }
    chi_b = {**chi_a, "test": "chi_square"}
    names = [f"alias-{index}" for index in range(5)]
    for name in names:
        make_user(client, name)
    session = client.app.state.Session()
    try:
        pairs = [(names[index], chi_a if index % 2 == 0 else chi_b) for index in range(5)]
        for index, (login, extraction) in enumerate(pairs):
            _store_submission(
                session,
                login=login,
                item_id=item_ids[0],
                extraction=extraction,
                quote=PVALUE_QUOTE,
                label="consistent",
                fingerprint_value=_legacy_pvalue_fingerprint(extraction),
                model=confirm_model(index),
            )
        session.commit()
        stored = list(session.scalars(select(Submission).where(Submission.item_id == item_ids[0])))
        assert len({row.fingerprint for row in stored}) == 2
        assert len({consensus_fingerprint(row) for row in stored}) == 1
        preview = preview_fingerprint_normalization(
            session, client.app.state.storage, client.app.state.settings
        )
        session.rollback()
        assert preview["dry_run"] is True
        item = session.get(Item, item_ids[0])
        assert item.confirmed_at is None
        result = apply_fingerprint_normalization_batched(
            session,
            client.app.state.storage,
            client.app.state.settings,
            batch_size=1,
            sleep_seconds=0,
        )
        session.commit()
        item = session.get(Item, item_ids[0])
        assert item.confirmed_at is not None
        assert item.confirmed_label == "consistent"
        again = apply_fingerprint_normalization_batched(
            session,
            client.app.state.storage,
            client.app.state.settings,
            batch_size=1,
            sleep_seconds=0,
        )
        session.commit()
        assert again["submissions_rewritten"] == 0
        assert result["items_confirmed"] >= 1
    finally:
        session.close()


def test_code_na_agrees_with_generic_not_applicable(client):
    item_ids = add_paper(
        client,
        doi="10.9/code-na-agree",
        field="biology",
        texts=[("code_consistency", "The model uses 12 parameters.")],
    )
    names = [f"code-na-{index}" for index in range(5)]
    for name in names:
        make_user(client, name)
    session = client.app.state.Session()
    try:
        for index, login in enumerate(names):
            extraction = CODE_NA if index < 3 else GENERIC_NA
            digest = canonical_not_applicable_fingerprint()
            if index < 3:
                digest = hashlib.sha256(
                    json.dumps(
                        {"check": "code_consistency", "verdict": "not_applicable"},
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest()
            _store_submission(
                session,
                login=login,
                item_id=item_ids[0],
                extraction=extraction,
                quote="The model uses 12 parameters.",
                label="not_applicable",
                fingerprint_value=digest,
                model=confirm_model(index),
            )
        session.commit()
        apply_fingerprint_normalization_batched(
            session,
            client.app.state.storage,
            client.app.state.settings,
            batch_size=2,
            sleep_seconds=0,
        )
        session.commit()
        item = session.get(Item, item_ids[0])
        assert item.confirmed_at is not None
        assert item.confirmed_label == "not_applicable"
    finally:
        session.close()


def test_normalize_fingerprints_dry_run_lists_lost_confirmation(client):
    item_ids = add_paper(
        client,
        doi="10.9/lose-confirm",
        field="biology",
        texts=[("statistic", PVALUE_QUOTE)],
    )
    make_user(client, "lose-a")
    make_user(client, "lose-b")
    extraction = {
        "check": "pvalue",
        "test": "chi2",
        "statistic": "3.84",
        "df": 1,
        "p": "0.05",
        "comparison": "=",
        "tails": 1,
    }
    session = client.app.state.Session()
    try:
        for index, login in enumerate(("lose-a", "lose-b")):
            _store_submission(
                session,
                login=login,
                item_id=item_ids[0],
                extraction=extraction,
                quote=PVALUE_QUOTE,
                label="consistent",
                fingerprint_value=_legacy_pvalue_fingerprint(extraction),
                model=confirm_model(index),
            )
        item = session.get(Item, item_ids[0])
        item.confirmed_at = utcnow()
        item.confirmed_label = "consistent"
        session.commit()
        preview = preview_fingerprint_normalization(
            session, client.app.state.storage, client.app.state.settings
        )
        session.rollback()
        stored = session.get(Item, item_ids[0])
        assert stored.confirmed_at is not None
        assert item_ids[0] in preview["lost_confirmation_ids"]
        assert preview["dry_run"] is True
        assert preview["submissions_rewritten"] == 2
    finally:
        session.close()


def test_normalize_fingerprints_skips_stale_and_discovery_items(client):
    stale_id = add_paper(
        client,
        doi="10.9/stale-confirm",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    names = [f"stale-{index}" for index in range(5)]
    for name in names:
        make_user(client, name)
    session = client.app.state.Session()
    try:
        for index, login in enumerate(names):
            _store_submission(
                session,
                login=login,
                item_id=stale_id,
                extraction={"check": "grim", "mean": "5.20", "n": 10},
                quote=MEAN_OK,
                label="consistent",
                fingerprint_value=fingerprint({"check": "grim", "mean": "5.20", "n": 10}, "statistic"),
                model=confirm_model(index),
            )
        session.commit()
        preview = preview_fingerprint_normalization(
            session, client.app.state.storage, client.app.state.settings
        )
        session.rollback()
        assert stale_id not in preview["gained_confirmation_ids"]
        assert preview["items_recomputed"] == 0
        stored = session.get(Item, stale_id)
        assert stored.confirmed_at is None
    finally:
        session.close()


def test_assignment_and_submission_do_not_lock_the_contributor_row(client):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("row locks are a postgres behavior")
    item_id = add_paper(
        client,
        doi="10.9/no-row-lock",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    make_user(client, "no-row-lock")
    client.put(
        "/api/me/preferences",
        headers=auth("no-row-lock"),
        json={"fields": ["biology"], "recency": "any"},
    )
    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    from sqlalchemy import event

    event.listen(engine, "before_cursor_execute", before)
    try:
        assigned = client.post("/api/assignments", headers=auth("no-row-lock"), json={})
        assert assigned.status_code == 200, assigned.text
        submitted = client.post(
            "/api/submissions",
            headers=auth("no-row-lock"),
            json={
                "lease_id": assigned.json()["lease_id"],
                "model": "test-model",
                "quote": MEAN_OK,
                "extraction": {"check": "grim", "mean": "5.20", "n": 10},
                "label": "consistent",
            },
        )
        assert submitted.status_code == 200, submitted.text
    finally:
        event.remove(engine, "before_cursor_execute", before)
    locked = [
        statement
        for statement in seen
        if "FOR UPDATE" in statement.upper() and "contributors" in statement.lower()
    ]
    assert locked == []
    assert any("pg_advisory_xact_lock" in statement for statement in seen)
    assert item_id


def test_concurrent_assignments_respect_the_lease_cap(client):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("concurrency checks run on postgres")
    texts = [("statistic", MEAN_OK + f" {index}.") for index in range(8)]
    add_paper(client, doi="10.9/lease-race", field="biology", texts=texts)
    make_user(client, "lease-race")
    client.put(
        "/api/me/preferences",
        headers=auth("lease-race"),
        json={"fields": ["biology"], "recency": "any", "kinds": ["statistic"]},
    )
    client.app.state.settings.max_parallel_leases = 2
    results: list[int] = []

    def worker():
        response = client.post("/api/assignments", headers=auth("lease-race"), json={})
        results.append(response.status_code)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert results.count(200) == 2
    assert results.count(429) == 2
    session = client.app.state.Session()
    try:
        person = session.scalar(select(Contributor).where(Contributor.github_login == "lease-race"))
        open_leases = list(
            session.scalars(
                select(Lease).where(
                    Lease.contributor_id == person.id,
                    Lease.submitted_at.is_(None),
                    Lease.released_at.is_(None),
                )
            )
        )
        assert len(open_leases) == 2
        assert _contributor_advisory_key(person.id) != 0
    finally:
        session.close()
