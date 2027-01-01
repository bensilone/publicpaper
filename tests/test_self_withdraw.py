"""Contributor self-withdraw of a mistaken submission."""

from datetime import timedelta
from pathlib import Path

from sqlalchemy import event, func, select, text
from sqlalchemy.dialects import postgresql, sqlite

from publicpapers.config import Settings
from publicpapers.models import Contributor, Item, Lease, Paper, SiteReport, Submission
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
        assert item_id in blocking_submitted_item_ids(session, contributor.id, [item_id])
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
        assert item_id in blocking_submitted_item_ids(session, contributor.id, [item_id])
        row.void_reason = None
        session.commit()
        assert item_id in blocking_submitted_item_ids(session, contributor.id, [item_id])
        row.voided_at = None
        row.void_reason = None
        session.commit()
        assert item_id in blocking_submitted_item_ids(session, contributor.id, [item_id])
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
        assert item_id in blocking_submitted_item_ids(session, contributor.id, [item_id])
    finally:
        session.close()
    blocked = _assign(client, "withdraw-resubmit-block")
    assert blocked.status_code == 404
    assert blocked.json()["error"] == "no_items"


def _bound_param_count(parameters) -> int:
    if parameters is None:
        return 0
    if isinstance(parameters, dict):
        return len(parameters)
    if isinstance(parameters, (list, tuple)):
        if parameters and isinstance(parameters[0], (list, tuple, dict)):
            return max(_bound_param_count(row) for row in parameters)
        return len(parameters)
    return 1


