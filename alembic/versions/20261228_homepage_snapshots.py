"""Homepage snapshot table.

Boot create_all is what creates this in production. This revision is a
no-op when the table already exists.

Revision ID: 20261228_homepage_snapshots
Revises: 20261228_paper_reviews
Create Date: 2026-12-28
"""

from alembic import op
import sqlalchemy as sa

revision = "20261228_homepage_snapshots"
down_revision = "20261228_paper_reviews"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "homepage_snapshots" in set(inspector.get_table_names()):
        return
    json_type = sa.JSON()
    if bind.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import JSONB

        json_type = JSONB()
    op.create_table(
        "homepage_snapshots",
        sa.Column("name", sa.String(32), primary_key=True),
        sa.Column("payload", json_type, nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("refresh_started_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "homepage_snapshots" not in set(inspector.get_table_names()):
        return
    op.drop_table("homepage_snapshots")
