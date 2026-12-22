"""Citation graph tables for 2-hop citing literature.

Boot create_all is what creates these in production. This revision is a
no-op when the tables already exist.

Revision ID: 20261222_citations
Revises: 20261214_discovery
Create Date: 2026-12-22
"""

from alembic import op
import sqlalchemy as sa

revision = "20261222_citations"
down_revision = "20261214_discovery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "citation_works" not in tables:
        op.create_table(
            "citation_works",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("openalex_id", sa.String(255), nullable=False),
            sa.Column("doi", sa.String(255), nullable=True),
            sa.Column("pmcid", sa.String(32), nullable=True),
            sa.Column("pmid", sa.String(16), nullable=True),
            sa.Column("title", sa.Text(), nullable=False),
            sa.Column("authors", sa.JSON(), nullable=False),
            sa.Column("year", sa.Integer(), nullable=True),
            sa.Column("venue", sa.Text(), nullable=True),
            sa.Column("cited_by_count", sa.Integer(), nullable=False),
            sa.Column("work_type", sa.String(64), nullable=True),
            sa.Column("is_meta_analysis", sa.Boolean(), nullable=False),
            sa.Column("paper_id", sa.String(36), sa.ForeignKey("papers.id"), nullable=True),
            sa.Column("corpus_id", sa.String(36), sa.ForeignKey("corpus_papers.id"), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("openalex_id", name="uq_citation_works_openalex"),
        )
        op.create_index("ix_citation_works_doi", "citation_works", ["doi"])
        op.create_index("ix_citation_works_pmcid", "citation_works", ["pmcid"])
        op.create_index("ix_citation_works_paper_id", "citation_works", ["paper_id"])
        op.create_index("ix_citation_works_corpus_id", "citation_works", ["corpus_id"])
    if "citation_edges" not in tables:
        op.create_table(
            "citation_edges",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("citing_work_id", sa.String(36), sa.ForeignKey("citation_works.id"), nullable=False),
            sa.Column("cited_work_id", sa.String(36), sa.ForeignKey("citation_works.id"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("citing_work_id", "cited_work_id", name="uq_citation_edge"),
        )
        op.create_index("ix_citation_edges_citing_work_id", "citation_edges", ["citing_work_id"])
        op.create_index("ix_citation_edges_cited_work_id", "citation_edges", ["cited_work_id"])
    if "citation_expansions" not in tables:
        op.create_table(
            "citation_expansions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("seed_work_id", sa.String(36), sa.ForeignKey("citation_works.id"), nullable=False),
            sa.Column("paper_id", sa.String(36), sa.ForeignKey("papers.id"), nullable=True),
            sa.Column("hops", sa.Integer(), nullable=False),
            sa.Column("hop1_count", sa.Integer(), nullable=False),
            sa.Column("hop2_count", sa.Integer(), nullable=False),
            sa.Column("mode", sa.String(16), nullable=False),
            sa.Column("showcase", sa.Boolean(), nullable=False),
            sa.Column("expanded_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("request_count", sa.Integer(), nullable=False),
            sa.UniqueConstraint("seed_work_id", name="uq_citation_expansion_seed"),
        )
        op.create_index("ix_citation_expansions_seed_work_id", "citation_expansions", ["seed_work_id"])
        op.create_index("ix_citation_expansions_paper_id", "citation_expansions", ["paper_id"])
    if "citation_queue" not in tables:
        op.create_table(
            "citation_queue",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("seed_work_id", sa.String(36), sa.ForeignKey("citation_works.id"), nullable=False),
            sa.Column("work_id", sa.String(36), sa.ForeignKey("citation_works.id"), nullable=False),
            sa.Column("paper_id", sa.String(36), sa.ForeignKey("papers.id"), nullable=True),
            sa.Column("corpus_id", sa.String(36), sa.ForeignKey("corpus_papers.id"), nullable=True),
            sa.Column("hop", sa.Integer(), nullable=False),
            sa.Column("priority", sa.Integer(), nullable=False),
            sa.Column("reason", sa.String(16), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("seed_work_id", "work_id", name="uq_citation_queue_seed_work"),
        )
        op.create_index("ix_citation_queue_seed_work_id", "citation_queue", ["seed_work_id"])
        op.create_index("ix_citation_queue_work_id", "citation_queue", ["work_id"])
        op.create_index("ix_citation_queue_paper_id", "citation_queue", ["paper_id"])
        op.create_index("ix_citation_queue_corpus_id", "citation_queue", ["corpus_id"])
        op.create_index("ix_citation_queue_priority", "citation_queue", ["priority"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    for name in ("citation_queue", "citation_expansions", "citation_edges", "citation_works"):
        if name in tables:
            op.drop_table(name)