def test_assignment_exclusion_stays_in_sql_and_does_not_bind_the_item_list(client):
    """Frontier and paper eligibility probe submissions; they do not bind every id.

    A contributor with tens of thousands of submissions cannot put that list
    into NOT IN (...). The anti-join stays a correlated EXISTS on
    contributor_id and item_id, and the void test rides on the covering index.
    """
    from publicpapers.frontier import read_frontier_candidates_for_papers
    from publicpapers.models import AssignmentFrontierItem
    from publicpapers.service import blocking_submission_exists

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
    seen: list[tuple[str, int]] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append((statement, _bound_param_count(parameters)))

    event.listen(engine, "before_cursor_execute", before)
    try:
        drawn = _assign(client, "withdraw-plan-reader")
    finally:
        event.remove(engine, "before_cursor_execute", before)
    assert drawn.status_code == 200, drawn.text
    assert seen
    assert max(count for _statement, count in seen) < 100
    submission_sql = [statement for statement, _count in seen if "submissions" in statement.lower()]
    assert submission_sql
    exists_sql = [
        statement
        for statement in submission_sql
        if "exists" in statement.lower() and "contributor_id" in statement.lower()
    ]
    assert exists_sql
    for statement in exists_sql:
        lowered = statement.lower()
        assert "void_reason" in lowered, statement
        assert "item_id" in lowered, statement

    probe = select(AssignmentFrontierItem.item_id).where(
        ~blocking_submission_exists("contributor", AssignmentFrontierItem.item_id)
    )
    for dialect in (sqlite.dialect(), postgresql.dialect()):
        compiled = str(probe.compile(dialect=dialect)).lower()
        assert "exists" in compiled
        assert "contributor_id" in compiled
        assert "void_reason" in compiled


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
                )
                SELECT
                  lpad(i::text, 36, 't'),
                  'c-void-target',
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
                  lpad(i::text, 36, 'v'),
                  'c-void-target',
                  lpad(i::text, 36, 'i'),
                  lpad(i::text, 36, 't'),
                  'test-model',
                  'mean 5.20 n 10',
                  '{}'::json,
                  'consistent',
                  'consistent',
                  '{}'::json,
                  lpad(i::text, 64, 'g'),
                  false,
                  NOW(),
                  CASE WHEN i = 1 THEN NOW() ELSE NULL END,
                  CASE WHEN i = 1 THEN 'withdrawn: plan' ELSE NULL END
                FROM generate_series(1, 20000) AS s(i)
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO items (
                  id, paper_id, kind, position, text, is_hidden_test, supporter_count,
                  needs_text_repair, sample_key
                ) VALUES (
                  'hidden-void-plan', 'p-void-plan', 'statistic', 0, 'mean 5.20 n 10',
                  true, 0, false, 1
                )
                """
            )
        )
        conn.execute(text("ANALYZE submissions"))
        conn.execute(text("ANALYZE items"))
        names = {
            row[0]
            for row in conn.execute(text("SELECT indexname FROM pg_indexes WHERE tablename = 'submissions'"))
        }
        item_indexes = {
            row[0]
            for row in conn.execute(text("SELECT indexname FROM pg_indexes WHERE tablename = 'items'"))
        }
        lease_indexes = {
            row[0]
            for row in conn.execute(text("SELECT indexname FROM pg_indexes WHERE tablename = 'leases'"))
        }
        assert "ix_submissions_contributor_item_void" in names
        assert "ix_items_hidden_active" in item_indexes
        assert "ix_leases_contributor_item" in lease_indexes
        plan = "\n".join(
            row[0]
            for row in conn.execute(
                text(
                    """
                    EXPLAIN
                    SELECT i.id
                    FROM items AS i
                    WHERE i.id = lpad('2', 36, 'i')
                      AND NOT EXISTS (
                        SELECT 1
                        FROM submissions AS s
                        WHERE s.contributor_id = 'c-void-target'
                          AND s.item_id = i.id
                          AND (
                            s.voided_at IS NULL
                            OR s.void_reason IS NULL
                            OR s.void_reason NOT LIKE 'withdrawn:%'
                          )
                      )
                    """
                )
            )
        )
        hidden_plan = "\n".join(
            row[0]
            for row in conn.execute(
                text(
                    """
                    EXPLAIN
                    SELECT id
                    FROM items
                    WHERE is_hidden_test IS TRUE AND retired_at IS NULL
                    """
                )
            )
        )
    assert "Seq Scan on submissions" not in plan, plan
    assert "ix_submissions_contributor_item_void" in plan, plan
    assert "ix_items_hidden_active" in hidden_plan, hidden_plan


def test_hidden_remaining_reads_only_active_hidden_items(client):
    from publicpapers.service import _hidden_remaining

    make_user(client, "hidden-remain")
    session = client.app.state.Session()
    try:
        live = _plant_hidden(session, text=GRIM_TEXT, answer_key=GRIM_KEY)
        retired = _plant_hidden(session, text=GRIM_TEXT + " retired", answer_key=GRIM_KEY)
        retired.retired_at = utcnow()
        session.commit()
        contributor = _contributor(session, "hidden-remain")
        remaining = _hidden_remaining(session, contributor, client.app.state.settings, utcnow())
        remaining_ids = {item.id for item in remaining}
        assert live.id in remaining_ids
        assert retired.id not in remaining_ids
    finally:
        session.close()
    posted = lease_and_submit(client, "hidden-remain", live.id, GRIM_KEY, GRIM_TEXT)
    assert posted.status_code == 200, posted.text
    session = client.app.state.Session()
    try:
        contributor = _contributor(session, "hidden-remain")
        remaining = _hidden_remaining(session, contributor, client.app.state.settings, utcnow())
        assert live.id not in {item.id for item in remaining}
    finally:
        session.close()


def test_postgres_assignment_survives_seventy_thousand_submissions(client):
    import pytest

    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("the 65535 bind limit is a postgres production check")
    from publicpapers.db import init_db

    init_db(engine, corpus_indexes=False)
    open_item = add_paper(client, doi="10.1/heavy-open", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "heavy-assign")
    session = client.app.state.Session()
    try:
        contributor = _contributor(session, "heavy-assign")
        contributor_id = contributor.id
    finally:
        session.close()
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO papers (
                  id, title, authors, year, field, source, public, content_hash,
                  storage_key, byte_size, retracted, created_at
                ) VALUES (
                  'p-heavy-assign', 'Heavy paper', '[]'::json, 2020, 'biology', 'pmc_oa',
                  true, 'sha256:heavy', '', 1, false, NOW()
                )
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
                  lpad(i::text, 36, 'h'),
                  'p-heavy-assign',
                  'statistic',
                  i,
                  'The treated group had a mean score of 5.20 (N = 10) on the integer scale.',
                  false,
                  0,
                  false,
                  i
                FROM generate_series(1, 70010) AS s(i)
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
                  lpad(i::text, 36, 'q'),
                  :contributor_id,
                  lpad(i::text, 36, 'h'),
                  NOW(),
                  NOW() + interval '30 minutes',
                  NOW()
                FROM generate_series(1, 70010) AS s(i)
                """
            ),
            {"contributor_id": contributor_id},
        )
        conn.execute(
            text(
                """
                INSERT INTO submissions (
                  id, contributor_id, item_id, lease_id, model, quote, extraction,
                  bot_label, server_label, server_evidence, fingerprint,
                  in_confirmed_result, created_at
                )
                SELECT
                  lpad(i::text, 36, 'u'),
                  :contributor_id,
                  lpad(i::text, 36, 'h'),
                  lpad(i::text, 36, 'q'),
                  'test-model',
                  'mean 5.20 n 10',
                  '{}'::json,
                  'consistent',
                  'consistent',
                  '{}'::json,
                  lpad(i::text, 64, 'z'),
                  false,
                  NOW()
                FROM generate_series(1, 70010) AS s(i)
                """
            ),
            {"contributor_id": contributor_id},
        )
    client.app.state.settings.frontier_assignment_rate = 0
    seen: list[int] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(_bound_param_count(parameters))

    event.listen(engine, "before_cursor_execute", before)
    try:
        drawn = client.post("/api/assignments", headers=auth("heavy-assign"), json={})
    finally:
        event.remove(engine, "before_cursor_execute", before)
    assert drawn.status_code == 200, drawn.text
    assert drawn.json()["item"]["id"] == open_item
    assert seen
    assert max(seen) < 1000


