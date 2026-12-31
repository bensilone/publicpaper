"""Cache table for precomputed finish-first assignment bands.

Boot create_all creates this table. Assignment no longer reads the row.
The table stays so a later drop can be its own migration.

Revision ID: 20261231_assignment_cohort_cache
Revises: 20261231_finish_first_indexes
Create Date: 2026-12-31
"""

from alembic import op
import sqlalchemy as sa

revision = "20261231_assignment_cohort_cache"
down_revision = "20261231_finish_first_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "assignment_cohort_cache" not in tables:
        op.create_table(
            "assignment_cohort_cache",
            sa.Column("name", sa.String(32), primary_key=True),
            sa.Column("bands", sa.JSON(), nullable=False),
            sa.Column("in_progress_count", sa.Integer(), nullable=False),
            sa.Column("frontier_size", sa.Integer(), nullable=False),
            sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("refresh_started_at", sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "assignment_cohort_cache" in tables:
        op.drop_table("assignment_cohort_cache")
