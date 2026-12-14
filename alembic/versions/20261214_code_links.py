"""Add code_links for pinned repository versions.

The application also creates this table on boot. This revision is safe to run
when the table is already there.

Revision ID: 20261214_code_links
Revises:
Create Date: 2026-12-14
"""

from alembic import op
import sqlalchemy as sa

revision = "20261214_code_links"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "code_links" in inspector.get_table_names():
        return
    op.create_table(
        "code_links",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("paper_id", sa.String(36), sa.ForeignKey("papers.id"), nullable=False),
        sa.Column("host", sa.String(32), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("pinned_version", sa.String(80), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("paper_id", "url", name="uq_code_links_paper_url"),
    )
    op.create_index("ix_code_links_paper", "code_links", ["paper_id"])


def downgrade() -> None:
    op.drop_index("ix_code_links_paper", table_name="code_links")
    op.drop_table("code_links")
