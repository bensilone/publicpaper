"""Layer 2 paper_reviews table.

Boot create_all is what creates this in production. This revision is a
no-op when the table already exists.

Revision ID: 20261228_paper_reviews
Revises: 20261226_parallel_leases
Create Date: 2026-12-28
"""

from alembic import op
import sqlalchemy as sa

revision = "20261228_paper_reviews"
down_revision = "20261226_parallel_leases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "paper_reviews" in tables:
        return
    op.create_table(
        "paper_reviews",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("paper_id", sa.String(36), sa.ForeignKey("papers.id"), nullable=False),
        sa.Column("contributor_id", sa.String(36), sa.ForeignKey("contributors.id"), nullable=False),
        sa.Column("model", sa.String(200), nullable=False),
        sa.Column("model_family", sa.String(32), nullable=False),
        sa.Column("study_design", sa.String(32), nullable=False),
        sa.Column("claims_match_results", sa.String(32), nullable=False),
        sa.Column("evidence_strength", sa.String(32), nullable=False),
        sa.Column("data_available", sa.Boolean(), nullable=False),
        sa.Column("code_available", sa.Boolean(), nullable=False),
        sa.Column("preregistered", sa.Boolean(), nullable=False),
        sa.Column("conflicts_disclosed", sa.Boolean(), nullable=False),
        sa.Column("sample_size_summary", sa.String(200), nullable=False),
        sa.Column("core_claims", sa.JSON(), nullable=False),
        sa.Column("key_limitations", sa.JSON(), nullable=False),
        sa.Column("open_questions", sa.JSON(), nullable=False),
        sa.Column("key_concepts", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("voided_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_paper_reviews_paper_id", "paper_reviews", ["paper_id"])
    op.create_index("ix_paper_reviews_contributor_id", "paper_reviews", ["contributor_id"])
    op.create_index("ix_paper_reviews_model_family", "paper_reviews", ["model_family"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "paper_reviews" not in set(inspector.get_table_names()):
        return
    op.drop_table("paper_reviews")
