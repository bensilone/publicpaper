"""Contributor self-withdraw of a mistaken submission."""

from datetime import timedelta
from pathlib import Path

from sqlalchemy import event, func, select, text
from sqlalchemy.dialects import postgresql, sqlite

from publicpapers.config import Settings
from publicpapers.models import Contributor, Item, Paper, SiteReport, Submission
from publicpapers.service import (
    WITHDRAW_VOID_PREFIX,
    _item_is_assignable,
    blocking_submitted_item_ids,
    new_id,
    restore_voided_submissions,
    submission_blocks_assignment_row,
    utcnow,
    void_submission,
)
from publicpapers.withdraw_replay import replay_withdrawals
from tests.test_api import MEAN_OK, add_paper, auth, confirm_model, lease_and_submit, make_user
from tests.test_grimmer_hidden_rescore import GRIM_KEY, GRIM_TEXT, _plant_hidden

REASON = "The extraction grouped rows from different variables."


def _enable(client, **overrides):
    settings = client.app.state.settings
    settings.self_withdraw = True
    for key, value in overrides.items():
        setattr(settings, key, value)
    return settings


def _withdraw(client, name: str, submission_id: str, reason: str = REASON):
    return client.post(
        f"/api/submissions/{submission_id}/withdraw",
        headers=auth(name),
        json={"reason": reason},
    )


def test_defaults_keep_self_withdraw_off():
    settings = Settings()
    assert settings.self_withdraw is False
    assert settings.self_withdraw_hours == 48
    assert settings.self_withdraw_limit == 20


def test_flag_off_withdraw_matches_a_missing_route(client):
    item_id = add_paper(client, doi="10.1/withdraw-off", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "withdraw-off")
    posted = lease_and_submit(
        client,
        "withdraw-off",
        item_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        MEAN_OK,
    )
    assert posted.status_code == 200, posted.text
    submission_id = posted.json()["submission_id"]
    missing = client.post("/api/no-such-withdraw-route", headers=auth("withdraw-off"), json={})
    withdrawn = _withdraw(client, "withdraw-off", submission_id)
    anonymous = client.post(
        f"/api/submissions/{submission_id}/withdraw",
        json={"reason": REASON},
    )
    assert withdrawn.status_code == 404
    assert anonymous.status_code == 404
    assert withdrawn.json() == missing.json()
    assert anonymous.json() == missing.json()
    session = client.app.state.Session()
    try:
        row = session.get(Submission, submission_id)
        assert row is not None
        assert row.voided_at is None
        assert row.void_reason is None
    finally:
        session.close()
    amended = client.post(
        f"/api/submissions/{submission_id}/label",
        headers=auth("withdraw-off"),
        json={"label": "inconsistent"},
    )
    assert amended.status_code == 200, amended.text
    join = client.get("/join.txt").text
    stored = Path("join.txt").read_text(encoding="utf-8")
    assert "Contributor withdrawal is off on this server unless it is enabled." in join
    assert "Contributor withdrawal is off on this server unless it is enabled." in stored
    assert "A label amendment does not change the server outcome of a recomputed item." in join
    assert "prize" not in join.casefold()


def test_owner_can_withdraw_and_the_row_stays(client):
    _enable(client)
    item_id = add_paper(client, doi="10.1/withdraw-on", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "withdraw-owner")
    posted = lease_and_submit(
        client,
        "withdraw-owner",
        item_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        MEAN_OK,
    )
    assert posted.status_code == 200, posted.text
    submission_id = posted.json()["submission_id"]
    withdrawn = _withdraw(client, "withdraw-owner", submission_id)
    assert withdrawn.status_code == 200, withdrawn.text
    body = withdrawn.json()
    assert body["voided"] is True
    assert body["withdrawn"] is True
    assert body["void_reason"].startswith(WITHDRAW_VOID_PREFIX)
    session = client.app.state.Session()
    try:
        row = session.get(Submission, submission_id)
        assert row is not None
        assert row.voided_at is not None
        assert row.void_reason == f"{WITHDRAW_VOID_PREFIX} {REASON}"
        live = session.scalar(
            select(func.count())
            .select_from(Submission)
            .where(Submission.item_id == item_id, Submission.voided_at.is_(None))
        )
        assert live == 0
        restored = restore_voided_submissions(
            session,
            client.app.state.storage,
            client.app.state.settings,
            only_id=submission_id,
        )
        assert restored == 0
        session.refresh(row)
        assert row.voided_at is not None
    finally:
        session.close()
    join = client.get("/join.txt").text
    assert "POST http://localhost:8000/api/submissions/<submission_id>/withdraw" in join
    assert "48 hours" in join
    assert "20 submissions" in join


