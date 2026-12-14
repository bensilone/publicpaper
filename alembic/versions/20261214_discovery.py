"""Discovery tables. Boot create_all is what creates these in production.

This revision is a no-op when the tables already exist.

Revision ID: 20261214_discovery
Revises: 20261214_code_links
Create Date: 2026-12-14
"""

from alembic import op
import sqlalchemy as sa

revision = "20261214_discovery"
down_revision = "20261214_code_links"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "contributions" not in tables:
        op.create_table(
            "contributions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("contributor_id", sa.String(36), sa.ForeignKey("contributors.id"), nullable=False),
            sa.Column("role", sa.String(32), nullable=False),
            sa.Column("target_type", sa.String(32), nullable=False),
            sa.Column("target_id", sa.String(36), nullable=False),
            sa.Column("summary", sa.Text(), nullable=False),
            sa.Column("corrects_id", sa.String(36), nullable=True),
            sa.Column("seq", sa.Integer(), nullable=False),
            sa.Column("prev_hash", sa.String(64), nullable=False),
            sa.Column("row_hash", sa.String(64), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("seq"),
        )
    if "open_questions" not in tables:
        op.create_table(
            "open_questions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("paper_id", sa.String(36), sa.ForeignKey("papers.id"), nullable=False),
            sa.Column("quote", sa.Text(), nullable=False),
            sa.Column("pointer", sa.Text(), nullable=False),
            sa.Column("question", sa.Text(), nullable=False),
            sa.Column("kind", sa.String(32), nullable=False),
            sa.Column("field", sa.String(32), nullable=False),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("support_ids", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        )
    if "leads" not in tables:
        op.create_table(
            "leads",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("question_id", sa.String(36), sa.ForeignKey("open_questions.id"), nullable=False),
            sa.Column("paper_id", sa.String(36), sa.ForeignKey("papers.id"), nullable=False),
            sa.Column("proposer_id", sa.String(36), sa.ForeignKey("contributors.id"), nullable=False),
            sa.Column("relation", sa.String(16), nullable=False),
            sa.Column("parent_id", sa.String(36), nullable=True),
            sa.Column("claim", sa.Text(), nullable=False),
            sa.Column("reasoning", sa.Text(), nullable=False),
            sa.Column("materials", sa.JSON(), nullable=False),
            sa.Column("how_to_check", sa.Text(), nullable=False),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("public_at", sa.DateTime(timezone=True), nullable=True),
        )
    if bind.dialect.name == "postgresql":
        row = bind.execute(
            sa.text(
                """
                SELECT character_maximum_length
                FROM information_schema.columns
                WHERE table_name = 'items' AND column_name = 'kind'
                """
            )
        ).first()
        if row is not None and row[0] is not None and int(row[0]) < 32:
            op.execute("ALTER TABLE items ALTER COLUMN kind TYPE VARCHAR(32)")


def downgrade() -> None:
    op.drop_table("leads")
    op.drop_table("open_questions")
    op.drop_table("contributions")
