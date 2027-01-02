"""Boot must not lock corpus_papers when its indexes already exist."""

import threading
import time

import pytest
from sqlalchemy import event, text

from publicpapers.db import init_db


def test_web_boot_does_not_index_corpus_openalex_id(client):
    engine = client.app.state.engine
    init_db(engine, corpus_indexes=False)
    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    try:
        init_db(engine, corpus_indexes=False)
    finally:
        event.remove(engine, "before_cursor_execute", before)
    created = [
        statement
        for statement in seen
        if "CREATE INDEX" in statement.upper() and "openalex_id" in statement.lower()
    ]
    assert created == []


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


def test_corpus_index_build_does_not_block_writers(client):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("concurrent index builds are a postgres behavior")
    init_db(engine)
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS ix_corpus_papers_paper_id"))
        conn.execute(
            text(
                """
                INSERT INTO corpus_papers (
                  id, title, year, field, redistributable, source, source_url,
                  has_tables, has_supplementary, has_statistics, n_refs, checkable,
                  rich, priority, status, sample_key, era, retracted, enrichment_pending,
                  created_at, updated_at
                )
                SELECT
                  lpad(i::text, 36, '0'),
                  'Paper ' || i,
                  2020,
                  'biology',
                  false,
                  'europepmc',
                  'https://example.test/' || i,
                  false, false, false, 0, false,
                  false,
                  0,
                  'indexed',
                  i,
                  'newer',
                  false,
                  false,
                  NOW(),
                  NOW()
                FROM generate_series(1, 20000) AS s(i)
                """
            )
        )

    stop = {"flag": False}
    failures: list[str] = []

    def writer():
        other = engine.connect()
        offset = 0
        try:
            while not stop["flag"]:
                try:
                    other.execute(text("SET lock_timeout = '2s'"))
                    other.execute(
                        text(
                            "UPDATE corpus_papers SET priority = priority "
                            "WHERE id = (SELECT id FROM corpus_papers OFFSET :off LIMIT 1)"
                        ),
                        {"off": offset % 100},
                    )
                    other.commit()
                except Exception as exc:
                    other.rollback()
                    failures.append(str(exc).splitlines()[0])
                offset += 1
                time.sleep(0.02)
        finally:
            other.close()

    worker = threading.Thread(target=writer)
    worker.start()
    time.sleep(0.1)
    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    started = time.monotonic()
    try:
        from publicpapers.db import ensure_corpus_paper_id_index

        ensure_corpus_paper_id_index(engine)
        elapsed = time.monotonic() - started
    finally:
        event.remove(engine, "before_cursor_execute", before)
        stop["flag"] = True
        worker.join()
    assert elapsed < 30
    assert failures == []
    created = [statement for statement in seen if "CREATE INDEX" in statement.upper()]
    assert created
    assert all("CONCURRENTLY" in statement.upper() for statement in created)
    with engine.connect() as conn:
        valid = conn.execute(
            text(
                """
                SELECT idx.indisvalid
                FROM pg_class AS rel
                JOIN pg_index AS idx ON idx.indexrelid = rel.oid
                WHERE rel.relname = 'ix_corpus_papers_paper_id'
                """
            )
        ).scalar()
    assert valid is True


def test_corpus_era_index_build_uses_concurrently(client):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("concurrent index builds are a postgres behavior")
    init_db(engine)
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS ix_corpus_sample_older"))
    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    try:
        init_db(engine)
    finally:
        event.remove(engine, "before_cursor_execute", before)
    created = [statement for statement in seen if "ix_corpus_sample_older" in statement and "CREATE INDEX" in statement.upper()]
    assert created
    assert all("CONCURRENTLY" in statement.upper() for statement in created)
    with engine.connect() as conn:
        valid = conn.execute(
            text(
                """
                SELECT idx.indisvalid
                FROM pg_class AS rel
                JOIN pg_index AS idx ON idx.indexrelid = rel.oid
                WHERE rel.relname = 'ix_corpus_sample_older'
                """
            )
        ).scalar()
    assert valid is True


