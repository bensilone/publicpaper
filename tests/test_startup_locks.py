"""Boot must not lock corpus_papers when its indexes already exist."""

import time

import pytest
from sqlalchemy import event, text

from publicpapers.db import init_db


def test_second_boot_does_not_create_corpus_indexes(client):
    engine = client.app.state.engine
    init_db(engine)
    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    try:
        init_db(engine)
    finally:
        event.remove(engine, "before_cursor_execute", before)
    created = [statement for statement in seen if "CREATE INDEX" in statement.upper() and "corpus_papers" in statement]
    assert created == []


def test_boot_skips_corpus_indexes_while_a_writer_holds_the_table(client):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("row locks are a postgres behavior")
    init_db(engine, corpus_indexes=False)
    other = engine.connect()
    started = time.monotonic()
    try:
        other.execute(text("BEGIN"))
        other.execute(text("LOCK TABLE corpus_papers IN ROW EXCLUSIVE MODE"))
        init_db(engine, corpus_indexes=False)
        elapsed = time.monotonic() - started
    finally:
        other.execute(text("ROLLBACK"))
        other.close()
    assert elapsed < 5


def test_boot_finishes_while_an_item_row_is_locked(client):
    """A row lock must not hold startup. The passage step times out and skips."""
    from publicpapers.discovery import question_item_text
    from publicpapers.models import Item, Paper
    from publicpapers.service import new_id, utcnow

    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("row locks are a postgres behavior")
    session = client.app.state.Session()
    try:
        paper = Paper(
            id=new_id(),
            doi="10.9/boot-lock",
            title="Boot lock",
            authors=["Ada"],
            year=2020,
            field="biology",
            source="pmc_oa",
            public=True,
            content_hash="sha256:boot",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add(paper)
        session.flush()
        session.add(
            Item(
                id=new_id(),
                paper_id=paper.id,
                kind="question_extraction",
                position=1,
                text=question_item_text(
                    "improved after the first cohort. The treated group improved after adjustment "
                    "for age and site in the primary analysis of the full sample."
                ),
                is_hidden_test=False,
            )
        )
        session.commit()
    finally:
        session.close()
    other = engine.connect()
    started = time.monotonic()
    try:
        other.execute(text("BEGIN"))
        other.execute(text("SELECT id FROM items FOR UPDATE"))
        init_db(engine, corpus_indexes=False)
        elapsed = time.monotonic() - started
    finally:
        other.execute(text("ROLLBACK"))
        other.close()
    assert elapsed < 20
