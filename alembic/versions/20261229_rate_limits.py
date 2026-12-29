"""Sliding-window rate limit counters.

Boot create_all is what creates this table in production. This revision is a
no-op when the table already exists.

Revision ID: 20261229_rate_limits
Revises: 20261229_api_token_expiry
Create Date: 2026-12-29
"""

from alembic import op
import sqlalchemy as sa

revision = "20261229_rate_limits"
down_revision = "20261229_api_token_expiry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "rate_limit_windows" in set(inspector.get_table_names()):
        return
    op.create_table(
        "rate_limit_windows",
        sa.Column("bucket", sa.String(160), primary_key=True),
        sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("current_count", sa.Integer(), nullable=False),
        sa.Column("previous_count", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "rate_limit_windows" in set(inspector.get_table_names()):
        op.drop_table("rate_limit_windows")
