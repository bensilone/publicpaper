"""Queue confirmed-check credits until a short ledger transaction writes them.

Boot create_all creates this table. This revision is a no-op when it already
exists.

Revision ID: 20270101_pending_credits
Revises: 20261231_submission_contributor_item
Create Date: 2027-01-01
"""

from alembic import op
import sqlalchemy as sa

revision = "20270101_pending_credits"
down_revision = "20261231_submission_contributor_item"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "pending_credits" in tables:
        return
    op.create_table(
        "pending_credits",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("contributor_id", sa.String(36), sa.ForeignKey("contributors.id"), nullable=False),
        sa.Column("item_id", sa.String(36), nullable=False),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("target_type", sa.String(32), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "contributor_id",
            "role",
            "target_type",
            "item_id",
            name="uq_pending_credits",
        ),
    )
    op.create_index("ix_pending_credits_contributor_id", "pending_credits", ["contributor_id"])
    op.create_index("ix_pending_credits_item_id", "pending_credits", ["item_id"])
    op.create_index("ix_pending_credits_created_at", "pending_credits", ["created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "pending_credits" not in set(inspector.get_table_names()):
        return
    op.drop_index("ix_pending_credits_created_at", table_name="pending_credits")
    op.drop_index("ix_pending_credits_item_id", table_name="pending_credits")
    op.drop_index("ix_pending_credits_contributor_id", table_name="pending_credits")
    op.drop_table("pending_credits")
