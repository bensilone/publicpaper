"""Findings explorer tables, grant ids, summaries, and query cache.

Boot create_all is what creates these in production. This revision is a
no-op when the tables already exist. Postgres builds explorer indexes
concurrently, outside a transaction.

Revision ID: 20270102_findings_explorer
Revises: 20270101_hidden_lease_indexes
Create Date: 2027-01-02
"""

from alembic import op
import sqlalchemy as sa

revision = "20270102_findings_explorer"
down_revision = "20270101_hidden_lease_indexes"
branch_labels = None
depends_on = None

INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_explorer_works_confirmed_year ON explorer_works (confirmed, year)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_works_enrich_pending ON explorer_works (enrich_pending, confirmed)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_works_license ON explorer_works (license_code)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_works_journal ON explorer_works (journal_id)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_work_topics_topic ON explorer_work_topics (topic_id, work_id)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_work_countries_code ON explorer_work_countries (country_code, work_id)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_work_funders_funder ON explorer_work_funders (funder_id, work_id)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_work_institutions_inst ON explorer_work_institutions (institution_id, work_id)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_work_grants_grant ON explorer_work_grants (grant_id, work_id)",
    "CREATE INDEX IF NOT EXISTS ix_explorer_query_cache_expires ON explorer_query_cache (expires_at)",
)


