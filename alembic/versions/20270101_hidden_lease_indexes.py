"""Partial index for live hidden tests, and contributor/item lease lookups.

Production creates these at boot from publicpapers.db. This revision is the
same DDL for environments that still run Alembic. Postgres builds each index
concurrently, outside a transaction. SQLite uses a normal CREATE INDEX.

Revision ID: 20270101_hidden_lease_indexes
Revises: 20270101_sub_void_cover
Create Date: 2027-01-01
"""

from alembic import op
import sqlalchemy as sa

revision = "20270101_hidden_lease_indexes"
down_revision = "20270101_sub_void_cover"
branch_labels = None
depends_on = None

INDEXES = (
    (
        "CREATE INDEX IF NOT EXISTS ix_items_hidden_active "
        "ON items (id) WHERE is_hidden_test IS TRUE AND retired_at IS NULL",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_items_hidden_active "
        "ON items (id) WHERE is_hidden_test IS TRUE AND retired_at IS NULL",
        "DROP INDEX IF EXISTS ix_items_hidden_active",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_items_hidden_active",
        "items",
    ),
    (
        "CREATE INDEX IF NOT EXISTS ix_leases_contributor_item "
        "ON leases (contributor_id, item_id)",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_leases_contributor_item "
        "ON leases (contributor_id, item_id)",
        "DROP INDEX IF EXISTS ix_leases_contributor_item",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_leases_contributor_item",
        "leases",
    ),
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    postgres = bind.dialect.name == "postgresql"
    for sqlite_sql, postgres_sql, _drop_sqlite, _drop_postgres, table in INDEXES:
        if table not in tables:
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
    for _sqlite_sql, _postgres_sql, drop_sqlite, drop_postgres, table in INDEXES:
        if table not in tables:
            continue
        if postgres:
            with op.get_context().autocommit_block():
                op.execute(drop_postgres)
        else:
            op.execute(drop_sqlite)
