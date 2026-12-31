"""Precomputed assignment frontier tables.

Boot create_all creates these tables. This revision is a no-op when they
already exist. Indexes are ordinary CREATE INDEX statements on small tables.

Revision ID: 20261231_assignment_frontier
Revises: 20261231_assignment_cohort_cache
Create Date: 2026-12-31
"""

from alembic import op
import sqlalchemy as sa

revision = "20261231_assignment_frontier"
down_revision = "20261231_assignment_cohort_cache"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "assignment_frontier_state" not in tables:
        op.create_table(
            "assignment_frontier_state",
            sa.Column("name", sa.String(32), primary_key=True),
            sa.Column("generation", sa.Integer(), nullable=False),
            sa.Column("in_progress_count", sa.Integer(), nullable=False),
            sa.Column("paper_count", sa.Integer(), nullable=False),
            sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        )
    if "assignment_frontier" not in tables:
        op.create_table(
            "assignment_frontier",
            sa.Column("paper_id", sa.String(36), primary_key=True),
            sa.Column("generation", sa.Integer(), primary_key=True),
            sa.Column("band", sa.Integer(), nullable=False),
            sa.Column("rank", sa.Integer(), nullable=False),
            sa.Column("remaining", sa.Float(), nullable=False),
            sa.Column("open_items", sa.Integer(), nullable=False),
            sa.Column("open_nonref", sa.Integer(), nullable=False),
            sa.Column("needs_second_family", sa.Boolean(), nullable=False),
            sa.Column("sample_key", sa.Integer(), nullable=False),
            sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        )
    inspector = sa.inspect(bind)
    indexes = set()
    if "assignment_frontier" in set(inspector.get_table_names()):
        indexes = {index["name"] for index in inspector.get_indexes("assignment_frontier")}
    if "ix_assignment_frontier_generation_band_rank" not in indexes:
        op.create_index(
            "ix_assignment_frontier_generation_band_rank",
            "assignment_frontier",
            ["generation", "band", "rank"],
        )
    if "ix_assignment_frontier_generation_paper" not in indexes:
        op.create_index(
            "ix_assignment_frontier_generation_paper",
            "assignment_frontier",
            ["generation", "paper_id"],
        )
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "assignment_frontier_items" not in tables:
        op.create_table(
            "assignment_frontier_items",
            sa.Column("item_id", sa.String(36), primary_key=True),
            sa.Column("generation", sa.Integer(), primary_key=True),
            sa.Column("paper_id", sa.String(36), nullable=False),
            sa.Column("band", sa.Integer(), nullable=False),
            sa.Column("paper_rank", sa.Integer(), nullable=False),
            sa.Column("kind", sa.String(32), nullable=False),
            sa.Column("sample_key", sa.Integer(), nullable=False),
            sa.Column("other_touches", sa.Integer(), nullable=False),
            sa.Column("families", sa.String(160), nullable=False),
            sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        )
    inspector = sa.inspect(bind)
    item_indexes = set()
    if "assignment_frontier_items" in set(inspector.get_table_names()):
        item_indexes = {
            index["name"] for index in inspector.get_indexes("assignment_frontier_items")
        }
    if "ix_assignment_frontier_items_generation_band_rank" not in item_indexes:
        op.create_index(
            "ix_assignment_frontier_items_generation_band_rank",
            "assignment_frontier_items",
            ["generation", "band", "paper_rank", "sample_key"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "assignment_frontier_items" in tables:
        op.drop_table("assignment_frontier_items")
    if "assignment_frontier" in tables:
        op.drop_table("assignment_frontier")
    if "assignment_frontier_state" in tables:
        op.drop_table("assignment_frontier_state")
