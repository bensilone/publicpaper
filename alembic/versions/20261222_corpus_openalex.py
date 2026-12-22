"""Partial index on corpus_papers.openalex_id for citation matching.

Web startup must not build this index: corpus_papers is millions of rows, and
CREATE INDEX during Cloud Run boot would exceed the startup probe. Postgres
builds it concurrently, outside a transaction. SQLite uses a normal CREATE
INDEX. The statement is a no-op when the index already exists.

Revision ID: 20261222_corpus_openalex
Revises: 20261222_citations
Create Date: 2026-12-22
"""

from alembic import op
import sqlalchemy as sa

revision = "20261222_corpus_openalex"
down_revision = "20261222_citations"
branch_labels = None
depends_on = None

INDEX_NAME = "ix_corpus_papers_openalex_id"
CREATE_SQLITE = (
    "CREATE INDEX IF NOT EXISTS ix_corpus_papers_openalex_id "
    "ON corpus_papers (openalex_id) WHERE openalex_id IS NOT NULL"
)
CREATE_POSTGRES = (
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_corpus_papers_openalex_id "
    "ON corpus_papers (openalex_id) WHERE openalex_id IS NOT NULL"
)
DROP_SQLITE = "DROP INDEX IF EXISTS ix_corpus_papers_openalex_id"
DROP_POSTGRES = "DROP INDEX CONCURRENTLY IF EXISTS ix_corpus_papers_openalex_id"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "corpus_papers" not in set(inspector.get_table_names()):
        return
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute(CREATE_POSTGRES)
        return
    op.execute(CREATE_SQLITE)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "corpus_papers" not in set(inspector.get_table_names()):
        return
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute(DROP_POSTGRES)
        return
    op.execute(DROP_SQLITE)
