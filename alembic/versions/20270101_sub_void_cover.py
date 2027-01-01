"""Covering index for assignment lookups of a contributor's submissions.

Postgres builds CREATE INDEX CONCURRENTLY outside a transaction. SQLite
already has ix_submissions_contributor_item, so this revision is a no-op
there. INCLUDE is Postgres-only.

Revision ID: 20270101_sub_void_cover
Revises: 20270101_pending_credits
Create Date: 2027-01-01
"""

from alembic import op
import sqlalchemy as sa

revision = "20270101_sub_void_cover"
down_revision = "20270101_pending_credits"
branch_labels = None
depends_on = None

INDEX = "ix_submissions_contributor_item_void"
CREATE_POSTGRES = (
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_submissions_contributor_item_void "
    "ON submissions (contributor_id, item_id) INCLUDE (voided_at, void_reason)"
)
DROP_POSTGRES = "DROP INDEX CONCURRENTLY IF EXISTS ix_submissions_contributor_item_void"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "submissions" not in set(inspector.get_table_names()):
        return
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute(CREATE_POSTGRES)
        return
    # SQLite has no INCLUDE. The existing (contributor_id, item_id) index
    # already serves the assignment lookup on that dialect.


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "submissions" not in set(inspector.get_table_names()):
        return
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute(DROP_POSTGRES)
        return
