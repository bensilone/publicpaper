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
