"""Private calibration bank and contributor quality tables.

Boot create_all and upgrade_schema create these tables and the nullable
items.calibration_bank_id column. This revision is a no-op when they exist.

Revision ID: 20261230_calibration_quality
Revises: 20261229_finding_impact
Create Date: 2026-12-30
"""

from alembic import op
import sqlalchemy as sa

revision = "20261230_calibration_quality"
down_revision = "20261229_finding_impact"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "calibration_bank_items" not in tables:
        op.create_table(
            "calibration_bank_items",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("slug", sa.String(80), nullable=False),
            sa.Column("kind", sa.String(32), nullable=False),
            sa.Column("text", sa.Text(), nullable=False),
            sa.Column("answer_key", sa.JSON(), nullable=False),
            sa.Column("template_id", sa.String(64), nullable=True),
            sa.Column("rotation_id", sa.String(64), nullable=False),
            sa.Column("active", sa.Boolean(), nullable=False),
            sa.Column("active_from", sa.DateTime(timezone=True), nullable=True),
            sa.Column("active_until", sa.DateTime(timezone=True), nullable=True),
            sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("slug", name="uq_calibration_bank_slug"),
        )
    if "contributor_quality" not in tables:
        op.create_table(
            "contributor_quality",
            sa.Column("contributor_id", sa.String(36), sa.ForeignKey("contributors.id"), primary_key=True),
            sa.Column("consensus_items", sa.Integer(), nullable=False),
            sa.Column("consensus_agreed", sa.Integer(), nullable=False),
            sa.Column("consensus_agreement_rate", sa.Float(), nullable=True),
            sa.Column("skip_count", sa.Integer(), nullable=False),
            sa.Column("lease_count", sa.Integer(), nullable=False),
            sa.Column("skip_rate", sa.Float(), nullable=True),
            sa.Column("not_applicable_count", sa.Integer(), nullable=False),
            sa.Column("submission_count", sa.Integer(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    if "items" in tables:
        columns = {column["name"] for column in inspector.get_columns("items")}
        if "calibration_bank_id" not in columns:
            op.add_column("items", sa.Column("calibration_bank_id", sa.String(36), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "items" in tables:
        columns = {column["name"] for column in inspector.get_columns("items")}
        if "calibration_bank_id" in columns:
            op.drop_column("items", "calibration_bank_id")
    if "contributor_quality" in tables:
        op.drop_table("contributor_quality")
    if "calibration_bank_items" in tables:
        op.drop_table("calibration_bank_items")