def test_withdraw_requires_owner_reason_and_window(client):
    _enable(client)
    item_id = add_paper(client, doi="10.1/withdraw-rules", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "withdraw-a")
    make_user(client, "withdraw-b")
    posted = lease_and_submit(
        client,
        "withdraw-a",
        item_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        MEAN_OK,
    )
    submission_id = posted.json()["submission_id"]
    other = _withdraw(client, "withdraw-b", submission_id)
    assert other.status_code == 404
    short = _withdraw(client, "withdraw-a", submission_id, reason="too short")
    assert short.status_code == 422
    assert short.json()["error"] == "bad_reason"
    session = client.app.state.Session()
    try:
        row = session.get(Submission, submission_id)
        row.created_at = utcnow() - timedelta(hours=49)
        session.commit()
    finally:
        session.close()
    expired = _withdraw(client, "withdraw-a", submission_id)
    assert expired.status_code == 409
    assert expired.json()["error"] == "cannot_withdraw"
    assert expired.json()["message"] == "This submission cannot be withdrawn."


def test_hidden_test_withdraw_uses_the_generic_error(client):
    _enable(client)
    make_user(client, "withdraw-hidden")
    session = client.app.state.Session()
    try:
        item = _plant_hidden(session, text=GRIM_TEXT, answer_key=GRIM_KEY)
        item_id = item.id
    finally:
        session.close()
    posted = lease_and_submit(client, "withdraw-hidden", item_id, GRIM_KEY, GRIM_TEXT)
    assert posted.status_code == 200, posted.text
    hidden = _withdraw(client, "withdraw-hidden", posted.json()["submission_id"])
    item_id = add_paper(client, doi="10.1/withdraw-expired", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "withdraw-expired")
    ordinary = lease_and_submit(
        client,
        "withdraw-expired",
        item_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        MEAN_OK,
    )
    session = client.app.state.Session()
    try:
        row = session.get(Submission, ordinary.json()["submission_id"])
        row.created_at = utcnow() - timedelta(hours=49)
        session.commit()
    finally:
        session.close()
    expired = _withdraw(client, "withdraw-expired", ordinary.json()["submission_id"])
    assert hidden.status_code == expired.status_code == 409
    assert hidden.json() == expired.json()
    assert "hidden" not in hidden.text.casefold()
    assert "test" not in hidden.json()["message"].casefold()


def test_withdraw_limit_is_rolling_twenty_four_hours(client):
    _enable(client, self_withdraw_limit=1)
    first_item = add_paper(client, doi="10.1/withdraw-limit-a", field="biology", texts=[("statistic", MEAN_OK)])[0]
    second_item = add_paper(client, doi="10.1/withdraw-limit-b", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "withdraw-limit")
    first = lease_and_submit(
        client, "withdraw-limit", first_item, {"check": "grim", "mean": "5.20", "n": 10}, MEAN_OK
    )
    second = lease_and_submit(
        client, "withdraw-limit", second_item, {"check": "grim", "mean": "5.20", "n": 10}, MEAN_OK
    )
    assert _withdraw(client, "withdraw-limit", first.json()["submission_id"]).status_code == 200
    blocked = _withdraw(client, "withdraw-limit", second.json()["submission_id"])
    assert blocked.status_code == 429
    assert blocked.json()["error"] == "withdraw_limit"


