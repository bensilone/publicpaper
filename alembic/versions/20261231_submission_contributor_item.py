"""Index submissions by contributor and item for frontier exclusion.

Revision ID: 20261231_submission_contributor_item
Revises: 20261231_frontier_candidate_paper_index
Create Date: 2026-12-31
"""

from alembic import op
import sqlalchemy as sa

revision = "20261231_submission_contributor_item"
down_revision = "20261231_frontier_candidate_paper_index"
branch_labels = None
depends_on = None

INDEX = "ix_submissions_contributor_item"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "submissions" not in set(inspector.get_table_names()):
        return
    names = {index["name"] for index in inspector.get_indexes("submissions")}
    if INDEX not in names:
        op.create_index(INDEX, "submissions", ["contributor_id", "item_id"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "submissions" not in set(inspector.get_table_names()):
        return
    names = {index["name"] for index in inspector.get_indexes("submissions")}
    if INDEX in names:
        op.drop_index(INDEX, table_name="submissions")
