"""Partial sample_key indexes for recency=older and recency=newer corpus draws.

Assignment probes corpus_papers with era IN ('older', 'unknown') or
era IN ('newer', 'unknown') and ORDER BY sample_key LIMIT 1. A single
(era, sample_key) btree cannot return that order across two era values.
These partial indexes match each IN list and keep sample_key as the range.

Web startup skips corpus_papers indexes. The corpus job creates them.
Postgres builds them concurrently, outside a transaction. SQLite uses a
normal CREATE INDEX. Each statement is a no-op when the index already exists.

Revision ID: 20261225_corpus_era_indexes
Revises: 20261224_assignment_filters
Create Date: 2026-12-25
"""

from alembic import op
import sqlalchemy as sa

revision = "20261225_corpus_era_indexes"
down_revision = "20261224_assignment_filters"
branch_labels = None
depends_on = None

INDEXES = (
    (
        "ix_corpus_sample_older",
        "CREATE INDEX IF NOT EXISTS ix_corpus_sample_older ON corpus_papers (status, retracted, rich, sample_key) WHERE era IN ('older', 'unknown')",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_corpus_sample_older ON corpus_papers (status, retracted, rich, sample_key) WHERE era IN ('older', 'unknown')",
        "DROP INDEX IF EXISTS ix_corpus_sample_older",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_corpus_sample_older",
    ),
    (
        "ix_corpus_sample_newer",
        "CREATE INDEX IF NOT EXISTS ix_corpus_sample_newer ON corpus_papers (status, retracted, rich, sample_key) WHERE era IN ('newer', 'unknown')",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_corpus_sample_newer ON corpus_papers (status, retracted, rich, sample_key) WHERE era IN ('newer', 'unknown')",
        "DROP INDEX IF EXISTS ix_corpus_sample_newer",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_corpus_sample_newer",
    ),
    (
        "ix_corpus_sample_field_older",
        "CREATE INDEX IF NOT EXISTS ix_corpus_sample_field_older ON corpus_papers (status, retracted, field, rich, sample_key) WHERE era IN ('older', 'unknown')",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_corpus_sample_field_older ON corpus_papers (status, retracted, field, rich, sample_key) WHERE era IN ('older', 'unknown')",
        "DROP INDEX IF EXISTS ix_corpus_sample_field_older",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_corpus_sample_field_older",
    ),
    (
        "ix_corpus_sample_field_newer",
        "CREATE INDEX IF NOT EXISTS ix_corpus_sample_field_newer ON corpus_papers (status, retracted, field, rich, sample_key) WHERE era IN ('newer', 'unknown')",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_corpus_sample_field_newer ON corpus_papers (status, retracted, field, rich, sample_key) WHERE era IN ('newer', 'unknown')",
        "DROP INDEX IF EXISTS ix_corpus_sample_field_newer",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_corpus_sample_field_newer",
    ),
    (
        "ix_corpus_sample_era_older",
        "CREATE INDEX IF NOT EXISTS ix_corpus_sample_era_older ON corpus_papers (status, retracted, sample_key) WHERE era IN ('older', 'unknown')",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_corpus_sample_era_older ON corpus_papers (status, retracted, sample_key) WHERE era IN ('older', 'unknown')",
        "DROP INDEX IF EXISTS ix_corpus_sample_era_older",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_corpus_sample_era_older",
    ),
    (
        "ix_corpus_sample_era_newer",
        "CREATE INDEX IF NOT EXISTS ix_corpus_sample_era_newer ON corpus_papers (status, retracted, sample_key) WHERE era IN ('newer', 'unknown')",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_corpus_sample_era_newer ON corpus_papers (status, retracted, sample_key) WHERE era IN ('newer', 'unknown')",
        "DROP INDEX IF EXISTS ix_corpus_sample_era_newer",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_corpus_sample_era_newer",
    ),
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "corpus_papers" not in set(inspector.get_table_names()):
        return
    postgres = bind.dialect.name == "postgresql"
    for _name, sqlite_sql, postgres_sql, _drop_sqlite, _drop_postgres in INDEXES:
        if postgres:
            with op.get_context().autocommit_block():
                op.execute(postgres_sql)
        else:
            op.execute(sqlite_sql)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "corpus_papers" not in set(inspector.get_table_names()):
        return
    postgres = bind.dialect.name == "postgresql"
    for _name, _sqlite_sql, _postgres_sql, drop_sqlite, drop_postgres in INDEXES:
        if postgres:
            with op.get_context().autocommit_block():
                op.execute(drop_postgres)
        else:
            op.execute(drop_sqlite)