def test_boot_skips_index_creation_while_another_session_holds_the_lock(client):
    """A second boot does not build indexes, and does not wait for the lock.

    The holder keeps a session advisory lock. The boot must return with the
    dropped indexes still missing. After the lock is released, the next boot
    builds them. No thread timing is involved.
    """
    import pytest

    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("boot index locking is a postgres check")
    from publicpapers.db import _BOOT_INDEX_LOCK, init_db

    init_db(engine, corpus_indexes=False)
    names = (
        "ix_submissions_contributor_item_void",
        "ix_items_hidden_active",
        "ix_leases_contributor_item",
        "ix_api_tokens_expires_at",
    )
    with engine.begin() as conn:
        for name in names:
            conn.execute(text(f'DROP INDEX IF EXISTS "{name}"'))
    holder = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        held = holder.execute(
            text("SELECT pg_try_advisory_lock(:key)"),
            {"key": _BOOT_INDEX_LOCK},
        ).scalar()
        assert held is True
        init_db(engine, corpus_indexes=False)
        with engine.connect() as conn:
            for name in names:
                present = conn.execute(
                    text(
                        """
                        SELECT 1
                        FROM pg_class AS rel
                        JOIN pg_index AS idx ON idx.indexrelid = rel.oid
                        WHERE rel.relname = :name
                        """
                    ),
                    {"name": name},
                ).first()
                assert present is None, name
            lock_timeout = conn.execute(text("SHOW lock_timeout")).scalar()
        assert lock_timeout in {"0", "0ms"}
    finally:
        holder.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": _BOOT_INDEX_LOCK})
        holder.execute(text("RESET lock_timeout"))
        holder.close()
    init_db(engine, corpus_indexes=False)
    with engine.connect() as conn:
        for name in names:
            valid = conn.execute(
                text(
                    """
                    SELECT idx.indisvalid
                    FROM pg_class AS rel
                    JOIN pg_index AS idx ON idx.indexrelid = rel.oid
                    WHERE rel.relname = :name
                    """
                ),
                {"name": name},
            ).scalar()
            assert valid is True, name
        lock_timeout = conn.execute(text("SHOW lock_timeout")).scalar()
    assert lock_timeout in {"0", "0ms"}