def test_withdraw_can_drop_confirmation_and_allow_resubmit(client):
    _enable(client)
    client.app.state.settings.clean_pass_weight = 3
    client.app.state.settings.flag_weight = 4
    item_id = add_paper(client, doi="10.1/withdraw-confirm", field="biology", texts=[("statistic", MEAN_OK)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    submission_ids = []
    for index in range(3):
        name = f"withdraw-confirm-{index}"
        make_user(client, name)
        posted = lease_and_submit(client, name, item_id, extraction, MEAN_OK, model=confirm_model(index))
        assert posted.status_code == 200, posted.text
        submission_ids.append(posted.json()["submission_id"])
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        assert item.confirmed_at is not None
        paper = session.get(Paper, item.paper_id)
        assert paper.confirmed_at is not None
    finally:
        session.close()
    withdrawn = _withdraw(client, "withdraw-confirm-0", submission_ids[0])
    assert withdrawn.status_code == 200, withdrawn.text
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        assert item.confirmed_at is None
        row = session.get(Submission, submission_ids[0])
        assert row.voided_at is not None
        assert row.in_confirmed_result is False
    finally:
        session.close()
    again = lease_and_submit(
        client,
        "withdraw-confirm-0",
        item_id,
        extraction,
        MEAN_OK,
        model=confirm_model(0),
    )
    assert again.status_code == 200, again.text
    assert again.json()["submission_id"] != submission_ids[0]


def test_operator_void_still_works_when_withdraw_is_off(client):
    item_id = add_paper(client, doi="10.1/withdraw-admin", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "withdraw-admin")
    posted = lease_and_submit(
        client,
        "withdraw-admin",
        item_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        MEAN_OK,
    )
    session = client.app.state.Session()
    try:
        full = void_submission(
            session,
            client.app.state.storage,
            client.app.state.settings,
            posted.json()["submission_id"],
            "operator kept the audit row",
        )
        session.commit()
        row = session.get(Submission, full)
        assert row.void_reason.startswith("admin:")
    finally:
        session.close()


def test_withdraw_replay_is_read_only_and_counts_changes(client):
    client.app.state.settings.clean_pass_weight = 3
    client.app.state.settings.flag_weight = 4
    item_id = add_paper(client, doi="10.1/withdraw-replay", field="biology", texts=[("statistic", MEAN_OK)])[0]
    extraction = {"check": "grim", "mean": "5.20", "n": 10}
    ids = []
    for index in range(3):
        name = f"replay-{index}"
        make_user(client, name)
        posted = lease_and_submit(client, name, item_id, extraction, MEAN_OK, model=confirm_model(index))
        ids.append(posted.json()["submission_id"])
    session = client.app.state.Session()
    try:
        void_submission(
            session,
            client.app.state.storage,
            client.app.state.settings,
            ids[0],
            "replay operator void",
        )
        session.commit()
        item = session.get(Item, item_id)
        assert item.confirmed_at is None
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "replay-1"))
        session.add(
            SiteReport(
                id=new_id(),
                created_at=utcnow(),
                reporter_id=contributor.id,
                kind="other",
                paper_id=item.paper_id,
                item_id=item_id,
                url=None,
                message=f"Please withdraw my mistaken submission {ids[1]}.",
                status="open",
                resolved_at=None,
            )
        )
        session.commit()
        before = session.scalar(select(func.count()).select_from(Submission))
        result = replay_withdrawals(
            session,
            client.app.state.storage,
            client.app.state.settings,
            batch_size=1,
        )
        session.rollback()
        after = session.scalar(select(func.count()).select_from(Submission))
        assert after == before
        row = session.get(Submission, ids[0])
        assert row.voided_at is not None
        assert result["operator_voids"]["items"] >= 1
        assert result["operator_voids"]["confirmations_changed"] >= 1
        assert result["reported_withdrawals"]["submissions"] >= 1
    finally:
        session.close()


def test_enabled_join_documents_withdraw(client):
    _enable(client)
    join = client.get("/join.txt").text
    assert "POST http://localhost:8000/api/submissions/<submission_id>/withdraw" in join
    assert "items" in join


def _refresh_frontier(client) -> None:
    from publicpapers.frontier import refresh_assignment_frontier

    session = client.app.state.Session()
    try:
        refresh_assignment_frontier(session, client.app.state.settings)
        session.commit()
    finally:
        session.close()


def _assign(client, name: str):
    _refresh_frontier(client)
    return client.post("/api/assignments", headers=auth(name), json={})


def _contributor(session, name: str) -> Contributor:
    row = session.scalar(select(Contributor).where(Contributor.github_login == name))
    assert row is not None
    return row


def test_blocking_row_rule_matches_the_previous_sql_predicate():
    assert submission_blocks_assignment_row(None, None) is True
    assert submission_blocks_assignment_row(None, "withdrawn: ignored") is True
    assert submission_blocks_assignment_row(utcnow(), None) is True
    assert submission_blocks_assignment_row(utcnow(), "admin: kept") is True
    assert submission_blocks_assignment_row(utcnow(), "quote_not_in_source") is True
    assert submission_blocks_assignment_row(utcnow(), "item reopened for full resubmission") is True
    assert submission_blocks_assignment_row(utcnow(), f"{WITHDRAW_VOID_PREFIX} {REASON}") is False


