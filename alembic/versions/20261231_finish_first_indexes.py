"""Partial index for unconfirmed public papers used by finish-first assignment.

Ranking and the open-paper cap read papers that are public and not yet
confirmed. The partial index stays small as papers finish. Postgres builds
it concurrently, outside a transaction. SQLite uses a normal CREATE INDEX.
Each statement is a no-op when the index already exists.

Revision ID: 20261231_finish_first_indexes
Revises: 20261230_reference_check_cache
Create Date: 2026-12-31
"""

from alembic import op
import sqlalchemy as sa

revision = "20261231_finish_first_indexes"
down_revision = "20261230_reference_check_cache"
branch_labels = None
depends_on = None

SQLITE_INDEX = (
    "CREATE INDEX IF NOT EXISTS ix_papers_unconfirmed_open "
    "ON papers (id) WHERE public = true AND confirmed_at IS NULL"
)
POSTGRES_INDEX = (
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_papers_unconfirmed_open "
    "ON papers (id) WHERE public = true AND confirmed_at IS NULL"
)
DROP_SQLITE = "DROP INDEX IF EXISTS ix_papers_unconfirmed_open"
DROP_POSTGRES = "DROP INDEX CONCURRENTLY IF EXISTS ix_papers_unconfirmed_open"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "papers" not in set(inspector.get_table_names()):
        return
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute(POSTGRES_INDEX)
        return
    op.execute(SQLITE_INDEX)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "papers" not in set(inspector.get_table_names()):
        return
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute(DROP_POSTGRES)
        return
    op.execute(DROP_SQLITE)
