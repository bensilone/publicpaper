"""Citation counts and assignment filter indexes.

cited_by_count is nullable so adding it does not rewrite corpus_papers.
Web startup adds the columns. Corpus indexes are built concurrently on
Postgres. SQLite uses a normal CREATE INDEX.

Revision ID: 20261224_assignment_filters
Revises: 20261222_corpus_openalex
Create Date: 2026-12-24
"""

from alembic import op
import sqlalchemy as sa

revision = "20261224_assignment_filters"
down_revision = "20261222_corpus_openalex"
branch_labels = None
depends_on = None

INDEXES = (
    (
        "ix_papers_topic_subfield_id",
        "CREATE INDEX IF NOT EXISTS ix_papers_topic_subfield_id ON papers (topic_subfield_id)",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_papers_topic_subfield_id ON papers (topic_subfield_id)",
        "DROP INDEX IF EXISTS ix_papers_topic_subfield_id",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_papers_topic_subfield_id",
    ),
    (
        "ix_papers_topic_field_id",
        "CREATE INDEX IF NOT EXISTS ix_papers_topic_field_id ON papers (topic_field_id)",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_papers_topic_field_id ON papers (topic_field_id)",
        "DROP INDEX IF EXISTS ix_papers_topic_field_id",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_papers_topic_field_id",
    ),
    (
        "ix_papers_cited_by_count",
        "CREATE INDEX IF NOT EXISTS ix_papers_cited_by_count ON papers (cited_by_count)",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_papers_cited_by_count ON papers (cited_by_count)",
        "DROP INDEX IF EXISTS ix_papers_cited_by_count",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_papers_cited_by_count",
    ),
    (
        "ix_papers_subfield_cited",
        "CREATE INDEX IF NOT EXISTS ix_papers_subfield_cited ON papers (topic_subfield_id, cited_by_count)",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_papers_subfield_cited ON papers (topic_subfield_id, cited_by_count)",
        "DROP INDEX IF EXISTS ix_papers_subfield_cited",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_papers_subfield_cited",
    ),
    (
        "ix_corpus_sample_subfield",
        "CREATE INDEX IF NOT EXISTS ix_corpus_sample_subfield ON corpus_papers (status, retracted, topic_subfield_id, sample_key)",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_corpus_sample_subfield ON corpus_papers (status, retracted, topic_subfield_id, sample_key)",
        "DROP INDEX IF EXISTS ix_corpus_sample_subfield",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_corpus_sample_subfield",
    ),
    (
        "ix_corpus_sample_cited",
        "CREATE INDEX IF NOT EXISTS ix_corpus_sample_cited ON corpus_papers (status, retracted, cited_by_count, sample_key)",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_corpus_sample_cited ON corpus_papers (status, retracted, cited_by_count, sample_key)",
        "DROP INDEX IF EXISTS ix_corpus_sample_cited",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_corpus_sample_cited",
    ),
    (
        "ix_corpus_subfield_cited_sample",
        "CREATE INDEX IF NOT EXISTS ix_corpus_subfield_cited_sample ON corpus_papers (status, retracted, topic_subfield_id, cited_by_count, sample_key)",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_corpus_subfield_cited_sample ON corpus_papers (status, retracted, topic_subfield_id, cited_by_count, sample_key)",
        "DROP INDEX IF EXISTS ix_corpus_subfield_cited_sample",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_corpus_subfield_cited_sample",
    ),
    (
        "ix_corpus_unopened_subfield_sample",
        "CREATE INDEX IF NOT EXISTS ix_corpus_unopened_subfield_sample ON corpus_papers (topic_subfield_id, sample_key) WHERE paper_id IS NULL AND status = 'indexed' AND retracted = false",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_corpus_unopened_subfield_sample ON corpus_papers (topic_subfield_id, sample_key) WHERE paper_id IS NULL AND status = 'indexed' AND retracted = false",
        "DROP INDEX IF EXISTS ix_corpus_unopened_subfield_sample",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_corpus_unopened_subfield_sample",
    ),
    (
        "ix_corpus_unopened_subfield_cited_sample",
        "CREATE INDEX IF NOT EXISTS ix_corpus_unopened_subfield_cited_sample ON corpus_papers (topic_subfield_id, cited_by_count, sample_key) WHERE paper_id IS NULL AND status = 'indexed' AND retracted = false",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_corpus_unopened_subfield_cited_sample ON corpus_papers (topic_subfield_id, cited_by_count, sample_key) WHERE paper_id IS NULL AND status = 'indexed' AND retracted = false",
        "DROP INDEX IF EXISTS ix_corpus_unopened_subfield_cited_sample",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_corpus_unopened_subfield_cited_sample",
    ),
    (
        "ix_corpus_unopened_cited_sample",
        "CREATE INDEX IF NOT EXISTS ix_corpus_unopened_cited_sample ON corpus_papers (cited_by_count, sample_key) WHERE paper_id IS NULL AND status = 'indexed' AND retracted = false",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_corpus_unopened_cited_sample ON corpus_papers (cited_by_count, sample_key) WHERE paper_id IS NULL AND status = 'indexed' AND retracted = false",
        "DROP INDEX IF EXISTS ix_corpus_unopened_cited_sample",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_corpus_unopened_cited_sample",
    ),
    (
        "ix_corpus_unopened_topic_field_sample",
        "CREATE INDEX IF NOT EXISTS ix_corpus_unopened_topic_field_sample ON corpus_papers (topic_field_id, sample_key) WHERE paper_id IS NULL AND status = 'indexed' AND retracted = false",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_corpus_unopened_topic_field_sample ON corpus_papers (topic_field_id, sample_key) WHERE paper_id IS NULL AND status = 'indexed' AND retracted = false",
        "DROP INDEX IF EXISTS ix_corpus_unopened_topic_field_sample",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_corpus_unopened_topic_field_sample",
    ),
    (
        "ix_corpus_cited_null",
        "CREATE INDEX IF NOT EXISTS ix_corpus_cited_null ON corpus_papers (id) WHERE cited_by_count IS NULL",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_corpus_cited_null ON corpus_papers (id) WHERE cited_by_count IS NULL",
        "DROP INDEX IF EXISTS ix_corpus_cited_null",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_corpus_cited_null",
    ),
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    for table in ("papers", "corpus_papers"):
        if table not in tables:
            continue
        columns = {column["name"] for column in inspector.get_columns(table)}
        if "cited_by_count" not in columns:
            op.add_column(table, sa.Column("cited_by_count", sa.Integer(), nullable=True))
    postgres = bind.dialect.name == "postgresql"
    for _name, sqlite_sql, postgres_sql, _drop_sqlite, _drop_postgres in INDEXES:
        if "corpus_papers" in sqlite_sql and "corpus_papers" not in tables:
            continue
        if "papers" in sqlite_sql and "papers" not in tables and "corpus_papers" not in sqlite_sql:
            continue
        if postgres:
            with op.get_context().autocommit_block():
                op.execute(postgres_sql)
        else:
            op.execute(sqlite_sql)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    postgres = bind.dialect.name == "postgresql"
    for _name, _sqlite_sql, _postgres_sql, drop_sqlite, drop_postgres in INDEXES:
        if postgres:
            with op.get_context().autocommit_block():
                op.execute(drop_postgres)
        else:
            op.execute(drop_sqlite)
    for table in ("papers", "corpus_papers"):
        if table not in tables:
            continue
        columns = {column["name"] for column in inspector.get_columns(table)}
        if "cited_by_count" in columns:
            op.drop_column(table, "cited_by_count")
