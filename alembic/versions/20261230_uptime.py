"""Uptime check rows, the cached public summary, and site suggestions.

Boot create_all creates these tables on a new database. This revision is a
no-op when they already exist.

Revision ID: 20261230_uptime
Revises: 20261230_calibration_quality
Create Date: 2026-12-30
"""

from alembic import op
import sqlalchemy as sa

revision = "20261230_uptime"
down_revision = "20261230_calibration_quality"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    json_type = sa.JSON()
    if bind.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import JSONB

        json_type = JSONB()
    if "uptime_checks" not in tables:
        op.create_table(
            "uptime_checks",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("round_id", sa.String(36), nullable=False),
            sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("site_id", sa.String(64), nullable=False),
            sa.Column("url", sa.Text(), nullable=False),
            sa.Column("url_role", sa.String(16), nullable=False),
            sa.Column("state", sa.String(16), nullable=False),
            sa.Column("site_state", sa.String(16), nullable=False),
            sa.Column("http_status", sa.Integer(), nullable=True),
            sa.Column("response_ms", sa.Integer(), nullable=True),
            sa.Column("error_type", sa.String(32), nullable=True),
        )
        op.create_index("ix_uptime_checks_checked_at", "uptime_checks", ["checked_at"])
        op.create_index("ix_uptime_checks_site_checked", "uptime_checks", ["site_id", "checked_at"])
        op.create_index("ix_uptime_checks_round_id", "uptime_checks", ["round_id"])
    if "uptime_snapshots" not in tables:
        op.create_table(
            "uptime_snapshots",
            sa.Column("name", sa.String(32), primary_key=True),
            sa.Column("payload", json_type, nullable=False),
            sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        )
    if "uptime_suggestions" not in tables:
        op.create_table(
            "uptime_suggestions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("url", sa.String(2048), nullable=False),
            sa.Column("name", sa.String(120), nullable=True),
            sa.Column("note", sa.String(500), nullable=True),
            sa.Column("ip_hash", sa.String(64), nullable=False),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.CheckConstraint(
                "status IN ('pending', 'added', 'rejected')",
                name="ck_uptime_suggestion_status",
            ),
        )
        op.create_index(
            "ix_uptime_suggestions_status_created",
            "uptime_suggestions",
            ["status", "created_at"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "uptime_suggestions" in tables:
        op.drop_table("uptime_suggestions")
    if "uptime_snapshots" in tables:
        op.drop_table("uptime_snapshots")
    if "uptime_checks" in tables:
        op.drop_table("uptime_checks")
