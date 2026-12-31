"""Index frontier candidates by paper for preference-scoped assignment reads.

Revision ID: 20261231_frontier_candidate_paper_index
Revises: 20261231_assignment_frontier
Create Date: 2026-12-31
"""

from alembic import op
import sqlalchemy as sa

revision = "20261231_frontier_candidate_paper_index"
down_revision = "20261231_assignment_frontier"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "assignment_frontier_items" not in set(inspector.get_table_names()):
        return
    names = {index["name"] for index in inspector.get_indexes("assignment_frontier_items")}
    if "ix_assignment_frontier_items_generation_paper" not in names:
        op.create_index(
            "ix_assignment_frontier_items_generation_paper",
            "assignment_frontier_items",
            ["generation", "paper_id", "kind"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "assignment_frontier_items" not in set(inspector.get_table_names()):
        return
    names = {index["name"] for index in inspector.get_indexes("assignment_frontier_items")}
    if "ix_assignment_frontier_items_generation_paper" in names:
        op.drop_index(
            "ix_assignment_frontier_items_generation_paper",
            table_name="assignment_frontier_items",
        )
