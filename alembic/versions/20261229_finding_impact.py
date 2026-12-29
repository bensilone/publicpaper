"""Stored impact scores for confirmed inconsistent findings.

Boot create_all and upgrade_schema add these columns in production. This
revision is a no-op when the columns already exist.

Revision ID: 20261229_finding_impact
Revises: 20261229_rate_limits
Create Date: 2026-12-29
"""

from alembic import op
import sqlalchemy as sa

revision = "20261229_finding_impact"
down_revision = "20261229_rate_limits"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {column["name"] for column in inspector.get_columns("items")} if "items" in set(inspector.get_table_names()) else set()
    if "impact_score" not in columns:
        op.add_column("items", sa.Column("impact_score", sa.Float(), nullable=True))
    if "discrepancy_rel" not in columns:
        op.add_column("items", sa.Column("discrepancy_rel", sa.Float(), nullable=True))
    indexes = {index["name"] for index in inspector.get_indexes("items")} if columns else set()
    if "ix_items_impact_score" not in indexes:
        op.create_index(
            "ix_items_impact_score",
            "items",
            ["impact_score"],
            unique=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "items" not in set(inspector.get_table_names()):
        return
    indexes = {index["name"] for index in inspector.get_indexes("items")}
    if "ix_items_impact_score" in indexes:
        op.drop_index("ix_items_impact_score", table_name="items")
    columns = {column["name"] for column in inspector.get_columns("items")}
    if "discrepancy_rel" in columns:
        op.drop_column("items", "discrepancy_rel")
    if "impact_score" in columns:
        op.drop_column("items", "impact_score")
