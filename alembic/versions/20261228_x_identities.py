"""Nullable GitHub identity columns and optional X identity columns.

Production boot uses create_all plus upgrade_schema. This revision records
the same change for anyone who still runs Alembic.

Revision ID: 20261228_x_identities
Revises: 20261228_homepage_snapshots
Create Date: 2026-12-28
"""

from alembic import op
import sqlalchemy as sa

revision = "20261228_x_identities"
down_revision = "20261228_homepage_snapshots"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "contributors" not in set(inspector.get_table_names()):
        return
    columns = {column["name"] for column in inspector.get_columns("contributors")}
    if "x_id" not in columns:
        op.add_column("contributors", sa.Column("x_id", sa.String(64), nullable=True))
    if "x_username" not in columns:
        op.add_column("contributors", sa.Column("x_username", sa.String(64), nullable=True))
    if "x_created_at" not in columns:
        op.add_column("contributors", sa.Column("x_created_at", sa.DateTime(timezone=True), nullable=True))
    if bind.dialect.name == "postgresql":
        op.alter_column("contributors", "github_id", existing_type=sa.String(64), nullable=True)
        op.alter_column("contributors", "github_login", existing_type=sa.String(64), nullable=True)
        op.alter_column("contributors", "github_created_at", existing_type=sa.DateTime(timezone=True), nullable=True)
    op.create_index("ix_contributors_x_id", "contributors", ["x_id"], unique=True)
    op.create_index("ix_contributors_x_username", "contributors", ["x_username"], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "contributors" not in set(inspector.get_table_names()):
        return
    op.drop_index("ix_contributors_x_username", table_name="contributors")
    op.drop_index("ix_contributors_x_id", table_name="contributors")
    op.drop_column("contributors", "x_created_at")
    op.drop_column("contributors", "x_username")
    op.drop_column("contributors", "x_id")