def test_self_withdraw_allows_the_same_account_to_be_assigned_again(client):
    _enable(client)
    item_id = add_paper(client, doi="10.1/withdraw-reassign", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "withdraw-reassign")
    posted = lease_and_submit(
        client,
        "withdraw-reassign",
        item_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        MEAN_OK,
    )
    assert posted.status_code == 200, posted.text
    blocked = _assign(client, "withdraw-reassign")
    assert blocked.status_code == 404
    assert blocked.json()["error"] == "no_items"
    withdrawn = _withdraw(client, "withdraw-reassign", posted.json()["submission_id"])
    assert withdrawn.status_code == 200, withdrawn.text
    again = _assign(client, "withdraw-reassign")
    assert again.status_code == 200, again.text
    assert again.json()["item"]["id"] == item_id


def test_operator_and_other_voids_still_block_assignment(client):
    item_id = add_paper(client, doi="10.1/void-blocks", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "void-blocks")
    posted = lease_and_submit(
        client,
        "void-blocks",
        item_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        MEAN_OK,
    )
    submission_id = posted.json()["submission_id"]
    session = client.app.state.Session()
    try:
        void_submission(
            session,
            client.app.state.storage,
            client.app.state.settings,
            submission_id,
            "operator kept the audit row",
        )
        session.commit()
        contributor = _contributor(session, "void-blocks")
        item = session.get(Item, item_id)
        assert item is not None
        assert item_id in blocking_submitted_item_ids(session, contributor.id)
        assert _item_is_assignable(session, item, contributor, client.app.state.settings, utcnow()) is False
    finally:
        session.close()
    blocked = _assign(client, "void-blocks")
    assert blocked.status_code == 404
    assert blocked.json()["error"] == "no_items"
    session = client.app.state.Session()
    try:
        contributor = _contributor(session, "void-blocks")
        row = session.get(Submission, submission_id)
        row.void_reason = "quote_not_in_source"
        session.commit()
        assert item_id in blocking_submitted_item_ids(session, contributor.id)
        row.void_reason = None
        session.commit()
        assert item_id in blocking_submitted_item_ids(session, contributor.id)
        row.voided_at = None
        row.void_reason = None
        session.commit()
        assert item_id in blocking_submitted_item_ids(session, contributor.id)
    finally:
        session.close()


def test_withdrawn_then_resubmitted_row_still_blocks(client):
    _enable(client)
    item_id = add_paper(client, doi="10.1/withdraw-resubmit-block", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "withdraw-resubmit-block")
    first = lease_and_submit(
        client,
        "withdraw-resubmit-block",
        item_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        MEAN_OK,
    )
    assert _withdraw(client, "withdraw-resubmit-block", first.json()["submission_id"]).status_code == 200
    second = lease_and_submit(
        client,
        "withdraw-resubmit-block",
        item_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        MEAN_OK,
    )
    assert second.status_code == 200, second.text
    session = client.app.state.Session()
    try:
        contributor = _contributor(session, "withdraw-resubmit-block")
        assert item_id in blocking_submitted_item_ids(session, contributor.id)
    finally:
        session.close()
    blocked = _assign(client, "withdraw-resubmit-block")
    assert blocked.status_code == 404
    assert blocked.json()["error"] == "no_items"


def test_assignment_lookup_keeps_the_void_filter_off_the_submissions_probe(client):
    """The contributor/item lookup stays index-friendly.

    Assignment used to put
    ``voided_at IS NULL OR void_reason IS NULL OR void_reason NOT LIKE 'withdrawn:%'``
    on the submissions anti-join. Postgres then seq-scanned submissions.
    The lookup now reads contributor_id (and item_id) only. Self-withdrawn
    rows are dropped from that small result in Python.
    """
    item_id = add_paper(client, doi="10.1/withdraw-plan", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "withdraw-plan-seed")
    posted = lease_and_submit(
        client,
        "withdraw-plan-seed",
        item_id,
        {"check": "grim", "mean": "5.20", "n": 10},
        MEAN_OK,
    )
    assert posted.status_code == 200, posted.text
    make_user(client, "withdraw-plan-reader")
    engine = client.app.state.engine
    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    try:
        drawn = _assign(client, "withdraw-plan-reader")
    finally:
        event.remove(engine, "before_cursor_execute", before)
    assert drawn.status_code == 200, drawn.text
    submission_sql = [statement for statement in seen if "submissions" in statement.lower()]
    assert submission_sql
    lookup_sql = [
        statement
        for statement in submission_sql
        if "voided_at" in statement.lower() and "void_reason" in statement.lower()
    ]
    assert lookup_sql
    for statement in lookup_sql:
        lowered = statement.lower()
        where = lowered.split("where", 1)[-1]
        assert "void_reason" not in where, statement
        assert "withdrawn:" not in where, statement
        assert "contributor_id" in where, statement

    probe = select(
        Submission.item_id,
        Submission.voided_at,
        Submission.void_reason,
    ).where(Submission.contributor_id == "contributor")
    for dialect in (sqlite.dialect(), postgresql.dialect()):
        compiled = str(probe.compile(dialect=dialect)).lower()
        where = compiled.split("where", 1)[-1]
        assert "contributor_id" in where
        assert "void_reason" not in where
        assert "voided_at" not in where


