"""API key expiry and last-used columns.

Boot upgrade_schema adds these columns and fills a missing expires_at with
now + token TTL. This revision records the same change for Alembic.

Revision ID: 20261229_api_token_expiry
Revises: 20261228_x_identities
Create Date: 2026-12-29
"""

from alembic import op
import sqlalchemy as sa

revision = "20261229_api_token_expiry"
down_revision = "20261228_x_identities"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "api_tokens" not in set(inspector.get_table_names()):
        return
    columns = {column["name"] for column in inspector.get_columns("api_tokens")}
    if "expires_at" not in columns:
        op.add_column("api_tokens", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    if "last_used_at" not in columns:
        op.add_column("api_tokens", sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_api_tokens_expires_at", "api_tokens", ["expires_at"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "api_tokens" not in set(inspector.get_table_names()):
        return
    columns = {column["name"] for column in inspector.get_columns("api_tokens")}
    indexes = {index["name"] for index in inspector.get_indexes("api_tokens")}
    if "ix_api_tokens_expires_at" in indexes:
        op.drop_index("ix_api_tokens_expires_at", table_name="api_tokens")
    if "last_used_at" in columns:
        op.drop_column("api_tokens", "last_used_at")
    if "expires_at" in columns:
        op.drop_column("api_tokens", "expires_at")
