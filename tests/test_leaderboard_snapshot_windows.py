"""Snapshot leaderboards share one aggregation across all time windows."""

from datetime import timedelta

import pytest
from sqlalchemy import event, select

from publicpapers.homepage import build_homepage_payload
from publicpapers.models import Submission
from publicpapers.service import (
    leaderboard_rows,
    leaderboard_snapshot_rows,
    parse_leaderboard_window,
    utcnow,
)
from tests.test_leaderboard_cache import _contributor, _item, _paper, _touch
from tests.test_leaderboard_scoring import _credit, _lead, _question, _review


def test_combined_windows_match_individual_leaderboards(client):
    session = client.app.state.Session()
    now = utcnow()
    windows = dict(parse_leaderboard_window(window, now=now) for window in ("all", "7d", "30d"))
    try:
        assert leaderboard_snapshot_rows(session, windows) == {"all": [], "7d": [], "30d": []}

        people = [_contributor(session, f"window-{letter}") for letter in "abcdef"]
        papers = []
        for index, kind in enumerate(
            ("confirmed", "not-applicable", "open", "private", "calibration", "hidden")
        ):
            paper = _paper(session, doi=f"10.9/window-{kind}", confirmed=kind != "open")
            if kind == "private":
                paper.public = False
            if kind == "calibration":
                paper.source = "calibration"
            items = [_item(session, paper, text=f"{kind} item {n}") for n in range(2)]
            for item in items:
                if kind == "not-applicable":
                    item.confirmed_label = "not_applicable"
                if kind == "hidden":
                    item.is_hidden_test = True
                if kind == "open":
                    item.confirmed_at = None
                    item.confirmed_label = None
            papers.append((paper, items))
        session.flush()

        ages = [timedelta(days=1), timedelta(days=7), timedelta(days=12), timedelta(days=30), timedelta(days=45)]
        for p_index, (paper, items) in enumerate(papers):
            for i_index, item in enumerate(items):
                for c_index, person in enumerate(people[:4]):
                    if (p_index + i_index + c_index) % 4 == 3:
                        continue
                    _touch(
                        session,
                        person,
                        item,
                        when=now - ages[(p_index + i_index + 2 * c_index) % len(ages)],
                    )
        session.flush()
        submissions = list(session.scalars(select(Submission).order_by(Submission.id)))
        for index, submission in enumerate(submissions):
            if index % 11 == 0:
                submission.voided_at = now
            elif index % 7 == 0:
                submission.in_confirmed_result = False

        paper = papers[0][0]
        for index, person in enumerate(people[2:]):
            _review(
                session,
                person,
                paper,
                family=f"family-{index}",
                when=now - timedelta(days=index * 12),
                voided=index == 3,
            )
        question = _question(session, paper)
        _credit(
            session,
            people[4],
            role="raised_question",
            target_type="open_question",
            target_id=question.id,
            when=now - timedelta(days=20),
        )
        lead = _lead(session, question, people[5], status="public")
        _credit(
            session,
            people[5],
            role="proposed_lead",
            target_type="lead",
            target_id=lead.id,
            when=now - timedelta(days=2),
        )
        private = _lead(session, question, people[1], status="private")
        _credit(
            session,
            people[1],
            role="proposed_lead",
            target_type="lead",
            target_id=private.id,
            when=now - timedelta(days=1),
        )
        session.commit()

        for limit in (100, 2):
            combined = leaderboard_snapshot_rows(session, windows, limit=limit)
            for window, since in windows.items():
                expected = leaderboard_rows(
                    session, limit=limit, since=since, window=window, cache_seconds=0
                )
                assert combined[window] == expected
            assert combined["all"]

        by_login = {
            row["login"]: row for row in leaderboard_snapshot_rows(session, windows)["all"]
        }
        assert by_login["window-f"]["public_leads"] == 1
        assert by_login["window-f"]["submissions"] == 0
        assert by_login["window-e"]["raised_questions"] == 1
    finally:
        session.close()


@pytest.mark.parametrize("layer2_only", [False, True])
def test_snapshot_builds_all_windows_with_one_leaderboard_query(client, layer2_only):
    session = client.app.state.Session()
    statements = []
    engine = session.get_bind()

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("WITH") and "leaderboard_layer1" in statement:
            statements.append(statement)

    try:
        person = _contributor(session, "single-pass")
        paper = _paper(session, doi="10.9/single-pass")
        item = _item(session, paper, text="A confirmed item.")
        item.confirmed_label = "not_applicable"
        if layer2_only:
            _review(session, person, paper, family="family-a")
        else:
            _touch(session, person, item, when=utcnow() - timedelta(days=40))
        session.commit()

        event.listen(engine, "before_cursor_execute", record)
        try:
            payload = build_homepage_payload(session)
        finally:
            event.remove(engine, "before_cursor_execute", record)
        assert len(statements) == 1
        boards = payload["leaderboards"]
        assert [row["login"] for row in boards["all"]] == ["single-pass"]
        assert boards["all"][0]["papers_helped"] == 0
        assert payload["leaders"] == boards["all"][:10]
        for window in ("7d", "30d"):
            assert len(boards[window]) == (1 if layer2_only else 0)
    finally:
        session.close()