def test_paper_eligibility_lease_filters_are_correlated_probes(client):
    """Per-paper eligibility probes leases by contributor and item, not a full scan."""
    from publicpapers.models import Contributor, Item, Paper
    from publicpapers.service import (
        _choose_item_on_paper,
        _eligible_filters,
        held_open_lease_exists,
        recently_released_lease_exists,
        utcnow,
    )
    from tests.test_api import MEAN_OK, add_paper, make_user

    item_ids = add_paper(
        client,
        doi="10.1/lease-probe",
        field="biology",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_OK + " second")],
    )
    make_user(client, "lease-probe")
    session = client.app.state.Session()
    try:
        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "lease-probe"))
        paper = session.scalar(select(Paper).where(Paper.doi == "10.1/lease-probe"))
        settings = client.app.state.settings
        now = utcnow()
        filters = _eligible_filters(session, contributor, settings, now)
        statement = select(Item.id).join(Paper, Paper.id == Item.paper_id).where(
            *filters,
            Item.paper_id == paper.id,
        )
        for dialect in (sqlite.dialect(), postgresql.dialect()):
            compiled = str(statement.compile(dialect=dialect)).lower()
            assert "exists" in compiled
            assert "contributor_id" in compiled
            assert "item_id" in compiled
            compact = " ".join(compiled.split())
            assert "leases.contributor_id" in compact
            assert "leases.item_id = items.id" in compact
        released = recently_released_lease_exists(contributor.id, Item.id, settings, now)
        held = held_open_lease_exists(contributor.id, Item.id, now)
        for probe in (released, held):
            compiled = str(select(Item.id).where(probe).compile(dialect=postgresql.dialect())).lower()
            assert "exists" in compiled
            assert "leases.contributor_id" in compiled
            assert "leases.item_id" in compiled

        session.add(
            Lease(
                id=new_id(),
                contributor_id=contributor.id,
                item_id=item_ids[0],
                created_at=now,
                expires_at=now + timedelta(minutes=settings.lease_minutes),
                submitted_at=None,
                released_at=now,
                release_reason="skip",
            )
        )
        session.commit()
        chosen = _choose_item_on_paper(session, paper, contributor, settings, now)
        assert chosen is not None
        assert chosen.id == item_ids[1]

        session.add(
            Lease(
                id=new_id(),
                contributor_id=contributor.id,
                item_id=item_ids[1],
                created_at=now,
                expires_at=now + timedelta(minutes=settings.lease_minutes),
                submitted_at=None,
                released_at=None,
            )
        )
        session.commit()
        blocked = _choose_item_on_paper(session, paper, contributor, settings, now)
        assert blocked is None
    finally:
        session.close()


