"""One open lease per account and item, plus reopen handoff.

A GitHub account may hold several open leases, each on a distinct item.
The partial unique index blocks two unsubmitted, unreleased leases for the
same contributor and item. handed_at records that a reopen lease was already
returned, so a second bot on the same account does not receive it again.

Before the unique index is created, expired open rows are released and any
remaining duplicate open rows keep only the newest lease. Postgres builds
the unique index concurrently, outside a transaction. An INVALID leftover
from a failed concurrent build is dropped first. SQLite uses a normal
CREATE INDEX. Each statement is a no-op when the object already exists.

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

CLOSE_EXPIRED = """
UPDATE leases
SET released_at = expires_at,
    release_reason = 'expired'
WHERE submitted_at IS NULL
  AND released_at IS NULL
  AND expires_at <= CURRENT_TIMESTAMP
"""

DUPLICATE_OPEN = """
SELECT contributor_id, item_id
FROM leases
WHERE submitted_at IS NULL AND released_at IS NULL
GROUP BY contributor_id, item_id
HAVING COUNT(*) > 1
"""

OPEN_FOR_PAIR = """
SELECT id FROM leases
WHERE contributor_id = :contributor_id
  AND item_id = :item_id
  AND submitted_at IS NULL
  AND released_at IS NULL
ORDER BY created_at DESC, id DESC
"""

CLOSE_DUPLICATE = """
UPDATE leases
SET released_at = CURRENT_TIMESTAMP,
    release_reason = COALESCE(release_reason, 'duplicate')
WHERE id = :lease_id
"""


def _close_expired_and_duplicate_open_leases(bind) -> None:
    """Release expired open rows, then extra open rows for the same account and item."""
    bind.execute(sa.text(CLOSE_EXPIRED))
    extras = bind.execute(sa.text(DUPLICATE_OPEN)).all()
    for contributor_id, item_id in extras:
        rows = bind.execute(
            sa.text(OPEN_FOR_PAIR),
            {"contributor_id": contributor_id, "item_id": item_id},
        ).all()
        for (lease_id,) in rows[1:]:
            bind.execute(sa.text(CLOSE_DUPLICATE), {"lease_id": lease_id})


def _drop_invalid_postgres_index(bind) -> None:
    """Remove a failed concurrent build so the unique index can be created again."""
    row = bind.execute(
        sa.text(
            """
            SELECT idx.indisvalid
            FROM pg_class AS rel
            JOIN pg_namespace AS ns ON ns.oid = rel.relnamespace
            JOIN pg_index AS idx ON idx.indexrelid = rel.oid
            WHERE rel.relname = 'uq_lease_open_contributor_item'
              AND ns.nspname = current_schema()
            """
        )
    ).first()
    if row is not None and not row[0]:
        bind.execute(sa.text(DROP_POSTGRES))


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
    _close_expired_and_duplicate_open_leases(bind)
    postgres = bind.dialect.name == "postgresql"
    if postgres:
        with op.get_context().autocommit_block():
            _drop_invalid_postgres_index(op.get_bind())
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