def _index_valid(conn, name: str):
    return conn.execute(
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


def test_concurrent_index_build_waits_without_a_five_second_lock_timeout(client):
    """Concurrent boot indexes wait for locks and restore the pooled timeouts.

    A 5s lock_timeout cancelled CREATE INDEX CONCURRENTLY under load and left
    the indexes INVALID. Ordinary DDL still gives up after 5s.
    """
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("concurrent index timeouts are a postgres check")
    from publicpapers.db import (
        _CONCURRENT_INDEX_STATEMENT_TIMEOUT,
        _apply_concurrent_index_timeouts,
        _current_statement_timeout,
        _drop_invalid_index,
        _restore_concurrent_index_timeouts,
        _run_ddl,
        init_db,
    )

    init_db(engine, corpus_indexes=False)
    helper = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        helper.execute(text("SET statement_timeout = '12s'"))
        previous = _current_statement_timeout(helper)
        _apply_concurrent_index_timeouts(helper)
        lock_timeout = helper.execute(text("SHOW lock_timeout")).scalar()
        statement_timeout = helper.execute(text("SHOW statement_timeout")).scalar()
        assert lock_timeout in {"0", "0ms"}
        assert statement_timeout in {_CONCURRENT_INDEX_STATEMENT_TIMEOUT, "8min", "480s", "480000ms"}
        _restore_concurrent_index_timeouts(helper, previous)
        assert helper.execute(text("SHOW statement_timeout")).scalar() in {"12s", "12000ms"}
        assert helper.execute(text("SHOW lock_timeout")).scalar() in {"0", "0ms"}
    finally:
        helper.execute(text("RESET statement_timeout"))
        helper.execute(text("RESET lock_timeout"))
        helper.close()

    with engine.begin() as conn:
        conn.execute(text('DROP INDEX IF EXISTS "ix_leases_contributor_item"'))
    seen: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    try:
        init_db(engine, corpus_indexes=False)
    finally:
        event.remove(engine, "before_cursor_execute", before)
    concurrent = [statement for statement in seen if "CREATE INDEX CONCURRENTLY" in statement.upper()]
    assert concurrent
    timeout_sql = " ".join(seen).lower()
    assert "set lock_timeout = 0" in timeout_sql
    assert "set statement_timeout = '8min'" in timeout_sql
    with engine.connect() as conn:
        assert _index_valid(conn, "ix_leases_contributor_item") is True
        assert conn.execute(text("SHOW lock_timeout")).scalar() in {"0", "0ms"}

    seen.clear()
    event.listen(engine, "before_cursor_execute", before)
    try:
        _run_ddl(engine, "CREATE TABLE IF NOT EXISTS boot_ddl_timeout_probe (id INTEGER)")
    finally:
        event.remove(engine, "before_cursor_execute", before)
    ordinary = " ".join(seen).lower()
    assert "set local lock_timeout = '5s'" in ordinary
    assert "set statement_timeout = '8min'" not in ordinary
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS boot_ddl_timeout_probe"))

    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_boot_invalid_drop_probe ON leases (release_reason)"
            )
        )
        conn.execute(
            text(
                """
                UPDATE pg_index
                SET indisvalid = false
                WHERE indexrelid = 'ix_boot_invalid_drop_probe'::regclass
                """
            )
        )
    seen.clear()
    event.listen(engine, "before_cursor_execute", before)
    try:
        _drop_invalid_index(engine, "ix_boot_invalid_drop_probe")
    finally:
        event.remove(engine, "before_cursor_execute", before)
    drop_sql = " ".join(seen).lower()
    assert "drop index concurrently" in drop_sql
    assert "set lock_timeout = 0" in drop_sql
    assert "set statement_timeout = '8min'" in drop_sql
    with engine.connect() as conn:
        present = conn.execute(
            text("SELECT 1 FROM pg_class WHERE relname = 'ix_boot_invalid_drop_probe'")
        ).first()
        assert present is None
        assert conn.execute(text("SHOW lock_timeout")).scalar() in {"0", "0ms"}


def test_concurrent_index_build_survives_a_lock_held_past_five_seconds(client):
    """A ShareLock held longer than 5s must not cancel the concurrent build."""
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("concurrent index lock waits are a postgres check")
    from publicpapers.db import _run_concurrent_index, init_db

    init_db(engine, corpus_indexes=False)
    with engine.begin() as conn:
        conn.execute(text('DROP INDEX IF EXISTS "ix_leases_contributor_item"'))
    holder = engine.connect()
    worker_error: list[BaseException] = []
    worker = None

    def build():
        try:
            _run_concurrent_index(
                engine,
                "CREATE INDEX IF NOT EXISTS ix_leases_contributor_item "
                "ON leases (contributor_id, item_id)",
            )
        except BaseException as exc:
            worker_error.append(exc)

    try:
        holder.execute(text("BEGIN"))
        holder.execute(text("LOCK TABLE leases IN SHARE MODE"))
        worker = threading.Thread(target=build)
        worker.start()
        time.sleep(6.2)
        holder.execute(text("ROLLBACK"))
        worker.join(timeout=30)
    finally:
        try:
            holder.execute(text("ROLLBACK"))
        except Exception:
            pass
        holder.close()
    assert worker_error == []
    assert worker is not None and not worker.is_alive()
    with engine.connect() as conn:
        assert _index_valid(conn, "ix_leases_contributor_item") is True
        assert conn.execute(text("SHOW lock_timeout")).scalar() in {"0", "0ms"}