def test_postgres_paper_eligibility_lease_probes_use_contributor_item_index(client):
    import pytest

    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("contributor/item lease plan is a postgres check")
    from publicpapers.db import init_db
    from publicpapers.models import Contributor, Item, Paper
    from publicpapers.service import _eligible_filters, utcnow

    init_db(engine, corpus_indexes=False)
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO papers (
                  id, title, authors, year, field, source, public, content_hash,
                  storage_key, byte_size, retracted, created_at
                ) VALUES
                  ('p-lease-plan', 'Plan paper', '[]'::json, 2020, 'biology', 'pmc_oa',
                   true, 'sha256:lease-plan', '', 1, false, NOW()),
                  ('p-lease-noise', 'Noise paper', '[]'::json, 2020, 'biology', 'pmc_oa',
                   true, 'sha256:lease-noise', '', 1, false, NOW())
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
                  ('c-lease-heavy', 'heavy', 'lease-heavy', NOW(), '[]'::json, '[]'::json, 'any', 0, 0),
                  ('c-lease-other', 'other', 'lease-other', NOW(), '[]'::json, '[]'::json, 'any', 0, 0)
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
                  lpad(i::text, 36, 'p'),
                  'p-lease-plan',
                  'statistic',
                  i,
                  'mean 5.20 n 10',
                  false,
                  0,
                  false,
                  i
                FROM generate_series(1, 12) AS s(i)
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
                  lpad(i::text, 36, 'n'),
                  'p-lease-noise',
                  'statistic',
                  i,
                  'mean 5.20 n 10',
                  false,
                  0,
                  false,
                  i
                FROM generate_series(1, 400) AS s(i)
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO leases (
                  id, contributor_id, item_id, created_at, expires_at,
                  submitted_at, released_at, release_reason
                )
                SELECT
                  lpad(i::text, 36, 'l'),
                  'c-lease-heavy',
                  lpad(((i - 1) % 400 + 1)::text, 36, 'n'),
                  NOW() - interval '10 days',
                  NOW() - interval '10 days' + interval '30 minutes',
                  CASE WHEN i % 3 = 0 THEN NOW() - interval '10 days' + interval '5 minutes' ELSE NULL END,
                  CASE WHEN i % 3 = 0 THEN NULL ELSE NOW() - interval '10 days' + interval '10 minutes' END,
                  CASE WHEN i % 3 = 0 THEN NULL ELSE 'skip' END
                FROM generate_series(1, 75000) AS s(i)
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO leases (
                  id, contributor_id, item_id, created_at, expires_at,
                  submitted_at, released_at, release_reason
                )
                SELECT
                  lpad(i::text, 36, 'o'),
                  'c-lease-other',
                  lpad(((i - 1) % 400 + 1)::text, 36, 'n'),
                  NOW() - interval '5 minutes',
                  NOW() + interval '25 minutes',
                  NULL,
                  NOW() - interval '4 minutes',
                  'skip'
                FROM generate_series(1, 20000) AS s(i)
                """
            )
        )
        conn.execute(text("ANALYZE leases"))
        conn.execute(text("ANALYZE items"))
        lease_indexes = {
            row[0]
            for row in conn.execute(text("SELECT indexname FROM pg_indexes WHERE tablename = 'leases'"))
        }
        assert "ix_leases_contributor_item" in lease_indexes

    session = client.app.state.Session()
    try:
        contributor = session.get(Contributor, "c-lease-heavy")
        paper = session.get(Paper, "p-lease-plan")
        settings = client.app.state.settings
        now = utcnow()
        statement = select(Item.id).join(Paper, Paper.id == Item.paper_id).where(
            *_eligible_filters(session, contributor, settings, now),
            Item.paper_id == paper.id,
        )
        compiled = statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
        plan = "\n".join(row[0] for row in session.execute(text("EXPLAIN " + str(compiled))))
        analyzed = "\n".join(
            row[0]
            for row in session.execute(text("EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) " + str(compiled)))
        )
    finally:
        session.close()
    assert "ix_leases_contributor_id" not in plan, plan
    assert "Seq Scan on leases" not in plan, plan
    assert "item_id" in plan, plan
    lease_scans = [
        line
        for line in analyzed.splitlines()
        if "on leases" in line.lower() and "actual time" in line.lower()
    ]
    assert lease_scans, analyzed
    assert "Seq Scan on leases" not in analyzed, analyzed
    assert "Rows Removed by Filter: 75000" not in analyzed, analyzed
    assert "ix_leases_contributor_id" not in analyzed, analyzed
    print("ELIGIBLE_LEASE_PLAN\n" + plan)
    print("ELIGIBLE_LEASE_ANALYZE\n" + analyzed)