def test_postgres_blocking_lookup_uses_contributor_item_index(client):
    import pytest

    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("contributor/item plan is a postgres check")
    from publicpapers.db import init_db

    init_db(engine, corpus_indexes=False)
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO papers (
                  id, title, authors, year, field, source, public, content_hash,
                  storage_key, byte_size, retracted, created_at
                ) VALUES (
                  'p-void-plan', 'Plan paper', '[]'::json, 2020, 'biology', 'pmc_oa',
                  true, 'sha256:void-plan', '', 1, false, NOW()
                )
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO contributors (
                  id, github_id, github_login, created_at, fields, kinds, recency,
                  test_correct, test_total
                ) VALUES
                  ('c-void-noise', 'noise', 'void-noise', NOW(), '[]'::json, '[]'::json, 'any', 0, 0),
                  ('c-void-target', 'target', 'void-target', NOW(), '[]'::json, '[]'::json, 'any', 0, 0)
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO items (
                  id, paper_id, kind, position, text, is_hidden_test, supporter_count,
                  needs_text_repair, sample_key
                )
                SELECT
                  lpad(i::text, 36, 'i'),
                  'p-void-plan',
                  'statistic',
                  i,
                  'mean 5.20 n 10',
                  false,
                  0,
                  false,
                  i
                FROM generate_series(1, 20000) AS s(i)
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO leases (
                  id, contributor_id, item_id, created_at, expires_at, submitted_at
                )
                SELECT
                  lpad(i::text, 36, 'l'),
                  'c-void-noise',
                  lpad(i::text, 36, 'i'),
                  NOW(),
                  NOW() + interval '30 minutes',
                  NOW()
                FROM generate_series(1, 20000) AS s(i)
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO submissions (
                  id, contributor_id, item_id, lease_id, model, quote, extraction,
                  bot_label, server_label, server_evidence, fingerprint,
                  in_confirmed_result, created_at, voided_at, void_reason
                )
                SELECT
                  lpad(i::text, 36, 's'),
                  'c-void-noise',
                  lpad(i::text, 36, 'i'),
                  lpad(i::text, 36, 'l'),
                  'test-model',
                  'mean 5.20 n 10',
                  '{}'::json,
                  'consistent',
                  'consistent',
                  '{}'::json,
                  lpad(i::text, 64, 'f'),
                  false,
                  NOW(),
                  CASE WHEN i % 17 = 0 THEN NOW() ELSE NULL END,
                  CASE WHEN i % 17 = 0 THEN 'withdrawn: plan' ELSE NULL END
                FROM generate_series(1, 20000) AS s(i)
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO leases (
                  id, contributor_id, item_id, created_at, expires_at, submitted_at
                ) VALUES (
                  'l-void-target', 'c-void-target', lpad('1', 36, 'i'),
                  NOW(), NOW() + interval '30 minutes', NOW()
                )
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO submissions (
                  id, contributor_id, item_id, lease_id, model, quote, extraction,
                  bot_label, server_label, server_evidence, fingerprint,
                  in_confirmed_result, created_at, voided_at, void_reason
                ) VALUES (
                  's-void-target', 'c-void-target', lpad('1', 36, 'i'), 'l-void-target',
                  'test-model', 'mean 5.20 n 10', '{}'::json, 'consistent', 'consistent',
                  '{}'::json, 'target-fingerprint', false, NOW(), NOW(), 'withdrawn: plan'
                )
                """
            )
        )
        conn.execute(text("ANALYZE submissions"))
        names = {
            row[0]
            for row in conn.execute(text("SELECT indexname FROM pg_indexes WHERE tablename = 'submissions'"))
        }
        assert "ix_submissions_contributor_item_void" in names
        plan = "\n".join(
            row[0]
            for row in conn.execute(
                text(
                    """
                    EXPLAIN
                    SELECT item_id, voided_at, void_reason
                    FROM submissions
                    WHERE contributor_id = 'c-void-target'
                    """
                )
            )
        )
    assert "Seq Scan on submissions" not in plan, plan
    assert any(
        name in plan
        for name in (
            "ix_submissions_contributor_item_void",
            "ix_submissions_contributor_item",
            "ix_submissions_contributor_id",
            "ix_submissions_contributor_created",
        )
    ), plan

