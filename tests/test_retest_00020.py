"""PR #21 retest: ratio p tests, voids, reopen, encoding, and fractional df."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.runner import run_check
from publicpapers.models import Contributor, Item, Lease, Submission
from publicpapers.service import (
    REOPEN_VOID_REASON,
    backfill_void_reasons,
    new_id,
    pool_block_reason,
    reopen_for_resubmission,
    restore_voided_submissions,
    submission_outcome,
    utcnow,
    void_submission,
)
from publicpapers.textrepair import repair_text
from tests.test_api import add_paper, auth, make_user

RATIO = {
    "check": "ratio_ci",
    "location": "Table 4",
    "ratio": "OR",
    "estimate": "2.00",
    "ci_low": "1.00",
    "ci_high": "4.00",
    "p": "0.80",
}
RATIO_TEXT = "Table 4. OR 2.00 (1.00 to 4.00), p 0.80."


def _run_ratio(extra: dict | None = None, quote: str | None = None):
    payload = dict(RATIO)
    if extra:
        payload.update(extra)
    normalized = normalize_extraction(payload, "table")
    return run_check(normalized, item_kind="table", quote=quote)


def test_ratio_p_is_not_inconsistent_when_the_test_is_not_wald():
    label, evidence = _run_ratio({"p_method": "chi2"})
    assert label == "consistent"
    assert evidence["p_part"] == "not_applicable"
    assert evidence["p_reason"] == "p_method_chi2"
    assert "p_recomputed" not in evidence
    omitted, omitted_evidence = _run_ratio()
    assert omitted == "consistent"
    assert omitted_evidence["p_reason"] == "p_test_not_stated"
    named, named_evidence = _run_ratio(quote="Table 4. Yates chi-square p 0.80. OR 2.00 (1.00 to 4.00).")
    assert named == "consistent"
    assert named_evidence["p_reason"] == "quote_names_a_different_test"


def test_ratio_p_is_compared_only_for_wald():
    bad, evidence = _run_ratio({"p_method": "wald"})
    assert bad == "inconsistent"
    assert "p" in evidence["summary"]
    quoted, _quoted_evidence = _run_ratio(quote="Table 4. Wald p 0.80. OR 2.00 (1.00 to 4.00).")
    assert quoted == "inconsistent"
    good, good_evidence = _run_ratio({"p": "0.050", "p_method": "wald"})
    assert good == "consistent"
    assert "p_recomputed" in good_evidence


def test_ratio_p_method_must_be_in_the_quote():
    data = normalize_extraction({**RATIO, "p_method": "chi2"}, "table")
    with pytest.raises(ExtractionError) as raised:
        from publicpapers.grounding import assert_grounded

        assert_grounded(data, RATIO_TEXT, RATIO_TEXT, "table")
    assert raised.value.code == "number_not_in_quote"
    quote = "Table 4. OR 2.00 (1.00 to 4.00). Yates chi-square p 0.80."
    assert_grounded(data, quote, quote, "table")


def test_reevaluate_drops_a_non_wald_p_mismatch(client):
    from publicpapers.service import reevaluate_submissions

    item_id = add_paper(client, doi="10.9/ratiop", field="biology", texts=[("table", RATIO_TEXT)])[0]
    make_user(client, "ratiop")
    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "ratiop"))
        lease = Lease(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item_id,
            created_at=utcnow(),
            expires_at=utcnow(),
            submitted_at=utcnow(),
        )
        session.add(lease)
        session.flush()
        submission = Submission(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item_id,
            lease_id=lease.id,
            model="old",
            quote=RATIO_TEXT,
            extraction=dict(RATIO),
            bot_label="inconsistent",
            server_label="inconsistent",
            server_evidence={"check": "ratio_ci", "consistent": False},
            fingerprint="old",
            created_at=utcnow(),
        )
        session.add(submission)
        session.commit()
        changed = reevaluate_submissions(session, client.app.state.storage, client.app.state.settings, check="all")
        session.commit()
        assert changed == 1
        stored = session.get(Submission, submission.id)
        assert stored.server_label == "consistent"
        assert stored.server_evidence["p_part"] == "not_applicable"
        again = reevaluate_submissions(session, client.app.state.storage, client.app.state.settings, check="all")
        assert again == 0
    finally:
        session.close()


def _store_void(session, contributor, item_id: str, quote: str, extraction: dict, submission_id: str | None = None):
    lease = Lease(
        id=new_id(),
        contributor_id=contributor.id,
        item_id=item_id,
        created_at=utcnow(),
        expires_at=utcnow(),
        submitted_at=utcnow(),
    )
    session.add(lease)
    session.flush()
    submission = Submission(
        id=submission_id or new_id(),
        contributor_id=contributor.id,
        item_id=item_id,
        lease_id=lease.id,
        model="old",
        quote=quote,
        extraction=extraction,
        bot_label="consistent",
        server_label="inconsistent",
        server_evidence={"check": extraction["check"]},
        fingerprint="old",
        created_at=utcnow(),
        voided_at=utcnow(),
        void_reason=None,
    )
    session.add(submission)
    session.flush()
    return submission


def test_legacy_voids_are_explained_and_restored_when_the_quote_repairs(client):
    text = "Table 5. r = 0.32, N = 80. * p < 0.05. The cell is marked ****."
    stars_id = add_paper(client, doi="10.9/legacy-stars", field="biology", texts=[("table", text)])[0]
    ratio_item = "Table 4. OR 2.00 (1.00 to 4.00), p 0.050."
    ratio_id = add_paper(client, doi="10.9/legacy-quote", field="biology", texts=[("table", ratio_item)])[0]
    make_user(client, "legacyvoid")
    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "legacyvoid"))
        stars = _store_void(
            session,
            contributor,
            stars_id,
            text,
            {
                "check": "sig_stars",
                "location": "Table 5",
                "stars": "****",
                "legend": {"*": "0.05"},
                "r": "0.32",
                "n": "80",
            },
        )
        quoted = _store_void(
            session,
            contributor,
            ratio_id,
            ratio_item.replace("Table ", "Table\u00c2 "),
            {
                "check": "ratio_ci",
                "location": "Table 4",
                "ratio": "OR",
                "estimate": "2.00",
                "ci_low": "1.00",
                "ci_high": "4.00",
                "p": "0.050",
            },
        )
        session.commit()
        found = dict(backfill_void_reasons(session, client.app.state.storage))
        assert found[stars.id] == "bad_stars"
        assert found[quoted.id] == "quote_not_in_source"
        restore_voided_submissions(session, client.app.state.storage, client.app.state.settings)
        session.commit()
        session.expire_all()
        assert session.get(Submission, stars.id).voided_at is None
        assert session.get(Submission, quoted.id).voided_at is None
        assert session.get(Submission, stars.id).void_reason is None
    finally:
        session.close()


def test_a_legacy_void_that_still_fails_keeps_the_backfilled_reason(client):
    text = "Table 4. OR 2.00 (1.00 to 4.00), p 0.050."
    item_id = add_paper(client, doi="10.9/legacy-keep", field="biology", texts=[("table", text)])[0]
    make_user(client, "legacykeep")
    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "legacykeep"))
        submission = _store_void(
            session,
            contributor,
            item_id,
            "This quote is not in the item at all.",
            {
                "check": "ratio_ci",
                "location": "Table 4",
                "ratio": "OR",
                "estimate": "2.00",
                "ci_low": "1.00",
                "ci_high": "4.00",
            },
        )
        session.commit()
        found = dict(backfill_void_reasons(session))
        assert found[submission.id] == "quote_not_in_source"
        restore_voided_submissions(session, client.app.state.storage, client.app.state.settings)
        session.commit()
        stored = session.get(Submission, submission.id)
        assert stored.voided_at is not None
        assert stored.void_reason == "quote_not_in_source"
    finally:
        session.close()


def test_reopen_voids_the_row_and_a_prefix_finds_it(client):
    text = "Table 4. OR 2.00 (1.00 to 4.00), p 0.050."
    item_id = add_paper(client, doi="10.9/reopen", field="biology", texts=[("table", text)])[0]
    make_user(client, "reopen20")
    posted = client.post(
        "/api/submissions",
        headers=auth("reopen20"),
        json={
            "lease_id": _lease(client, "reopen20", item_id),
            "model": "test-model",
            "quote": text,
            "extraction": {**RATIO, "p": "0.050"},
            "label": "consistent",
        },
    )
    assert posted.status_code == 200, posted.text
    submission_id = posted.json()["submission_id"]
    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "reopen20"))
        for suffix in ("1", "2"):
            session.add(
                Submission(
                    id=f"aaaa1111-0000-4000-8000-00000000000{suffix}",
                    contributor_id=contributor.id,
                    item_id=item_id,
                    lease_id=_lease_row(session, "reopen20", item_id).id,
                    model="old",
                    quote=text,
                    extraction={**RATIO, "p": "0.050"},
                    bot_label="consistent",
                    server_label="consistent",
                    server_evidence={"check": "ratio_ci"},
                    fingerprint=f"other-{suffix}",
                    created_at=utcnow(),
                    voided_at=utcnow(),
                    void_reason="admin: already void",
                )
            )
        session.commit()
        full = void_submission(
            session,
            client.app.state.storage,
            client.app.state.settings,
            submission_id[:8],
            "combined variables",
        )
        assert full == submission_id
        session.commit()
        from publicpapers.service import ApiError, resolve_by_prefix

        with pytest.raises(ApiError) as raised:
            resolve_by_prefix(session, Submission, "aaaa1111", "submission")
        assert raised.value.code == "ambiguous_id"
    finally:
        session.close()


def _lease(client, name: str, item_id: str) -> str:
    session = client.app.state.Session()
    try:
        lease = _lease_row(session, name, item_id)
        session.commit()
        return lease.id
    finally:
        session.close()


def _lease_row(session, name: str, item_id: str) -> Lease:
    contributor = session.scalar(select(Contributor).where(Contributor.github_login == name))
    lease = session.scalar(
        select(Lease).where(
            Lease.contributor_id == contributor.id,
            Lease.item_id == item_id,
            Lease.submitted_at.is_(None),
            Lease.released_at.is_(None),
            Lease.expires_at > utcnow(),
        )
    )
    if lease is None:
        lease = Lease(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item_id,
            created_at=utcnow(),
            expires_at=utcnow() + timedelta(minutes=30),
        )
        session.add(lease)
        session.flush()
    return lease


def test_reopen_keeps_the_submission_and_hands_it_back_to_the_original_account(client):
    text = "Table 4. OR 2.00 (1.00 to 4.00), p 0.050."
    item_id = add_paper(client, doi="10.9/reopen-keep", field="biology", texts=[("table", text)])[0]
    make_user(client, "orig20")
    posted = client.post(
        "/api/submissions",
        headers=auth("orig20"),
        json={
            "lease_id": _lease(client, "orig20", item_id),
            "model": "test-model",
            "quote": text,
            "extraction": {**RATIO, "p": "0.050"},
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
            submission_id[:8],
            for_original=True,
        )
        session.commit()
        assert result["item_id"] == item_id
        assert result["in_pool"] is True
        assert result["submission_id"] == submission_id
        stored = session.get(Submission, submission_id)
        assert stored.voided_at is not None
        assert stored.void_reason == REOPEN_VOID_REASON
    finally:
        session.close()
    viewed = client.get(f"/api/submissions/{submission_id}", headers=auth("orig20"))
    assert viewed.status_code == 200, viewed.text
    assert viewed.json()["voided"] is True
    assert viewed.json()["void_reason"] == REOPEN_VOID_REASON
    assigned = client.post("/api/assignments", headers=auth("orig20"), json={})
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["item"]["id"] == item_id
    again = client.post(
        "/api/submissions",
        headers=auth("orig20"),
        json={
            "lease_id": assigned.json()["lease_id"],
            "model": "test-model",
            "quote": text,
            "extraction": {**RATIO, "p": "0.050"},
            "label": "consistent",
        },
    )
    assert again.status_code == 200, again.text
    assert again.json()["submission_id"] != submission_id


def test_a_deleted_reopen_returns_the_item_to_the_pool(client):
    from publicpapers.service import release_reopened_items

    text = "Table 4. OR 2.00 (1.00 to 4.00), p 0.050."
    item_id = add_paper(client, doi="10.9/pool", field="biology", texts=[("table", text)])[0]
    make_user(client, "pool20")
    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "pool20"))
        item = session.get(Item, item_id)
        item.confirmed_at = utcnow()
        item.confirmed_label = "consistent"
        item.retired_at = utcnow()
        session.add(
            Lease(
                id=new_id(),
                contributor_id=contributor.id,
                item_id=item_id,
                created_at=utcnow(),
                expires_at=utcnow(),
                submitted_at=None,
                released_at=utcnow(),
                release_reason="reopened",
            )
        )
        session.commit()
        assert pool_block_reason(session, item) == "retired"
        changed = release_reopened_items(session, client.app.state.storage, client.app.state.settings)
        session.commit()
        session.expire_all()
        item = session.get(Item, item_id)
        assert item.retired_at is None
        assert item.confirmed_at is None
        assert pool_block_reason(session, item) is None
        assert changed == 1
        assert release_reopened_items(session, client.app.state.storage, client.app.state.settings) == 0
    finally:
        session.close()


def test_lone_acircumflex_from_a_double_nbsp_is_removed_once():
    samples = {
        "p-value  \u00c2": "p-value  ",
        "p-value  \u00c2\nnext": "p-value  \nnext",
        "|\u00c2|": "||",
        "\t\u00c2\t": "\t\t",
        "\u00c2ge": "\u00c2ge",
        "The \u00c2ge": "The \u00c2ge",
    }
    for broken, fixed in samples.items():
        assert repair_text(broken) == fixed
        assert repair_text(repair_text(broken)) == fixed


def test_fractional_df_is_allowed_and_a_missing_df_does_not_reject_the_row():
    fractional = normalize_extraction(
        {
            "check": "regression_row",
            "location": "Table 3",
            "beta": "0.42",
            "se": "0.11",
            "test": "t",
            "statistic": "3.82",
            "df": "95.71",
            "p": "0.0002",
        },
        "statistic",
    )
    assert fractional["df"] == "95.71"
    label, evidence = run_check(fractional, item_kind="statistic")
    assert label == "consistent"
    assert evidence["df"] == "95.71"
    missing = normalize_extraction(
        {
            "check": "regression_row",
            "location": "Table 3",
            "beta": "0.42",
            "se": "0.11",
            "test": "t",
            "statistic": "3.82",
            "p": "0.99",
            "ci_low": "0.20",
            "ci_high": "0.64",
        },
        "statistic",
    )
    skipped, skipped_evidence = run_check(missing, item_kind="statistic")
    assert skipped == "consistent"
    assert skipped_evidence["p_part"] == "not_applicable"
    assert skipped_evidence["p_reason"] == "df_not_printed"
    only_p = normalize_extraction(
        {
            "check": "regression_row",
            "location": "Table 3",
            "beta": "0.42",
            "se": "0.11",
            "test": "t",
            "p": "0.99",
        },
        "statistic",
    )
    untouched, untouched_evidence = run_check(only_p, item_kind="statistic")
    assert untouched == "not_applicable"
    assert untouched_evidence["reason"] == "df_not_printed"
    wald = normalize_extraction(
        {
            "check": "regression_row",
            "location": "Table 3",
            "beta": "0.42",
            "se": "0.11",
            "test": "t",
            "method": "wald",
            "p": "0.0002",
            "ci_low": "0.20",
            "ci_high": "0.64",
        },
        "statistic",
    )
    compared, _compared_evidence = run_check(wald, item_kind="statistic")
    assert compared == "consistent"
    quote = "Table 3. beta 0.42 SE 0.11 large-sample p 0.0002 CI 0.20 to 0.64."
    documented = normalize_extraction(
        {
            "check": "regression_row",
            "location": "Table 3",
            "beta": "0.42",
            "se": "0.11",
            "test": "t",
            "method": "large-sample",
            "p": "0.0002",
            "ci_low": "0.20",
            "ci_high": "0.64",
        },
        "statistic",
    )
    from publicpapers.grounding import assert_grounded

    assert_grounded(documented, quote, quote, "statistic")
    held, _held_evidence = run_check(documented, item_kind="statistic", quote=quote)
    assert held == "consistent"
    bare = "Table 3. beta 0.42 SE 0.11 p 0.0002 CI 0.20 to 0.64."
    with pytest.raises(ExtractionError) as raised:
        assert_grounded(documented, bare, bare, "statistic")
    assert raised.value.code == "number_not_in_quote"