def _json(bind):
    if bind.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import JSONB

        return JSONB()
    return sa.JSON()


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    json_type = _json(bind)
    if "explorer_works" not in tables:
        op.create_table(
            "explorer_works",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("doi", sa.String(255), nullable=False, unique=True),
            sa.Column("paper_id", sa.String(36), nullable=True, unique=True),
            sa.Column("corpus_id", sa.String(36), nullable=True),
            sa.Column("openalex_id", sa.String(64), nullable=True),
            sa.Column("title", sa.Text(), nullable=False, server_default=""),
            sa.Column("abstract_text", sa.Text(), nullable=True),
            sa.Column("year", sa.Integer(), nullable=True),
            sa.Column("journal_id", sa.String(64), nullable=True),
            sa.Column("journal_name", sa.String(300), nullable=True),
            sa.Column("publisher", sa.String(300), nullable=True),
            sa.Column("oa_status", sa.String(16), nullable=True),
            sa.Column("is_oa", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("license", sa.Text(), nullable=True),
            sa.Column("license_code", sa.String(32), nullable=True),
            sa.Column("cited_by_count", sa.Integer(), nullable=True),
            sa.Column("retracted", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("confirmed", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("item_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("substantive_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("citation_note_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("consistent_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("has_substantive", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("has_citation_note", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("full_text_ok", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("search_text", sa.Text(), nullable=False, server_default=""),
            sa.Column("enrich_version", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("enrich_pending", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("enriched_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("sources", json_type, nullable=True),
        )
    if "explorer_topics" not in tables:
        op.create_table(
            "explorer_topics",
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("display_name", sa.String(200), nullable=False, server_default=""),
            sa.Column("field_id", sa.String(16), nullable=True),
            sa.Column("field_name", sa.String(80), nullable=True),
            sa.Column("subfield_id", sa.String(16), nullable=True),
            sa.Column("subfield_name", sa.String(160), nullable=True),
            sa.Column("domain_id", sa.String(16), nullable=True),
            sa.Column("domain_name", sa.String(80), nullable=True),
        )
    if "explorer_institutions" not in tables:
        op.create_table(
            "explorer_institutions",
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("ror", sa.String(64), nullable=True),
            sa.Column("display_name", sa.String(300), nullable=False, server_default=""),
            sa.Column("country_code", sa.String(2), nullable=True),
        )
    if "explorer_funders" not in tables:
        op.create_table(
            "explorer_funders",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("openalex_id", sa.String(32), nullable=True),
            sa.Column("ror", sa.String(64), nullable=True),
            sa.Column("crossref_doi", sa.String(255), nullable=True),
            sa.Column("display_name", sa.String(300), nullable=False, server_default=""),
            sa.Column("name_key", sa.String(300), nullable=False, server_default=""),
        )
    if "explorer_journals" not in tables:
        op.create_table(
            "explorer_journals",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("openalex_id", sa.String(32), nullable=True),
            sa.Column("issn", sa.String(16), nullable=True),
            sa.Column("display_name", sa.String(300), nullable=False, server_default=""),
            sa.Column("publisher", sa.String(300), nullable=True),
        )
    if "explorer_grants" not in tables:
        op.create_table(
            "explorer_grants",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("funder_id", sa.String(64), sa.ForeignKey("explorer_funders.id"), nullable=False),
            sa.Column("grant_key", sa.String(80), nullable=False),
            sa.Column("grant_raw", sa.String(160), nullable=False, server_default=""),
            sa.UniqueConstraint("funder_id", "grant_key", name="uq_explorer_grant_funder_key"),
        )
    if "explorer_authors" not in tables:
        op.create_table(
            "explorer_authors",
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("orcid", sa.String(32), nullable=True),
            sa.Column("display_name", sa.String(300), nullable=False, server_default=""),
        )
    for name, cols in (
        ("explorer_work_topics", (("work_id", "explorer_works.id"), ("topic_id", "explorer_topics.id"))),
        ("explorer_work_institutions", (("work_id", "explorer_works.id"), ("institution_id", "explorer_institutions.id"))),
        ("explorer_work_countries", (("work_id", "explorer_works.id"), ("country_code", None))),
        ("explorer_work_authors", (("work_id", "explorer_works.id"), ("author_id", "explorer_authors.id"))),
    ):
        if name in tables:
            continue
        columns = []
        pk = []
        for col, fk in cols:
            pk.append(col)
            if col == "country_code":
                columns.append(sa.Column(col, sa.String(2), primary_key=True))
            elif fk:
                columns.append(sa.Column(col, sa.String(64 if col != "work_id" else 36), sa.ForeignKey(fk), primary_key=True))
            else:
                columns.append(sa.Column(col, sa.String(36), primary_key=True))
        if name == "explorer_work_topics":
            columns.extend(
                [
                    sa.Column("score", sa.Float(), nullable=True),
                    sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.false()),
                ]
            )
        if name == "explorer_work_authors":
            columns.append(sa.Column("position", sa.Integer(), nullable=False, server_default="0"))
        op.create_table(name, *columns)
    if "explorer_work_funders" not in tables:
        op.create_table(
            "explorer_work_funders",
            sa.Column("work_id", sa.String(36), sa.ForeignKey("explorer_works.id"), primary_key=True),
            sa.Column("funder_id", sa.String(64), sa.ForeignKey("explorer_funders.id"), primary_key=True),
            sa.Column("source", sa.String(16), primary_key=True),
        )
    if "explorer_work_grants" not in tables:
        op.create_table(
            "explorer_work_grants",
            sa.Column("work_id", sa.String(36), sa.ForeignKey("explorer_works.id"), primary_key=True),
            sa.Column("grant_id", sa.String(36), sa.ForeignKey("explorer_grants.id"), primary_key=True),
            sa.Column("source", sa.String(16), primary_key=True),
        )
    if "explorer_summaries" not in tables:
        op.create_table(
            "explorer_summaries",
            sa.Column("dimension", sa.String(32), primary_key=True),
            sa.Column("dim_key", sa.String(80), primary_key=True),
            sa.Column("dim_label", sa.String(300), nullable=False, server_default=""),
            sa.Column("papers", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("substantive_papers", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("citation_note_papers", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("items", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("substantive_items", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("citation_note_items", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("computed_at", sa.DateTime(timezone=True), nullable=False),
        )
    if "explorer_query_cache" not in tables:
        op.create_table(
            "explorer_query_cache",
            sa.Column("cache_key", sa.String(64), primary_key=True),
            sa.Column("payload", json_type, nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        )
    if "explorer_enrich_cursors" not in tables:
        op.create_table(
            "explorer_enrich_cursors",
            sa.Column("name", sa.String(32), primary_key=True),
            sa.Column("cursor_id", sa.String(36), nullable=False, server_default=""),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            for statement in INDEXES:
                op.execute(statement.replace("CREATE INDEX IF NOT EXISTS", "CREATE INDEX CONCURRENTLY IF NOT EXISTS"))
        return
    for statement in INDEXES:
        op.execute(statement)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    for name in (
        "explorer_query_cache",
        "explorer_summaries",
        "explorer_work_grants",
        "explorer_work_funders",
        "explorer_work_authors",
        "explorer_work_countries",
        "explorer_work_institutions",
        "explorer_work_topics",
        "explorer_grants",
        "explorer_authors",
        "explorer_journals",
        "explorer_funders",
        "explorer_institutions",
        "explorer_topics",
        "explorer_works",
        "explorer_enrich_cursors",
    ):
        if name in tables:
            op.drop_table(name)
