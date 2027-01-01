"""Ensure the private calibration bank table exists for rotation.

Production creates this table at boot from publicpapers.db. This revision is
a no-op when the table and indexes are already present. Answer keys stay in
the database and are not stored in this repository.

Revision ID: 20270101_calibration_bank_rotate
Revises: 20270101_hidden_lease_indexes
Create Date: 2027-01-01
"""

from alembic import op
import sqlalchemy as sa

revision = "20270101_calibration_bank_rotate"
down_revision = "20270101_hidden_lease_indexes"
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
        inspector = sa.inspect(bind)
        tables = set(inspector.get_table_names())
    if "items" in tables:
        columns = {column["name"] for column in inspector.get_columns("items")}
        if "calibration_bank_id" not in columns:
            op.add_column("items", sa.Column("calibration_bank_id", sa.String(36), nullable=True))
    if "calibration_bank_items" not in tables:
        return
    indexes = {index["name"] for index in inspector.get_indexes("calibration_bank_items")}
    if "ix_calibration_bank_active" not in indexes:
        op.create_index(
            "ix_calibration_bank_active",
            "calibration_bank_items",
            ["active", "retired_at"],
        )


def downgrade() -> None:
    # History stays. This revision does not drop the private bank.
    return
