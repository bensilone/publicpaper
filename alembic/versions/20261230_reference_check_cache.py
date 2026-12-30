"""Cache table for OpenAlex reference-check payloads.

Boot create_all creates this table. This revision is a no-op when it exists.

Revision ID: 20261230_reference_check_cache
Revises: 20261230_calibration_quality
Create Date: 2026-12-30
"""

from alembic import op
import sqlalchemy as sa

revision = "20261230_reference_check_cache"
down_revision = "20261230_calibration_quality"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "reference_check_cache" not in tables:
        op.create_table(
            "reference_check_cache",
            sa.Column("text_hash", sa.String(64), primary_key=True),
            sa.Column("payload", sa.JSON(), nullable=False),
            sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "reference_check_cache" in tables:
        op.drop_table("reference_check_cache")
