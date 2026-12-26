"""One open lease per account and item, plus reopen handoff.

A GitHub account may hold several open leases, each on a distinct item.
The partial unique index blocks two unsubmitted, unreleased leases for the
same contributor and item. handed_at records that a reopen lease was already
returned, so a second bot on the same account does not receive it again.

SQLite uses a normal CREATE INDEX. Postgres builds the unique index
concurrently, outside a transaction. Each statement is a no-op when the
object already exists.

Revision ID: 20261226_parallel_leases
Revises: 20261225_corpus_era_indexes
Create Date: 2026-12-26
"""

from alembic import op
import sqlalchemy as sa

revision = "20261226_parallel_leases"
down_revision = "20261225_corpus_era_indexes"
branch_labels = None
depends_on = None

SQLITE_INDEX = (
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_lease_open_contributor_item "
    "ON leases (contributor_id, item_id) "
    "WHERE submitted_at IS NULL AND released_at IS NULL"
)
POSTGRES_INDEX = (
    "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS uq_lease_open_contributor_item "
    "ON leases (contributor_id, item_id) "
    "WHERE submitted_at IS NULL AND released_at IS NULL"
)
DROP_SQLITE = "DROP INDEX IF EXISTS uq_lease_open_contributor_item"
DROP_POSTGRES = "DROP INDEX CONCURRENTLY IF EXISTS uq_lease_open_contributor_item"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "leases" not in tables:
        return
    columns = {column["name"] for column in inspector.get_columns("leases")}
    if "handed_at" not in columns:
        if bind.dialect.name == "postgresql":
            op.execute("ALTER TABLE leases ADD COLUMN IF NOT EXISTS handed_at TIMESTAMPTZ")
        else:
            op.execute("ALTER TABLE leases ADD COLUMN handed_at DATETIME")
    postgres = bind.dialect.name == "postgresql"
    if postgres:
        with op.get_context().autocommit_block():
            op.execute(POSTGRES_INDEX)
    else:
        op.execute(SQLITE_INDEX)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "leases" not in set(inspector.get_table_names()):
        return
    postgres = bind.dialect.name == "postgresql"
    if postgres:
        with op.get_context().autocommit_block():
            op.execute(DROP_POSTGRES)
    else:
        op.execute(DROP_SQLITE)
